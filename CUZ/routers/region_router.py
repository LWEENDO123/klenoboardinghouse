# CUZ/routers/region_router.py
import logging
import math
import time
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Tuple

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field

from CUZ.core.firebase import db
from CUZ.core.security import get_current_admin

logger = logging.getLogger("routers.region_router")
router = APIRouter(prefix="/regions", tags=["Regions"])

# Bootstrap defaults (overlaid by Firestore REGIONS/{slug} documents)
DEFAULT_REGIONS: Dict[str, dict] = {
    "kalingalinga": {
        "slug": "kalingalinga",
        "name": "Kalingalinga",
        "center": [-15.404706, 28.331178],  # Cavendish Medical, UNZA, Chreso, UNILUS Main
        "radius_km": 5.0,
        "correction_m": 8.0,
        "active": True,
        "discovery_active": False,
    },
    "cuz": {
        "slug": "cuz",
        "name": "Cavendish Main Campus",
        "center": [-15.403314, 28.278487],  # Cavendish University Main Campus
        "radius_km": 5.0,
        "correction_m": 8.0,
        "active": True,
        "discovery_active": False,
    },
    "lusaka_west": {
        "slug": "lusaka_west",
        "name": "Lusaka West",
        "center": [-15.4098313, 28.206743],
        "radius_km": 5.0,
        "correction_m": 8.0,
        "active": True,
        "discovery_active": False,
    },
}

# Legacy coordinate fallback only for unmigrated boarding houses
LEGACY_BOARDINGHOUSE_COORDS: Dict[str, Tuple[float, float]] = {
    "beza_accommodation": (-15.405442, 28.336161),
    "petronela_boardinghouse": (-15.402681, 28.334535),
    "chanowa_boardinghouse": (-15.402292, 28.337543),
    "ms_phonebe_boardinghouse": (-15.408036, 28.338331),
    "clempark_boardinghouse": (-15.409761, 28.325521),
    "big_brother_accommodation": (-15.412493, 28.321370),
    "mr_banda_kasoma_boardinghouse": (-15.412121, 28.319557),
    "house_of_grace_boardinghouse": (-15.403709, 28.329916),
    "georges_boardinghouse": (-15.403711, 28.332782),
    "classy_boardinghouse": (-15.408111, 28.344221),
    "Mr solomon": (-15.405278, 28.283278),
    "mr_tembo_boardinghouse": (-15.386688, 28.284536),
    "mr_tembo_second_boardinghouse": (-15.386915, 28.284082),
}

_REGION_CACHE_TTL_SEC = 60.0
_region_cache: Dict[str, Any] = {
    "loaded_at": 0.0,
    "regions": {},
    "all_regions": {},
}


def invalidate_region_cache() -> None:
    """Clear the in-memory region cache so subsequent calls reload from Firestore."""
    _region_cache["loaded_at"] = 0.0
    _region_cache["regions"] = {}
    _region_cache["all_regions"] = {}


def _parse_lat_lon(value: Any) -> Optional[Tuple[float, float]]:
    try:
        if isinstance(value, dict):
            lat, lon = value.get("lat"), value.get("lon", value.get("lng"))
        elif isinstance(value, (list, tuple)) and len(value) == 2:
            lat, lon = value[0], value[1]
        else:
            return None
        lat_f, lon_f = float(lat), float(lon)
        if -90.0 <= lat_f <= 90.0 and -180.0 <= lon_f <= 180.0:
            return lat_f, lon_f
    except (TypeError, ValueError):
        pass
    return None


def _normalize_region_doc(slug: str, raw: dict) -> Optional[dict]:
    coords = _parse_lat_lon(raw.get("center"))
    if not coords:
        return None
    return {
        "slug": slug,
        "name": str(raw.get("name") or slug),
        "center": [coords[0], coords[1]],
        "radius_km": float(raw.get("radius_km", 5.0)),
        "correction_m": float(raw.get("correction_m", 8.0)),
        "active": bool(raw.get("active", True)),
        "discovery_active": bool(raw.get("discovery_active", False)),
    }


