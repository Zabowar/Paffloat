"""Prix CSFloat : liste globale du marché, annonces détaillées et calcul de l'estimation."""
import json
import os
import statistics
import time
from typing import Optional

import httpx

from database import DATA_DIR

LISTINGS_URL = "https://csfloat.com/api/v1/listings"
PRICE_LIST_URL = "https://csfloat.com/api/v1/listings/price-list"
MARKET_FILE = DATA_DIR / "market_prices.json"

class QuotaExceeded(Exception):
    """CSFloat refuse temporairement les requêtes (HTTP 429)."""

class AccessDenied(Exception):
    """Clé API CSFloat absente ou refusée (HTTP 401/403)."""

def csfloat_headers() -> dict:
    api_key = os.getenv("CSFLOAT_API_KEY")
    return {"Authorization": api_key} if api_key else {}

class MarketPrices:
    """Prix plancher de tous les objets du marché, obtenus en un seul appel.

    Permet d'afficher une valeur pour tout l'inventaire sans attendre les
    estimations détaillées, limitées par CSFloat à 200 requêtes par heure.
    """

    def __init__(self):
        self.cents: dict[str, int] = {}
        self.updated_at = 0.0
        self._file_stamp = None

    def load(self):
        """Relit le fichier s'il a changé, y compris depuis un autre processus."""
        try:
            stamp = MARKET_FILE.stat().st_mtime_ns
            if stamp == self._file_stamp:
                return
            data = json.loads(MARKET_FILE.read_text("utf-8"))
            self.cents, self.updated_at = data["prices"], data["updated_at"]
            self._file_stamp = stamp
        except (OSError, ValueError, KeyError):
            pass

    def save(self):
        tmp = MARKET_FILE.with_suffix(f".{os.getpid()}.tmp")
        tmp.write_text(json.dumps({"updated_at": self.updated_at, "prices": self.cents}), "utf-8")
        tmp.replace(MARKET_FILE)

    async def fetch(self, client: httpx.AsyncClient):
        response = await client.get(PRICE_LIST_URL, timeout=20.0)
        response.raise_for_status()
        prices = {
            entry["market_hash_name"]: entry["min_price"]
            for entry in response.json()
            if entry.get("min_price") and entry.get("quantity")
        }
        if prices:
            self.cents, self.updated_at = prices, time.time()

    def price_eur(self, market_hash_name: str, usd_to_eur: float) -> Optional[float]:
        cents = self.cents.get(market_hash_name)
        return round(cents / 100.0 * usd_to_eur, 2) if cents else None

def wear_bounds(target_float: float) -> tuple[float, float]:
    if target_float < 0.07: return 0.0, 0.07
    if target_float < 0.15: return 0.07, 0.15
    if target_float < 0.38: return 0.15, 0.38
    if target_float < 0.45: return 0.38, 0.45
    return 0.45, 1.0

async def fetch_listings(client: httpx.AsyncClient, market_hash_name: str, target_float: Optional[float]):
    """Renvoie (annonces, en-têtes). Lève QuotaExceeded, AccessDenied ou httpx.HTTPError."""
    params = {"market_hash_name": market_hash_name, "limit": 50, "sort_by": "lowest_price", "type": "buy_now"}
    if target_float is not None:
        low, high = wear_bounds(target_float)
        params["min_float"] = f"{max(low, target_float - 0.05):.4f}"
        params["max_float"] = f"{min(high, target_float + 0.05):.4f}"

    response = await client.get(LISTINGS_URL, params=params, headers=csfloat_headers(), timeout=10.0)
    if response.status_code == 429:
        error = QuotaExceeded()
        error.headers = response.headers
        raise error
    if response.status_code in (401, 403):
        raise AccessDenied()
    response.raise_for_status()
    data = response.json()
    return (data if isinstance(data, list) else data.get("data") or []), response.headers

