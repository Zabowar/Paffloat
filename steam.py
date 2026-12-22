"""Accès à Steam : profil, inventaire et conversion en objets affichables."""
import json
import logging
from collections import defaultdict
from typing import Optional

import httpx

logger = logging.getLogger("paffloat")

INVENTORY_URL = "https://steamcommunity.com/inventory/{steam_id}/730/2"
PROFILE_URL = "https://steamcommunity.com/profiles/{steam_id}/"
IMAGE_URL = "https://community.steamstatic.com/economy/image/{icon}/330x192"
DEFAULT_AVATAR = "https://avatars.steamstatic.com/fef49e7fa7e1997310d705b2a6158ff8dc1cdfeb_full.jpg"

# Au-delà de 2000 objets par page, Steam répond désormais par une erreur 400.
PAGE_SIZE = 2000
MAX_PAGES = 20

TYPE_MAPPING = {
    "CSGO_Type_Knife": "armes",
    "CSGO_Type_Hands": "gants",
    "Type_CustomPlayer": "agents",
    "CSGO_Type_WeaponCase": "caisses",
    "CSGO_Tool_Sticker": "stickers",
    "CSGO_Tool_Keychain": "porte-cles",
    "CSGO_Tool_Patch": "ecussons",
    "CSGO_Type_Collectible": "pins",
    "CSGO_Type_MusicKit": "kits_musique",
}

STACKABLE_TYPES = {
    "CSGO_Type_WeaponCase", "CSGO_Tool_Sticker", "CSGO_Tool_Keychain",
    "CSGO_Tool_Patch", "CSGO_Type_Collectible",
}

# L'ordre compte : le premier fragment trouvé dans le nom interne l'emporte.
RARITY_COLORS = [
    ("Common", "B0C3D9"), ("Uncommon", "5E98D9"), ("Rare", "4B69FF"), ("Mythical", "8847FF"),
    ("Legendary", "D32CE6"), ("Ancient", "EB4B4B"), ("Contraband", "E4AE33"),
]

class SteamError(Exception):
    """Erreur Steam dont le message est destiné à l'utilisateur."""

def extract_xml_value(text: str, tag: str, default: str) -> str:
    start_tag, end_tag = f"<{tag}><![CDATA[", f"]]></{tag}>"
    start = text.find(start_tag)
    if start == -1:
        return default
    start += len(start_tag)
    end = text.find(end_tag, start)
    return text[start:end] if end != -1 else default

async def fetch_profile(client: httpx.AsyncClient, steam_id: str) -> tuple[str, str]:
    try:
        response = await client.get(PROFILE_URL.format(steam_id=steam_id), params={"xml": 1}, timeout=5.0)
        if response.status_code == 200:
            return (
                extract_xml_value(response.text, "steamID", steam_id),
                extract_xml_value(response.text, "avatarFull", DEFAULT_AVATAR),
            )
    except httpx.HTTPError as exc:
        logger.warning(f"Erreur lors de la récupération du profil Steam: {exc!r}")
    return steam_id, DEFAULT_AVATAR

async def fetch_inventory(client: httpx.AsyncClient, steam_id: str) -> dict:
    """Télécharge toutes les pages de l'inventaire, ou lève SteamError (jamais de résultat partiel)."""
    merged = {"assets": [], "descriptions": [], "asset_properties": []}
    params = {"l": "english", "count": PAGE_SIZE}

    for _ in range(MAX_PAGES):
        try:
            response = await client.get(INVENTORY_URL.format(steam_id=steam_id), params=params, timeout=20.0)
        except httpx.HTTPError as exc:
            raise SteamError("Steam est injoignable pour le moment.") from exc

        if response.status_code in (401, 403):
            raise SteamError("Votre inventaire est privé : rendez-le public dans les paramètres Steam.")
        if response.status_code == 429:
            raise SteamError("Steam limite temporairement les requêtes, nouvel essai automatique dans quelques minutes.")
        try:
            data = response.json() if response.status_code == 200 else None
        except ValueError:
            data = None
        if not isinstance(data, dict) or not data.get("success"):
            raise SteamError(f"Steam n'a pas renvoyé l'inventaire (code {response.status_code}).")

        for key, values in merged.items():
            values.extend(data.get(key) or [])

        if not data.get("more_items"):
            if not merged["assets"] and data.get("total_inventory_count"):
                raise SteamError("Steam a renvoyé un inventaire incomplet.")
            return merged
        params["start_assetid"] = data["last_assetid"]

    raise SteamError("Inventaire trop volumineux.")

def float_category(value: Optional[float]) -> str:
    if value is None: return "N/A"
    if value < 0.07: return "FN"
    if value < 0.15: return "MW"
    if value < 0.38: return "FT"
    if value < 0.45: return "WW"
    return "BS"

def _item_type(tags: list) -> str:
    for tag in tags:
        if tag.get("category") == "Weapon":
            return "armes"
        if tag.get("internal_name") in TYPE_MAPPING:
            return TYPE_MAPPING[tag["internal_name"]]
    return "autre"