def load_regions(force_refresh: bool = False, include_inactive: bool = False) -> Dict[str, dict]:
    """
    Load region configurations by overlaying Firestore REGIONS/{slug} documents
    on top of DEFAULT_REGIONS, cached in-memory for 60 seconds.
    """
    now = time.monotonic()
    if not force_refresh and _region_cache["loaded_at"] > 0 and (now - _region_cache["loaded_at"]) < _REGION_CACHE_TTL_SEC:
        key = "all_regions" if include_inactive else "regions"
        return {k: dict(v) for k, v in _region_cache[key].items()}

    merged_all: Dict[str, dict] = {
        k: {**v, "center": list(v["center"])}
        for k, v in DEFAULT_REGIONS.items()
    }

    try:
        for doc in db.collection("REGIONS").stream():
            slug = doc.id.strip().lower()
            data = doc.to_dict() or {}
            normalized = _normalize_region_doc(slug, data)
            if normalized:
                merged_all[slug] = normalized
            elif data.get("active") is False and slug in merged_all:
                merged_all[slug]["active"] = False
    except Exception as e:
        logger.warning("[Regions] Failed loading Firestore REGIONS; using cached/default regions: %s", e)

    active_only = {k: v for k, v in merged_all.items() if v.get("active", True)}
    _region_cache["loaded_at"] = now
    _region_cache["all_regions"] = merged_all
    _region_cache["regions"] = active_only

    target = merged_all if include_inactive else active_only
    return {k: dict(v) for k, v in target.items()}


def get_region_config(region: Optional[str]) -> Optional[dict]:
    if not region:
        return None
    slug = region.strip().lower()
    return load_regions().get(slug)


def haversine(lat1, lon1, lat2, lon2):
    """Distance in km between two coordinates."""
    R = 6371
    dlat = math.radians(lat2 - lat1)
    dlon = math.radians(lon2 - lon1)
    a = (
        math.sin(dlat / 2) ** 2
        + math.cos(math.radians(lat1))
        * math.cos(math.radians(lat2))
        * math.sin(dlon / 2) ** 2
    )
    return R * (2 * math.atan2(math.sqrt(a), math.sqrt(1 - a)))


def recalculate_origin(
    origin_lat: float,
    origin_lon: float,
    region: Optional[str] = None,
    drift_limit_km: Optional[float] = None,
) -> Tuple[float, float]:
    """
    If region is provided and active in Firestore/defaults, use its regional center
    for recalibration before returning final coordinates.
    """
    cfg = get_region_config(region)
    if not cfg:
        return origin_lat, origin_lon

    center_lat, center_lon = cfg["center"]
    limit_km = float(drift_limit_km if drift_limit_km is not None else cfg.get("radius_km", 5.0))
    distance = haversine(origin_lat, origin_lon, center_lat, center_lon)

    if distance > limit_km:
        logger.debug("[Recalc] Routing via %s center (%s, %s) -> Distance: %.2fkm", region, center_lat, center_lon, distance)
        return center_lat, center_lon

    offset_lat = center_lat + (origin_lat - center_lat) * 0.95
    offset_lon = center_lon + (origin_lon - center_lon) * 0.95
    return offset_lat, offset_lon


