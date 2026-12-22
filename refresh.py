"""Actualisation en arrière-plan : inventaires Steam, taux de change et prix CSFloat.

Aucune requête du navigateur n'attend une API externe : les pages lisent la base,
et ce service la met à jour en parallèle.

L'hébergeur (Passenger) peut lancer plusieurs processus, et les arrêter à tout
moment. Un seul travaille à la fois : celui qui détient le bail « lease » de la table
shared_state. Les autres lui transmettent leurs demandes (« wanted:<compte> »), et tout
l'état affiché est lu en base pour être le même partout.
"""
import asyncio
import datetime
import json
import logging
import time
import uuid
from dataclasses import dataclass, field
from typing import Optional

import httpx
from sqlalchemy import select, text, update

import pricing
import steam
from database import APICache, SessionLocal, SharedState, Skin, SteamAccount, engine, utcnow

logger = logging.getLogger("paffloat")

CYCLE_SECONDS = 900            # Actualisation automatique toutes les 15 minutes
INVENTORY_TTL = 840            # Un peu moins que le cycle, pour ne pas en sauter un
MARKET_TTL = 840
RATE_TTL = 43200
PRICE_TTL = 8100               # Une estimation détaillée est refaite après 2h15
FORCED_PRICE_TTL = 600         # ... ou 10 minutes lors d'une actualisation forcée
RETRY_DELAY = 60               # Délai minimal entre deux essais Steam pour un compte
FORCED_RETRY_DELAY = 15

PRICE_WORKERS = 4
QUOTA_RESERVE = 6              # Requêtes gardées en marge avant d'attendre la prochaine fenêtre
QUOTA_FALLBACK_PAUSE = 300
MAX_ATTEMPTS = 3

LEASE_SECONDS = 15             # Un processus arrêté est remplacé après ce délai
HEARTBEAT_SECONDS = 3
BUSY_SECONDS = 120
REQUEST_INTERVAL = 20          # Délai entre deux vérifications d'un compte par un même processus
OUTDATED = datetime.datetime(2000, 1, 1)  # Date donnée aux prix à refaire

ACCESS_DENIED = "CSFloat refuse la clé API : vérifiez CSFLOAT_API_KEY dans le fichier .env."
DEFAULT_RATE = 0.87
RATE_ENDPOINT = "currency_usd_eur"
RATE_URL = "https://api.frankfurter.dev/v1/latest"
INVENTORY_PREFIX = "inventory_v2_"
LEGACY_INVENTORY_PREFIX = "steam_inv_"

@dataclass
class PriceJob:
    """Une requête CSFloat, partagée par tous les objets qui ont besoin des mêmes annonces."""
    name: str
    query_float: Optional[float]
    priority: tuple
    targets: dict = field(default_factory=dict)  # {(steam_id, asset_id): float exact}
    attempts: int = 0

@dataclass
class AccountState:
    task: Optional[asyncio.Task] = None
    forced_again: bool = False
    last_run: float = 0.0