def _rarity_color(name: str, tags: list) -> str:
    if "★" in name:
        return "FFD700"
    for tag in tags:
        if tag.get("category") == "Rarity":
            internal_name = tag.get("internal_name", "")
            for fragment, color in RARITY_COLORS:
                if fragment in internal_name:
                    return color
            return tag.get("color", "2c2c2c")
    return "2c2c2c"

def _display_name(name: str, item_type: str) -> str:
    if " | " in name:
        if item_type == "agents":  # « Agent | Faction »
            name = name.split(" | ")[0].strip()
        elif item_type in ("kits_musique", "porte-cles", "ecussons", "pins"):
            name = name.split(" | ")[-1].strip()
    if item_type == "pins":
        name = name.removesuffix(" Pin").strip()
    return name

def to_float(value) -> Optional[float]:
    try:
        return float(value)
    except (TypeError, ValueError):
        return None

def parse_inventory(data: dict) -> list[dict]:
    """Transforme la réponse Steam en objets affichables, sans aucune donnée de prix."""
    descriptions = {(d.get("classid"), d.get("instanceid", "0")): d for d in data["descriptions"]}

    properties = {}
    for group in data["asset_properties"]:
        props = {p.get("propertyid"): p for p in group.get("asset_properties", [])}
        properties[str(group.get("assetid"))] = (
            to_float(props.get(2, {}).get("float_value")),
            props.get(1, {}).get("int_value"),
        )

    items, stacks, parsed = [], {}, {}
    for asset in data["assets"]:
        key = (asset.get("classid"), asset.get("instanceid", "0"))
        if key not in parsed:
            desc = descriptions.get(key, {})
            if desc.get("marketable") != 1:
                parsed[key] = None
            else:
                name, tags = desc.get("name", "Objet inconnu"), desc.get("tags", [])
                item_type = _item_type(tags)
                stackable = any(t.get("internal_name") in STACKABLE_TYPES for t in tags)
                # « (Foil) », « (Holo) »… distinguent des objets empilables au prix très différent.
                shown = name if stackable else name.split(" (")[0]
                parsed[key] = {
                    "name": _display_name(shown, item_type),
                    "market_hash_name": desc.get("market_hash_name", name),
                    "image_url": IMAGE_URL.format(icon=desc.get("icon_url")),
                    "rarity_color": _rarity_color(name, tags),
                    "item_type": item_type,
                    "is_stackable": stackable,
                }
        base = parsed[key]
        if base is None:
            continue

        if base["is_stackable"]:
            stack_id = base["market_hash_name"]
            if stack_id not in stacks:
                stacks[stack_id] = {**base, "asset_id": stack_id, "count": 0, "has_float": False, "asset_ids": []}
                items.append(stacks[stack_id])
            stacks[stack_id]["count"] += int(asset.get("amount") or 1)
            stacks[stack_id]["asset_ids"].append(str(asset["assetid"]))
        else:
            asset_id = str(asset["assetid"])
            value, seed = properties.get(asset_id, (None, None))
            items.append({
                **base, "asset_id": asset_id, "count": 1,
                "float": value, "seed": seed if value is not None else None,
                "has_float": value is not None or base["item_type"] in ("armes", "gants"),
            })
    return items

def batches_quantity(batches: Optional[str]) -> float:
    try:
        return sum(float(b.get("qty") or 0) for b in json.loads(batches or "[]"))
    except (ValueError, TypeError, AttributeError):
        return 0.0

def plan_stack_migration(items: list[dict], skins: dict) -> dict[str, dict]:
    """Reprend les prix d'achat enregistrés par les anciennes versions.

    Elles regroupaient les variantes (« X », « X (Foil) »…) sous un même nom.
    Renvoie {asset_id: {"purchase_price", "batches"}} pour les lignes à écrire.
    """
    groups = defaultdict(list)
    for item in items:
        if item["is_stackable"]:
            groups[item["market_hash_name"].split(" (")[0]].append(item)

    updates = {}
    for legacy_id, variants in groups.items():
        legacy = skins.get(legacy_id)
        own = next((v for v in variants if v["asset_id"] == legacy_id), None)
        missing = [v for v in variants if v["asset_id"] not in skins]

        for item in missing:  # Prix saisi quand l'objet n'était pas encore empilé
            source = next((skins[a] for a in item["asset_ids"] if a in skins and skins[a].purchase_price), None)
            if source:
                updates[item["asset_id"]] = {"purchase_price": source.purchase_price, "batches": source.batches}

        if not legacy or not (legacy.purchase_price or legacy.batches):
            continue
        # Si l'objet sans variante existe et suffit à expliquer les lots, ils lui appartiennent.
        if own and batches_quantity(legacy.batches) <= own["count"]:
            continue
        variants_to_fill = [v for v in missing if v["asset_id"] not in updates]
        if len(variants) == 1 and variants_to_fill:
            updates[variants[0]["asset_id"]] = {"purchase_price": legacy.purchase_price, "batches": legacy.batches}
        elif variants_to_fill:
            # Lots communs à plusieurs variantes : chacune reprend le prix moyen, le total est conservé.
            for item in variants_to_fill + ([own] if own else []):
                updates[item["asset_id"]] = {"purchase_price": legacy.purchase_price, "batches": None}
    return updates