def calculate_skin_price(listings: list, target_float: Optional[float], usd_to_eur: float, market_hash_name: str = "") -> dict:
    """
    Algorithme de calcul du prix estimé (outliers, moyenne pondérée par la distance au float)
    et du score de confiance.
    """
    if not listings:
        return {
            "estimated_price": None,
            "lowest_price": None,
            "sample_count": 0,
            "confidence_score": "NONE"
        }

    is_stattrak_target = "StatTrak" in market_hash_name
    is_souvenir_target = "Souvenir" in market_hash_name
    is_star_target = "★" in market_hash_name

    # Étape A : Validation & Filtrage Strict
    valid_listings = []
    for item in listings:
        if not isinstance(item, dict) or 'price' not in item or 'item' not in item:
            continue
        item_info = item['item']
        listing_name = item_info.get('market_hash_name', "")

        st_val = item_info.get('stattrak')
        is_st_listing = bool(st_val) if st_val is not None else ("StatTrak" in listing_name)
        if is_st_listing != is_stattrak_target:
            continue
        if (item_info.get('is_souvenir', False) or "Souvenir" in listing_name) != is_souvenir_target:
            continue
        if is_star_target and ("★" not in listing_name and "★" not in market_hash_name):
            continue

        price_eur = (item['price'] / 100.0) * usd_to_eur
        float_val = item_info.get('float_value')

        valid_listings.append({
            "price_eur": price_eur,
            "float_value": float_val
        })

    if not valid_listings:
        return {
            "estimated_price": None,
            "lowest_price": None,
            "sample_count": 0,
            "confidence_score": "NONE"
        }

    # Étape B : Élimination des Prix Aberrants (IQR)
    valid_listings.sort(key=lambda x: x['price_eur'])
    prices = [x['price_eur'] for x in valid_listings]
    n = len(prices)

    if n >= 4:
        q1 = statistics.quantiles(prices, n=4)[0]
        q3 = statistics.quantiles(prices, n=4)[2]
        iqr = q3 - q1
        lower_bound = q1 - 1.5 * iqr
        upper_bound = q3 + 1.5 * iqr

        cleaned_listings = [
            x for x in valid_listings if lower_bound <= x['price_eur'] <= upper_bound
        ]
        if not cleaned_listings:
            cleaned_listings = valid_listings
    else:
        cleaned_listings = valid_listings

    cleaned_prices = [x['price_eur'] for x in cleaned_listings]
    lowest_price = min(cleaned_prices) if cleaned_prices else None

    # Étape C : Sélection de l'Échantillon & Calcul par Float
    if target_float is None:
        est_price = statistics.median(cleaned_prices)
        sample_count = len(cleaned_prices)
        if sample_count >= 5: confidence = "HIGH"
        elif sample_count >= 3: confidence = "MEDIUM"
        elif sample_count >= 1: confidence = "LOW"
        else: confidence = "NONE"

        return {
            "estimated_price": round(est_price, 2) if est_price is not None else None,
            "lowest_price": round(lowest_price, 2) if lowest_price is not None else None,
            "sample_count": sample_count,
            "confidence_score": confidence
        }

    listings_with_float = [x for x in cleaned_listings if x['float_value'] is not None]
    if not listings_with_float:
        est_price = statistics.median(cleaned_prices)
        sample_count = len(cleaned_prices)
        return {
            "estimated_price": round(est_price, 2) if est_price is not None else None,
            "lowest_price": round(lowest_price, 2) if lowest_price is not None else None,
            "sample_count": sample_count,
            "confidence_score": "LOW" if sample_count >= 1 else "NONE"
        }

    # Fenêtres successives autour du target_float
    narrow_sample = [x for x in listings_with_float if abs(x['float_value'] - target_float) <= 0.015]

    if len(narrow_sample) >= 3:
        selected_sample = narrow_sample
        margin_used = 0.015
    else:
        medium_sample = [x for x in listings_with_float if abs(x['float_value'] - target_float) <= 0.03]
        if len(medium_sample) >= 3:
            selected_sample = medium_sample
            margin_used = 0.03
        else:
            cat_min, cat_max = 0.0, 1.0
            if target_float < 0.07: cat_max = 0.07
            elif target_float < 0.15: cat_min, cat_max = 0.07, 0.15
            elif target_float < 0.38: cat_min, cat_max = 0.15, 0.38
            elif target_float < 0.45: cat_min, cat_max = 0.38, 0.45
            else: cat_min = 0.45

            wear_sample = [x for x in listings_with_float if cat_min <= x['float_value'] <= cat_max]
            if wear_sample:
                selected_sample = wear_sample
                margin_used = 0.05
            else:
                selected_sample = listings_with_float
                margin_used = 1.0

    # Moyenne Pondérée par la Distance
    weighted_sum = 0.0
    total_weight = 0.0
    for item in selected_sample:
        d = abs(item['float_value'] - target_float)
        w = 1.0 / (d + 0.0001)
        weighted_sum += w * item['price_eur']
        total_weight += w

    est_price = weighted_sum / total_weight if total_weight > 0 else statistics.median(cleaned_prices)
    sample_count = len(selected_sample)

    # Étape D : Score de Confiance
    if margin_used == 0.015 and sample_count >= 5:
        confidence = "HIGH"
    elif (margin_used == 0.015 and 3 <= sample_count < 5) or (margin_used == 0.03 and sample_count >= 3):
        confidence = "MEDIUM"
    elif sample_count >= 1:
        confidence = "LOW"
    else:
        confidence = "NONE"

    return {
        "estimated_price": round(est_price, 2) if est_price is not None else None,
        "lowest_price": round(lowest_price, 2) if lowest_price is not None else None,
        "sample_count": sample_count,
        "confidence_score": confidence
    }