class RefreshService:
    def __init__(self):
        self.market = pricing.MarketPrices()
        self.rate = DEFAULT_RATE
        self.rate_updated_at = None
        self.client: Optional[httpx.AsyncClient] = None
        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self._tasks: set[asyncio.Task] = set()

    # --- Cycle de vie -----------------------------------------------------

    async def ensure_started(self):
        """Démarre le service à la première requête.

        Passenger passe par a2wsgi, qui n'exécute pas les événements de démarrage de
        FastAPI : on ne peut donc pas compter sur eux.
        """
        loop = asyncio.get_running_loop()
        if self._loop is loop:
            return
        self._loop = loop
        # Un seul client : les connexions TLS sont réutilisées d'une requête à l'autre.
        self.client = httpx.AsyncClient(
            headers={"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"},
            limits=httpx.Limits(max_connections=20, max_keepalive_connections=10),
        )
        self.owner = uuid.uuid4().hex
        self.paused_until = 0.0
        self._accounts: dict[str, AccountState] = {}
        self._pending: dict[tuple, PriceJob] = {}
        self._in_flight: dict[tuple, PriceJob] = {}
        self._wake = asyncio.Event()
        self._market_lock = asyncio.Lock()
        self._steam_slots = asyncio.Semaphore(2)
        self._lead_lock = asyncio.Lock()
        self._leader: Optional[asyncio.Task] = None
        self._tasks = set()
        self._spawn(self._scheduler())
        for _ in range(PRICE_WORKERS):
            self._spawn(self._price_worker())

    async def stop(self):
        if self._loop is None:
            return
        tasks = list(self._tasks)
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        await self.client.aclose()
        await asyncio.to_thread(self._release, True)
        self._loop = None

    def _spawn(self, coroutine) -> asyncio.Task:
        task = asyncio.create_task(coroutine)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        return task

    async def _scheduler(self):
        while True:
            try:
                for steam_id in await asyncio.to_thread(self._known_accounts):
                    await self.request_refresh(steam_id)
            except Exception as exc:
                logger.warning(f"Erreur d'actualisation de fond: {exc!r}")
            await asyncio.sleep(CYCLE_SECONDS)

    # --- Répartition entre processus -----------------------------------------

    async def request_refresh(self, steam_id: str, force: bool = False):
        """Demande l'actualisation d'un compte, sans en attendre la fin."""
        state = self._accounts.setdefault(steam_id, AccountState())
        if not force and state.last_run and time.monotonic() - state.last_run < REQUEST_INTERVAL:
            return
        state.last_run = time.monotonic()
        async with self._lead_lock:
            if not await asyncio.to_thread(self._claim, steam_id, force):
                return  # Un autre processus travaille déjà : il traitera la demande
            await self._resume_pause()
            self._start_account(steam_id, force)
            if self._leader is None:
                self._leader = self._spawn(self._lead())

    async def _resume_pause(self):
        """Respecte la pause décidée par un autre processus."""
        reason, until = await asyncio.to_thread(read_state, "pause")
        if until <= max(self.paused_until, time.time()):
            return
        if reason == ACCESS_DENIED:  # L'application a redémarré : la clé a pu être corrigée
            await asyncio.to_thread(_clear_state, "pause")
        else:
            self.paused_until = until

    def _claim(self, steam_id: str, force: bool) -> bool:
        """Prend ou prolonge le bail ; à défaut, dépose la demande pour son détenteur."""
        now = time.time()
        # La première écriture verrouille la base : tout ce bloc est atomique.
        with engine.begin() as conn:
            conn.execute(text("INSERT OR IGNORE INTO shared_state (key, value, expires_at) VALUES ('lease', '', 0)"))
            leading = conn.execute(
                text("UPDATE shared_state SET value = :me, expires_at = :until "
                     "WHERE key = 'lease' AND (value = :me OR expires_at < :now)"),
                {"me": self.owner, "until": now + LEASE_SECONDS, "now": now},
            ).rowcount == 1
            _put_state(conn, f"{'busy' if leading else 'wanted'}:{steam_id}", "force" if force else "", now + BUSY_SECONDS)
            conn.execute(
                text("INSERT OR IGNORE INTO steam_accounts (steam_id, added_at) VALUES (:id, :at)"),
                {"id": steam_id, "at": utcnow().isoformat(" ")},
            )
        return leading

    def _renew(self) -> Optional[list[tuple[str, bool]]]:
        """Prolonge le bail et récupère les demandes des autres processus. None si le bail est perdu."""
        now = time.time()
        with engine.begin() as conn:
            if not conn.execute(
                text("UPDATE shared_state SET expires_at = :until WHERE key = 'lease' AND value = :me"),
                {"me": self.owner, "until": now + LEASE_SECONDS},
            ).rowcount:
                return None
            wanted = conn.execute(text("SELECT key, value FROM shared_state WHERE key LIKE 'wanted:%'")).all()
            conn.execute(text("DELETE FROM shared_state WHERE key LIKE 'wanted:%'"))
            for key, value in wanted:
                _put_state(conn, "busy:" + key.split(":", 1)[1], value, now + BUSY_SECONDS)
        return [(key.split(":", 1)[1], value == "force") for key, value in wanted]

    def _release(self, even_if_wanted: bool = False) -> bool:
        condition = "" if even_if_wanted else " AND NOT EXISTS (SELECT 1 FROM shared_state WHERE key LIKE 'wanted:%')"
        with engine.begin() as conn:
            return conn.execute(
                text("DELETE FROM shared_state WHERE key = 'lease' AND value = :me" + condition), {"me": self.owner}
            ).rowcount == 1

    async def _lead(self):
        """Garde le bail tant qu'il reste du travail, puis le rend."""
        while True:
            await asyncio.sleep(HEARTBEAT_SECONDS)
            try:
                async with self._lead_lock:
                    wanted = await asyncio.to_thread(self._renew)
                    if wanted is None:
                        self._pending.clear()  # Un autre processus a pris le relais
                        self._leader = None
                        return
                    for steam_id, force in wanted:
                        self._start_account(steam_id, force)
                    working = self._pending or self._in_flight or any(
                        s.task and not s.task.done() for s in self._accounts.values()
                    )
                    if not working and await asyncio.to_thread(self._release):
                        self._leader = None
                        return
            except Exception as exc:
                logger.warning(f"Erreur de coordination: {exc!r}")

    @staticmethod
    def _known_accounts() -> list[str]:
        with SessionLocal() as db:
            known = set(db.scalars(select(SteamAccount.steam_id)))
            # Reprend aussi les comptes connus des versions précédentes.
            legacy = db.scalars(select(APICache.endpoint).where(APICache.endpoint.like(LEGACY_INVENTORY_PREFIX + "%")))
            return list(known | {e.removeprefix(LEGACY_INVENTORY_PREFIX) for e in legacy} - {""})

    # --- Taux de change et prix du marché ----------------------------------

    def load_shared(self):
        """Taux de change et prix du marché les plus récents, quel que soit le processus qui les a obtenus."""
        self.market.load()
        with SessionLocal() as db:
            cache = db.scalar(select(APICache).where(APICache.endpoint == RATE_ENDPOINT))
            if cache:
                try:
                    self.rate, self.rate_updated_at = float(cache.response_data), cache.last_called
                except ValueError:
                    pass

    async def _update_rate(self):
        await asyncio.to_thread(self.load_shared)
        now = utcnow()
        if self.rate_updated_at and (now - self.rate_updated_at).total_seconds() < RATE_TTL:
            return
        try:
            response = await self.client.get(RATE_URL, params={"base": "USD", "symbols": "EUR"}, timeout=5.0)
            response.raise_for_status()
            rate = float(response.json()["rates"]["EUR"])
        except (httpx.HTTPError, ValueError, KeyError) as exc:
            logger.warning(f"Erreur API taux de change: {exc!r}")
            return
        self.rate, self.rate_updated_at = rate, now
        await asyncio.to_thread(_save_cache, RATE_ENDPOINT, str(rate))

    async def _update_market(self, max_age: float):
        async with self._market_lock:
            if time.time() - self.market.updated_at < max_age:
                return
            try:
                await self.market.fetch(self.client)
                await asyncio.to_thread(self.market.save)
            except (httpx.HTTPError, ValueError, KeyError, TypeError, OSError) as exc:
                logger.warning(f"Erreur liste de prix CSFloat: {exc!r}")

    # --- Inventaires --------------------------------------------------------

    def _start_account(self, steam_id: str, force: bool):
        state = self._accounts.setdefault(steam_id, AccountState())
        if state.task and not state.task.done():
            state.forced_again = state.forced_again or force
        else:
            state.task = self._spawn(self._refresh_account(steam_id, state, force))

    async def _refresh_account(self, steam_id: str, state: AccountState, force: bool):
        while True:
            state.forced_again = False
            try:
                await asyncio.gather(
                    self._update_rate(),
                    self._update_market(FORCED_PRICE_TTL if force else MARKET_TTL),
                    self._update_inventory(steam_id, force),
                )
                if force:
                    await asyncio.to_thread(_outdate_prices, steam_id)
                self._enqueue(await asyncio.to_thread(self._stale_prices, steam_id))
                await asyncio.to_thread(_clear_state, f"failure:{steam_id}")
            except Exception as exc:
                logger.exception(f"Erreur d'actualisation pour {steam_id}")
                message = "Une erreur interne a interrompu l'actualisation."
                await asyncio.to_thread(_write_state, f"failure:{steam_id}", f"{message} ({type(exc).__name__})")
            if not state.forced_again:
                await asyncio.to_thread(_clear_state, f"busy:{steam_id}")
                return
            force = True

    async def _update_inventory(self, steam_id: str, force: bool):
        age = await asyncio.to_thread(_inventory_age, steam_id)
        _, last_attempt = await asyncio.to_thread(read_state, f"attempt:{steam_id}")
        if time.time() - last_attempt < (FORCED_RETRY_DELAY if force else RETRY_DELAY):
            return
        if not force and age is not None and age < INVENTORY_TTL:
            return
        await asyncio.to_thread(_write_state, f"attempt:{steam_id}", "", time.time())
        try:
            async with self._steam_slots:
                data = await steam.fetch_inventory(self.client, steam_id)
        except steam.SteamError as exc:
            logger.warning(f"Inventaire de {steam_id}: {exc}")
            await asyncio.to_thread(_write_state, f"error:{steam_id}", str(exc))
            return  # Le dernier inventaire connu reste affiché
        await asyncio.to_thread(_save_inventory, steam_id, data)
        await asyncio.to_thread(_clear_state, f"error:{steam_id}")

    # --- Estimations détaillées ----------------------------------------------

    def _stale_prices(self, steam_id: str) -> list[PriceJob]:
        now, jobs = utcnow(), {}
        with SessionLocal() as db:
            updated = dict(db.execute(select(Skin.asset_id, Skin.price_updated_at).where(Skin.steam_id == steam_id)).all())
        for item in load_inventory(steam_id)[0] or []:
            last = updated.get(item["asset_id"])
            if not is_price_stale(last, now):
                continue
            value = item.get("float")
            query_float = round(value, 3) if value is not None else None
            worth = self.market.cents.get(item["market_hash_name"], 0) * item["count"]
            # Les objets jamais estimés d'abord, puis les plus chers : ce sont eux qui pèsent dans le total.
            priority = (last is not None, -worth)
            job = jobs.setdefault((item["market_hash_name"], query_float), PriceJob(item["market_hash_name"], query_float, priority))
            job.priority = min(job.priority, priority)
            job.targets[(steam_id, item["asset_id"])] = value
        return list(jobs.values())

    def _enqueue(self, jobs: list[PriceJob]):
        for job in jobs:
            key = (job.name, job.query_float)
            running = self._in_flight.get(key)
            if running:
                job.targets = {k: v for k, v in job.targets.items() if k not in running.targets}
                if not job.targets:
                    continue
            queued = self._pending.get(key)
            if queued:
                queued.targets.update(job.targets)
                queued.priority = min(queued.priority, job.priority)
            else:
                self._pending[key] = job
        self._wake.set()

    async def _price_worker(self):
        while True:
            pause = self.paused_until - time.time()
            if pause > 0:
                await asyncio.sleep(min(pause, 30))
                continue
            free = [key for key in self._pending if key not in self._in_flight]
            if not free:
                self._wake.clear()
                await self._wake.wait()
                continue
            key = min(free, key=lambda k: self._pending[k].priority)
            job = self._in_flight[key] = self._pending.pop(key)
            retry = False
            try:
                retry = not await self._run_price_job(job)
            except Exception as exc:
                logger.warning(f"Erreur de prix pour '{job.name}': {exc!r}")
            finally:
                del self._in_flight[key]
            if retry:
                self._enqueue([job])
            elif self._pending:
                self._wake.set()

    async def _run_price_job(self, job: PriceJob) -> bool:
        """Renvoie False si la requête doit être retentée. En cas d'échec, l'ancien prix est conservé."""
        try:
            listings, headers = await pricing.fetch_listings(self.client, job.name, job.query_float)
        except pricing.QuotaExceeded as exc:
            await self._note_quota(exc.headers, exceeded=True)
            return False
        except pricing.AccessDenied:
            await self._pause(time.time() + CYCLE_SECONDS, ACCESS_DENIED)
            return False
        except (httpx.HTTPError, ValueError) as exc:
            logger.warning(f"Erreur API CSFloat pour '{job.name}': {exc!r}")
            job.attempts += 1
            if job.attempts >= MAX_ATTEMPTS:
                return True  # Abandon jusqu'au prochain cycle
            await asyncio.sleep(job.attempts)
            return False

        await self._note_quota(headers)
        await asyncio.to_thread(self._save_prices, job, listings)
        return True

    async def _pause(self, until: float, reason: str = ""):
        self.paused_until = until
        await asyncio.to_thread(_write_state, "pause", reason, until)

    async def _note_quota(self, headers, exceeded: bool = False):
        now = time.time()
        try:
            remaining = int(headers.get("x-ratelimit-remaining", ""))
            reset = float(headers.get("x-ratelimit-reset", ""))
        except ValueError:
            remaining, reset = None, 0.0
        if not exceeded and (remaining is None or remaining > QUOTA_RESERVE):
            return
        if now < reset <= now + 7200:
            await self._pause(reset + 2)
        elif exceeded:
            await self._pause(now + QUOTA_FALLBACK_PAUSE)

    def _save_prices(self, job: PriceJob, listings: list):
        now = utcnow()
        with SessionLocal() as db:
            for (steam_id, asset_id), value in job.targets.items():
                skin = db.scalar(select(Skin).where(Skin.steam_id == steam_id, Skin.asset_id == asset_id))
                if not skin:
                    continue
                result = pricing.calculate_skin_price(listings, value, self.rate, job.name)
                skin.price_updated_at = now
                if result["estimated_price"] is not None or skin.estimated_price is None:
                    for column, column_value in result.items():
                        setattr(skin, column, column_value)
            db.commit()

    # --- État affiché ----------------------------------------------------------

