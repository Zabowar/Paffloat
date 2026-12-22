import asyncio
import hashlib
import json
import math
import os
import secrets
import time
import urllib.parse
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Optional

import httpx
from dotenv import load_dotenv
from fastapi import Depends, FastAPI, Form, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from sqlalchemy import select
from starlette.middleware.gzip import GZipMiddleware
from starlette.middleware.sessions import SessionMiddleware

import database
import pricing
import steam
from refresh import RATE_URL, RefreshService, is_price_stale, load_inventory, read_state, read_status

BASE_DIR = Path(__file__).resolve().parent
load_dotenv(BASE_DIR / ".env")
database.init_db()

def _session_secret() -> str:
    """Clé de signature des sessions : celle du .env, sinon une clé aléatoire créée au premier lancement."""
    if secret := os.getenv("SESSION_SECRET_KEY"):
        return secret
    path = database.DATA_DIR / "session_secret.key"
    if not path.exists():
        tmp = path.with_suffix(f".{os.getpid()}.tmp")
        tmp.write_text(secrets.token_urlsafe(48), "utf-8")
        try:
            os.link(tmp, path)  # Échoue si un autre processus vient de créer la clé
        except FileExistsError:
            pass
        except OSError:
            tmp.replace(path)
        tmp.unlink(missing_ok=True)
    return path.read_text("utf-8")

STEAM_OPENID_URL = "https://steamcommunity.com/openid/login"

service = RefreshService()

@asynccontextmanager
async def lifespan(_app: FastAPI):
    await service.ensure_started()
    yield
    await service.stop()

class VersionedStaticFiles(StaticFiles):
    """Cache navigateur permanent : l'URL change (?v=...) à chaque modification du fichier."""

    async def get_response(self, path, scope):
        response = await super().get_response(path, scope)
        if response.status_code == 200 and b"v=" in scope.get("query_string", b""):
            response.headers["Cache-Control"] = "public, max-age=31536000, immutable"
        return response

def static_url(name: str) -> str:
    return f"/static/{name}?v={int((BASE_DIR / 'static' / name).stat().st_mtime)}"

# La dépendance démarre le service même quand l'hébergeur ignore « lifespan » (Passenger).
app = FastAPI(title="Paffloat", lifespan=lifespan, dependencies=[Depends(service.ensure_started)])
app.add_middleware(SessionMiddleware, secret_key=_session_secret(), max_age=86400 * 30)
app.add_middleware(GZipMiddleware, minimum_size=1000, compresslevel=5)
app.mount("/static", VersionedStaticFiles(directory=BASE_DIR / "static"), name="static")
templates = Jinja2Templates(directory=BASE_DIR / "templates")
templates.env.globals["static_url"] = static_url

# --- Données de l'inventaire --------------------------------------------------

def _parse_batches(raw: Optional[str]) -> Optional[list]:
    try:
        batches = json.loads(raw) if raw else None
    except ValueError:
        return None
    return batches if isinstance(batches, list) else None

def build_inventory(steam_id: str) -> dict:
    """Assemble la dernière version connue de l'inventaire, sans aucun appel externe."""
    items, updated_at = load_inventory(steam_id)
    service.load_shared()
    now, stale_prices = database.utcnow(), 0
    Skin = database.Skin
    with database.SessionLocal() as db:
        rows = db.execute(
            select(
                Skin.asset_id, Skin.purchase_price, Skin.batches, Skin.estimated_price,
                Skin.lowest_price, Skin.sample_count, Skin.confidence_score, Skin.price_updated_at,
            ).where(Skin.steam_id == steam_id)
        ).all()
    skins = {row.asset_id: row for row in rows}

    for item in items or []:
        skin = skins.get(item["asset_id"])
        stale_prices += is_price_stale(skin.price_updated_at if skin else None, now)
        value = item.pop("float", None)
        item["float_value"] = f"{value:.12f}" if value is not None else None
        item["float_category"] = steam.float_category(value)
        item["purchase_price"] = skin.purchase_price if skin else 0.0
        item["batches"] = _parse_batches(skin.batches) if skin else None
        item["estimated_price"] = skin.estimated_price if skin else None
        item["lowest_price"] = skin.lowest_price if skin else None
        item["sample_count"] = skin.sample_count if skin else 0
        item["confidence_score"] = (skin.confidence_score if skin else None) or "NONE"
        item["price_checked"] = bool(skin and skin.price_updated_at)

        # En attendant l'estimation détaillée (ou à défaut d'annonce comparable) : prix plancher du marché.
        market_price = service.market.price_eur(item["market_hash_name"], service.rate)
        if item["lowest_price"] is None:
            item["lowest_price"] = market_price
        if item["estimated_price"] is None and market_price is not None:
            item["estimated_price"] = market_price
            item["confidence_score"] = "MARKET"

    return {
        "ready": items is not None,
        "items": items or [],
        "updated_at": updated_at.isoformat() + "Z" if updated_at else None,
        "usd_to_eur": service.rate,
        "status": read_status(steam_id, stale_prices),
    }