def resolve_region_offset(
    region: Optional[str],
    dest_lat: float,
    dest_lon: float,
    correction_m: Optional[float] = None,
) -> Tuple[float, float]:
    """
    Applies a small directional offset (in meters) based on the active regional center
    to correct visual drift on Google/Yango maps.
    """
    cfg = get_region_config(region)
    if not cfg:
        return dest_lat, dest_lon

    center_lat, center_lon = cfg["center"]
    eff_correction = float(correction_m if correction_m is not None else cfg.get("correction_m", 8.0))

    m_per_deg_lat = 111_320
    m_per_deg_lon = 111_320 * math.cos(math.radians(center_lat))

    diff_lat = dest_lat - center_lat
    diff_lon = dest_lon - center_lon

    adj_lat = dest_lat + (eff_correction / m_per_deg_lat) * (1 if diff_lat >= 0 else -1)
    adj_lon = dest_lon + (eff_correction / m_per_deg_lon) * (1 if diff_lon >= 0 else -1)

    return round(adj_lat, 6), round(adj_lon, 6)


def get_boardinghouse_coords(
    region: Optional[str],
    house_id: str,
    university: Optional[str] = None,
) -> Tuple[float, float]:
    """
    Look up boarding house coordinates from Firestore first, falling back to legacy slugs.
    Lookup order:
      1. BOARDINGHOUSES/{house_id}
      2. HOME/{university}/BOARDHOUSE/{house_id} & HOME/{university}/boardinghouse/{house_id}
      3. BOARDINGHOUSES where legacy_key == house_id
      4. LEGACY_BOARDINGHOUSE_COORDS (deprecated migration fallback)
    """
    try:
        doc = db.collection("BOARDINGHOUSES").document(house_id).get()
        if doc.exists:
            data = doc.to_dict() or {}
            coords = _parse_lat_lon(data.get("yango_coordinates")) or _parse_lat_lon(data.get("GPS_coordinates"))
            if coords:
                return coords

        if university:
            for sub in ("BOARDHOUSE", "boardinghouse"):
                sub_doc = db.collection("HOME").document(university).collection(sub).document(house_id).get()
                if sub_doc.exists:
                    data = sub_doc.to_dict() or {}
                    coords = _parse_lat_lon(data.get("yango_coordinates")) or _parse_lat_lon(data.get("GPS_coordinates"))
                    if coords:
                        return coords

        legacy_docs = db.collection("BOARDINGHOUSES").where("legacy_key", "==", house_id).limit(1).stream()
        for ldoc in legacy_docs:
            data = ldoc.to_dict() or {}
            coords = _parse_lat_lon(data.get("yango_coordinates")) or _parse_lat_lon(data.get("GPS_coordinates"))
            if coords:
                return coords
    except Exception as e:
        logger.warning("[Coords] Firestore lookup error for house_id=%s: %s", house_id, e)

    legacy = LEGACY_BOARDINGHOUSE_COORDS.get(house_id)
    if legacy:
        logger.warning("[Coords] Using legacy fallback coordinates for '%s'; migrate this property to Firestore.", house_id)
        return legacy

    raise ValueError(f"Boarding house '{house_id}' coordinates not found")


# ----------------------
# Region Admin & Discovery Endpoints
# ----------------------
class RegionUpsertRequest(BaseModel):
    slug: str = Field(..., min_length=2, max_length=64)
    name: str = Field(..., min_length=2, max_length=120)
    center: List[float] = Field(..., min_items=2, max_items=2)
    radius_km: float = Field(default=5.0, gt=0.1, le=50.0)
    correction_m: float = Field(default=8.0, ge=0.0, le=100.0)
    active: bool = True
    discovery_active: bool = False


@router.get("")
def list_regions(include_inactive: bool = Query(False)):
    """Return active (or all) configured Kleno regions."""
    regions = load_regions(include_inactive=include_inactive)
    return {"regions": list(regions.values()), "total": len(regions)}