def read_status(steam_id: str, stale_prices: int) -> dict:
    """État de l'actualisation d'un compte, identique dans tous les processus."""
    now = time.time()
    with SessionLocal() as db:
        state = {row.key: row for row in db.scalars(select(SharedState))}
    alive = lambda key: key in state and state[key].expires_at > now
    pending = stale_prices if alive("lease") else 0
    paused = pending > 0 and alive("pause")
    error = state.get(f"error:{steam_id}") or state.get(f"failure:{steam_id}")
    return {
        "refreshing": alive(f"busy:{steam_id}") or alive(f"wanted:{steam_id}"),
        "pending": pending,
        "paused_until": round(state["pause"].expires_at) if paused else None,
        "error": (error.value if error else None) or (state["pause"].value if paused else None) or None,
    }

def is_price_stale(updated_at: Optional[datetime.datetime], now: datetime.datetime) -> bool:
    return updated_at is None or (now - updated_at).total_seconds() >= PRICE_TTL

def _outdate_prices(steam_id: str):
    """Actualisation forcée : tout refaire, sauf les prix qui viennent de l'être."""
    limit = utcnow() - datetime.timedelta(seconds=FORCED_PRICE_TTL)
    with SessionLocal() as db:
        db.execute(update(Skin).where(Skin.steam_id == steam_id, Skin.price_updated_at < limit).values(price_updated_at=OUTDATED))
        db.commit()