def _script_json(data) -> str:
    """JSON intégrable sans risque dans une balise <script>."""
    text = json.dumps(data, ensure_ascii=False, separators=(",", ":"))
    return text.replace("<", "\\u003c").replace("\u2028", "\\u2028").replace("\u2029", "\\u2029")

# --- Pages --------------------------------------------------------------------

@app.get("/", response_class=HTMLResponse)
async def read_root(request: Request):
    steam_id = request.session.get("steam_id")
    context = {"steam_id": steam_id}
    if steam_id:
        await service.request_refresh(steam_id)
        # L'inventaire est livré avec la page : les cartes s'affichent sans second aller-retour.
        data = await asyncio.to_thread(build_inventory, steam_id)
        context.update(
            pseudo=request.session.get("pseudo") or steam_id,
            avatar=request.session.get("avatar") or steam.DEFAULT_AVATAR,
            usd_to_eur=service.rate,
            initial_data=await asyncio.to_thread(_script_json, data),
        )
    return templates.TemplateResponse(
        request=request, name="index.html", context=context, headers={"Cache-Control": "no-store"}
    )

@app.get("/login")
async def login_redirect(request: Request):
    """Redirige l'utilisateur vers la page de connexion Steam."""
    scheme = request.headers.get("x-forwarded-proto", request.url.scheme)
    host = request.headers.get("x-forwarded-host", request.url.netloc)
    realm = f"{scheme}://{host}"

    params = {
        "openid.ns": "http://specs.openid.net/auth/2.0",
        "openid.mode": "checkid_setup",
        "openid.return_to": f"{realm}/auth/steam/callback",
        "openid.realm": realm,
        "openid.identity": "http://specs.openid.net/auth/2.0/identifier_select",
        "openid.claimed_id": "http://specs.openid.net/auth/2.0/identifier_select",
    }
    return RedirectResponse(f"{STEAM_OPENID_URL}?{urllib.parse.urlencode(params)}")

def _register_account(steam_id: str):
    with database.SessionLocal() as db:
        if not db.get(database.SteamAccount, steam_id):
            db.add(database.SteamAccount(steam_id=steam_id))
            db.commit()

@app.get("/auth/steam/callback")
async def steam_callback(request: Request):
    """Vérifie la réponse de Steam et connecte l'utilisateur."""
    params = dict(request.query_params)
    params["openid.mode"] = "check_authentication"
    try:
        response = await service.client.post(STEAM_OPENID_URL, data=params, timeout=10.0)
    except httpx.HTTPError:
        return HTMLResponse("Steam est injoignable pour le moment, réessayez dans un instant.", status_code=502)

    steam_id = params.get("openid.claimed_id", "").rstrip("/").split("/")[-1]
    if "is_valid:true" not in response.text or not steam_id.isdigit():
        return HTMLResponse("Échec de l'authentification Steam.", status_code=401)

    await asyncio.to_thread(_register_account, steam_id)
    await service.request_refresh(steam_id)  # L'inventaire se charge pendant la lecture du profil
    pseudo, avatar = await steam.fetch_profile(service.client, steam_id)
    request.session.update(steam_id=steam_id, pseudo=pseudo, avatar=avatar)
    return RedirectResponse("/")

@app.post("/logout")
async def logout(request: Request):
    request.session.clear()
    return RedirectResponse("/", status_code=303)