@router.post("/admin")
def upsert_region(
    req: RegionUpsertRequest,
    current_user: dict = Depends(get_current_admin),
):
    """Create or update a region boundary/center in Firestore REGIONS/{slug}."""
    coords = _parse_lat_lon(req.center)
    if not coords:
        raise HTTPException(status_code=400, detail="Invalid center coordinates [lat, lon]")

    slug = req.slug.strip().lower().replace(" ", "_")
    payload = {
        "slug": slug,
        "name": req.name.strip(),
        "center": [coords[0], coords[1]],
        "radius_km": float(req.radius_km),
        "correction_m": float(req.correction_m),
        "active": bool(req.active),
        "discovery_active": bool(req.discovery_active),
        "updated_at": datetime.now(timezone.utc).isoformat(),
    }
    db.collection("REGIONS").document(slug).set(payload, merge=True)
    invalidate_region_cache()
    return {"ok": True, "region": payload}


@router.delete("/admin/{slug}")
def deactivate_region(
    slug: str,
    hard: bool = Query(False),
    current_user: dict = Depends(get_current_admin),
):
    """Deactivate (or delete) a region from Firestore REGIONS."""
    norm_slug = slug.strip().lower()
    ref = db.collection("REGIONS").document(norm_slug)
    if hard:
        ref.delete()
    else:
        ref.set({"slug": norm_slug, "active": False, "updated_at": datetime.now(timezone.utc).isoformat()}, merge=True)
    invalidate_region_cache()
    return {"ok": True, "slug": norm_slug, "deleted": hard, "active": False}


@router.post("/admin/seed")
def seed_default_regions(
    overwrite: bool = Query(False),
    current_user: dict = Depends(get_current_admin),
):
    """Idempotently seed DEFAULT_REGIONS into Firestore REGIONS collection."""
    seeded = []
    skipped = []
    now_iso = datetime.now(timezone.utc).isoformat()
    for slug, cfg in DEFAULT_REGIONS.items():
        ref = db.collection("REGIONS").document(slug)
        snap = ref.get()
        if snap.exists and not overwrite:
            skipped.append(slug)
            continue
        ref.set({**cfg, "updated_at": now_iso}, merge=True)
        seeded.append(slug)
    invalidate_region_cache()
    return {"ok": True, "seeded": seeded, "skipped": skipped}


def build_yango_link(
    end_lat: float,
    end_lon: float,
    start_lat: Optional[float] = None,
    start_lon: Optional[float] = None,
) -> str:
    """Build a Yango main-app universal link."""
    if start_lat is not None and start_lon is not None:
        return (
            f"https://yango.com/adj/yango"
            f"?start-lon={start_lon}&start-lat={start_lat}"
            f"&end-lon={end_lon}&end-lat={end_lat}"
        )
    return f"https://yango.com/adj/yango?end-lon={end_lon}&end-lat={end_lat}"


def build_yango_link_bundle(
    end_lat: float,
    end_lon: float,
    start_lat: Optional[float] = None,
    start_lon: Optional[float] = None,
    tariff: str = "econom",
    lang: str = "en",
    ref: Optional[str] = None,
) -> dict:
    """Build main Yango app link, Yango Lite web order link, and native scheme deep link."""
    app_link = build_yango_link(
        end_lat=end_lat,
        end_lon=end_lon,
        start_lat=start_lat,
        start_lon=start_lon,
    )
    if start_lat is not None and start_lon is not None:
        lite_link = (
            f"https://yango.com/en_int/order/"
            f"?gfrom={start_lat},{start_lon}&gto={end_lat},{end_lon}"
            f"&tariff={tariff}&lang={lang}"
        )
        deep_link = (
            f"yango://route?start-lat={start_lat}&start-lon={start_lon}"
            f"&end-lat={end_lat}&end-lon={end_lon}"
        )
    else:
        lite_link = (
            f"https://yango.com/en_int/order/"
            f"?gto={end_lat},{end_lon}&tariff={tariff}&lang={lang}"
        )
        deep_link = f"yango://route?end-lat={end_lat}&end-lon={end_lon}"

    if ref:
        deep_link = f"{deep_link}&ref={ref}"

    return {
        "link": app_link,
        "app_link": app_link,
        "lite_link": lite_link,
        "browser_link": app_link,
        "deep_link": deep_link,
    }