def _put_state(conn, key: str, value: str, expires_at: float):
    conn.execute(
        text("INSERT OR REPLACE INTO shared_state (key, value, expires_at) VALUES (:key, :value, :at)"),
        {"key": key, "value": value, "at": expires_at},
    )

def _write_state(key: str, value: str, expires_at: float = 0.0):
    with engine.begin() as conn:
        _put_state(conn, key, value, expires_at)

def _clear_state(key: str):
    with engine.begin() as conn:
        conn.execute(text("DELETE FROM shared_state WHERE key = :key"), {"key": key})

def read_state(key: str) -> tuple[str, float]:
    with SessionLocal() as db:
        row = db.get(SharedState, key)
        return (row.value, row.expires_at) if row else ("", 0.0)

def _save_cache(endpoint: str, data: str, db=None):
    if db is None:
        with SessionLocal() as db:
            _save_cache(endpoint, data, db)
            db.commit()
        return
    cache = db.scalar(select(APICache).where(APICache.endpoint == endpoint))
    if cache:
        cache.last_called, cache.response_data = utcnow(), data
    else:
        db.add(APICache(endpoint=endpoint, last_called=utcnow(), response_data=data))

def load_inventory(steam_id: str) -> tuple[Optional[list[dict]], Optional[object]]:
    """Dernier inventaire connu et sa date, ou (None, None)."""
    with SessionLocal() as db:
        row = db.execute(
            select(APICache.response_data, APICache.last_called).where(APICache.endpoint == INVENTORY_PREFIX + steam_id)
        ).first()
        if row:
            return json.loads(row[0]), row[1]
        legacy = db.execute(
            select(APICache.response_data, APICache.last_called).where(APICache.endpoint == LEGACY_INVENTORY_PREFIX + steam_id)
        ).first()
    # Inventaire d'une ancienne version : affiché jusqu'à la première réponse de Steam.
    return ([_convert_legacy_item(i) for i in json.loads(legacy[0] or "[]")] or None, legacy[1]) if legacy else (None, None)