# --- API utilisée par la page ---------------------------------------------------

def _unauthenticated() -> JSONResponse:
    return JSONResponse({"status": "error", "message": "Non authentifié"}, status_code=401)

@app.get("/api/inventory")
async def get_inventory(request: Request):
    steam_id = request.session.get("steam_id")
    if not steam_id:
        return _unauthenticated()
    await service.request_refresh(steam_id)
    data = await asyncio.to_thread(build_inventory, steam_id)
    body = json.dumps(data, ensure_ascii=False, separators=(",", ":")).encode()
    # Rien n'a changé depuis le dernier appel : réponse vide.
    etag = f'W/"{hashlib.md5(body, usedforsecurity=False).hexdigest()}"'
    headers = {"ETag": etag, "Cache-Control": "no-cache"}
    if request.headers.get("if-none-match") == etag:
        return Response(status_code=304, headers=headers)
    return Response(body, media_type="application/json", headers=headers)

@app.post("/api/refresh")
async def force_refresh(request: Request):
    steam_id = request.session.get("steam_id")
    if not steam_id:
        return _unauthenticated()
    await service.request_refresh(steam_id, force=True)
    return {"status": "success"}

def _valid_batches(raw: str) -> bool:
    try:
        return all(
            math.isfinite(float(b["qty"])) and math.isfinite(float(b["price"])) and float(b["qty"]) >= 0
            for b in json.loads(raw)
        )
    except (ValueError, TypeError, KeyError):
        return False

@app.post("/update_price")
def update_price(
    request: Request,
    asset_id: str = Form(...),
    price: float = Form(...),
    name: Optional[str] = Form(None),
    batches: Optional[str] = Form(None),
):
    steam_id = request.session.get("steam_id")
    if not steam_id:
        return _unauthenticated()
    if not math.isfinite(price) or (batches is not None and not _valid_batches(batches)):
        return JSONResponse({"status": "error", "message": "Prix invalide"}, status_code=422)

    Skin = database.Skin
    with database.SessionLocal() as db:
        skin = db.scalar(select(Skin).where(Skin.steam_id == steam_id, Skin.asset_id == asset_id))
        if not skin:
            skin = Skin(steam_id=steam_id, asset_id=asset_id, name=name or asset_id)
            db.add(skin)
        skin.purchase_price = price
        if batches is not None:
            skin.batches = batches
        db.commit()
    return {"status": "success"}

# --- État des API -----------------------------------------------------------------

STATUS_TTL = 60
_status_cache = {"at": 0.0, "data": None}
_status_lock = asyncio.Lock()

async def _check_service(url: str, headers: Optional[dict] = None) -> dict:
    start = time.perf_counter()
    try:
        response = await service.client.get(url, headers=headers, timeout=3.5)
    except httpx.HTTPError:
        return {"status": "down", "label": "Hors service", "latency": None}
    latency = round((time.perf_counter() - start) * 1000)
    if response.status_code == 429 or (response.status_code < 500 and latency > 2000):
        return {"status": "overloaded", "label": "Surchargée", "latency": latency}
    if response.status_code < 500:
        return {"status": "operational", "label": "Opérationnelle", "latency": latency}
    return {"status": "down", "label": "Hors service", "latency": latency}

async def _check_csfloat() -> dict:
    if (await asyncio.to_thread(read_state, "pause"))[1] > time.time():  # Quota épuisé : inutile de le solliciter davantage
        return {"status": "overloaded", "label": "Surchargée", "latency": None}
    return await _check_service(f"{pricing.LISTINGS_URL}?limit=1", pricing.csfloat_headers())

@app.get("/api/status")
async def get_api_status():
    async with _status_lock:
        if not _status_cache["data"] or time.monotonic() - _status_cache["at"] > STATUS_TTL:
            steam_status, csfloat_status, frankfurter_status = await asyncio.gather(
                _check_service("https://steamcommunity.com"),
                _check_csfloat(),
                _check_service(f"{RATE_URL}?base=USD&symbols=EUR"),
            )
            _status_cache.update(at=time.monotonic(), data={
                "steam": steam_status, "csfloat": csfloat_status, "frankfurter": frankfurter_status,
            })
    return _status_cache["data"]