def _convert_legacy_item(item: dict) -> dict:
    value = steam.to_float(item.get("float_value"))
    seed = item.get("seed")
    return {
        "asset_id": item["asset_id"], "name": item.get("name", ""),
        "market_hash_name": item.get("market_hash_name") or item.get("name", ""),
        "image_url": item.get("image_url"), "rarity_color": item.get("rarity_color", "2c2c2c"),
        "item_type": item.get("item_type", "autre"), "is_stackable": bool(item.get("is_stackable")),
        "count": item.get("count", 1), "float": value, "seed": seed if value is not None and seed != "N/A" else None,
        "has_float": value is not None or item.get("item_type") in ("armes", "gants"),
    }

def _inventory_age(steam_id: str) -> Optional[float]:
    with SessionLocal() as db:
        last = db.scalar(select(APICache.last_called).where(APICache.endpoint == INVENTORY_PREFIX + steam_id))
    return (utcnow() - last).total_seconds() if last else None

def _save_inventory(steam_id: str, data: dict):
    items = steam.parse_inventory(data)
    with SessionLocal() as db:
        skins = {s.asset_id: s for s in db.scalars(select(Skin).where(Skin.steam_id == steam_id))}

        # Uniquement au premier inventaire enregistré par cette version.
        updates = {}
        if not db.scalar(select(APICache.id).where(APICache.endpoint == INVENTORY_PREFIX + steam_id)):
            updates = steam.plan_stack_migration(items, skins)

        for item in items:
            item.pop("asset_ids", None)
            skin = skins.get(item["asset_id"])
            if not skin:
                skin = Skin(steam_id=steam_id, asset_id=item["asset_id"], name=item["name"], purchase_price=0.0)
                db.add(skin)
            if item["asset_id"] in updates:
                skin.purchase_price = updates[item["asset_id"]]["purchase_price"]
                skin.batches = updates[item["asset_id"]]["batches"]
            if item["is_stackable"]:
                continue
            if item["float"] is not None:
                skin.float_value, skin.seed = item["float"], item["seed"]
                skin.float_category = steam.float_category(item["float"])
            elif skin.float_value is not None:  # Steam ne renvoie pas toujours le float
                item.update(float=skin.float_value, seed=skin.seed, has_float=True)

        _save_cache(INVENTORY_PREFIX + steam_id, json.dumps(items), db)
        db.commit()
