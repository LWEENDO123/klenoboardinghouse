"""Dynamic university campus registry and cluster helper endpoints."""

import logging
import re
import time
from typing import Any, Dict, List, Optional

from fastapi import APIRouter, Depends, HTTPException
from google.cloud import firestore
from google.cloud.firestore import SERVER_TIMESTAMP
from pydantic import BaseModel, Field

from CUZ.core.firebase import db
from CUZ.core.security import get_current_admin

logger = logging.getLogger("routers.campuses")
router = APIRouter(prefix="/campuses", tags=["Campuses"])

DEFAULT_CAMPUSES: List[Dict[str, Any]] = [
    {
        "code": "UNZAM",
        "name": "UNZA Main Campus",
        "short": "UNZAM",
        "sub": "Main Campus",
        "city": "Lusaka",
        "cluster": "kalingalinga",
        "coords": [-15.393400, 28.328700],
        "crest": "/static/assets/images/UNZA.png",
        "builtin": True,
    },
    {
        "code": "CUZM",
        "name": "Cavendish Main Campus",
        "short": "CUZM",
        "sub": "Main Campus",
        "city": "Lusaka",
        "cluster": "cuzm",
        "coords": [-15.403314, 28.278487],
        "crest": "/static/assets/images/CUZ.jpg",
        "builtin": True,
    },
    {
        "code": "CUZMED",
        "name": "Cavendish Medical Campus",
        "short": "CUZMED",
        "sub": "Medical Campus",
        "city": "Lusaka",
        "cluster": "kalingalinga",
        "coords": [-15.404706, 28.331178],
        "crest": "/static/assets/images/CUZ.jpg",
        "builtin": True,
    },
    {
        "code": "UNILUSM",
        "name": "UNILUS Main Campus",
        "short": "UNILUSM",
        "sub": "Main Campus",
        "city": "Lusaka",
        "cluster": "kalingalinga",
        "coords": [-15.401500, 28.313500],
        "crest": "/static/assets/images/UNILUS.jpg",
        "builtin": True,
    },
    {
        "code": "CHRESO",
        "name": "Chreso University",
        "short": "CHRESO",
        "sub": "Lusaka",
        "city": "Lusaka",
        "cluster": "kalingalinga",
        "coords": [-15.406200, 28.336000],
        "crest": "/static/assets/images/CHRESO.png",
        "builtin": True,
    },
]

_BUILTIN_MAP: Dict[str, Dict[str, Any]] = {c["code"]: dict(c) for c in DEFAULT_CAMPUSES}
_BUILTIN_CODES = tuple(c["code"] for c in DEFAULT_CAMPUSES)

_CACHE_TTL_SEC = 30.0
_campus_cache: Dict[str, Any] = {"loaded_at": 0.0, "items": None}


def invalidate_campus_cache() -> None:
    """Clear the cached campus catalog after admin/boardinghouse writes."""
    _campus_cache["loaded_at"] = 0.0
    _campus_cache["items"] = None


def sanitize_campus_code(raw: str) -> str:
    """Normalize a campus code into uppercase alphanumeric/underscore identifier."""
    clean = re.sub(r"[^A-Z0-9_]", "", str(raw or "").strip().upper())
    return clean


def _normalize_entry(code: str, raw: Optional[dict], builtin: bool) -> Dict[str, Any]:
    base = dict(_BUILTIN_MAP.get(code, {}))
    src = dict(raw or {})
    name = str(src.get("name") or base.get("name") or code).strip()
    short = str(src.get("short") or base.get("short") or code).strip().upper()
    city = str(src.get("city") or base.get("city") or "Lusaka").strip()
    sub = str(src.get("sub") or base.get("sub") or city or "Campus").strip()
    cluster = str(src.get("cluster") or base.get("cluster") or code.lower()).strip().lower()
    crest = str(src.get("crest") or base.get("crest") or "/static/assets/images/UNZA.png").strip()
    coords = src.get("coords") if isinstance(src.get("coords"), list) and len(src.get("coords")) == 2 else base.get("coords")
    return {
        "code": code,
        "name": name,
        "short": short,
        "sub": sub,
        "city": city,
        "cluster": cluster,
        "coords": coords,
        "crest": crest,
        "builtin": builtin,
    }


def list_all_campuses(force_refresh: bool = False) -> List[Dict[str, Any]]:
    """Return built-in campuses merged with custom Firestore CONFIG/campuses entries."""
    now = time.monotonic()
    if (
        not force_refresh
        and _campus_cache["items"] is not None
        and (now - _campus_cache["loaded_at"]) < _CACHE_TTL_SEC
    ):
        return [dict(c) for c in _campus_cache["items"]]

    merged: Dict[str, Dict[str, Any]] = {
        code: _normalize_entry(code, cfg, builtin=True)
        for code, cfg in _BUILTIN_MAP.items()
    }

    try:
        snap = db.collection("CONFIG").document("campuses").get()
        if snap.exists:
            data = snap.to_dict() or {}
            for raw_code, item in data.items():
                if not isinstance(item, dict):
                    continue
                code = sanitize_campus_code(raw_code)
                if not code:
                    continue
                merged[code] = _normalize_entry(code, item, builtin=(code in _BUILTIN_MAP))
    except Exception as exc:
        logger.warning("Could not read CONFIG/campuses from Firestore: %s", exc)

    ordered: List[Dict[str, Any]] = [merged[c] for c in _BUILTIN_CODES if c in merged]
    custom_codes = sorted(c for c in merged.keys() if c not in _BUILTIN_MAP)
    for c in custom_codes:
        ordered.append(merged[c])

    _campus_cache["items"] = [dict(c) for c in ordered]
    _campus_cache["loaded_at"] = now
    return ordered


def ensure_campus_registered(
    code: str,
    *,
    name: Optional[str] = None,
    short: Optional[str] = None,
    sub: Optional[str] = None,
    city: Optional[str] = None,
    cluster: Optional[str] = None,
    coords: Optional[List[float]] = None,
    crest: Optional[str] = None,
    persist_builtin_override: bool = False,
) -> Dict[str, Any]:
    """Ensure HOME/{code} exists and persist custom campus metadata into CONFIG/campuses."""
    clean_code = sanitize_campus_code(code)
    if len(clean_code) < 2 or len(clean_code) > 20:
        raise ValueError("Campus code must be 2–20 alphanumeric characters (A-Z, 0-9, _).")

    home_ref = db.collection("HOME").document(clean_code)
    if not home_ref.get().exists:
        home_ref.set({
            "created_at": SERVER_TIMESTAMP,
            "status": "active",
            "name": (name or _BUILTIN_MAP.get(clean_code, {}).get("name") or clean_code),
            "description": f"Auto-created HOME/{clean_code}",
        })

    is_builtin = clean_code in _BUILTIN_MAP
    has_explicit_details = any(
        val is not None and str(val).strip() != ""
        for val in (name, short, sub, city, cluster, crest)
    ) or (isinstance(coords, list) and len(coords) == 2)

    if is_builtin and not persist_builtin_override:
        invalidate_campus_cache()
        for c in list_all_campuses(force_refresh=True):
            if c["code"] == clean_code:
                return c
        return dict(_BUILTIN_MAP[clean_code])

    existing = {}
    try:
        cfg_snap = db.collection("CONFIG").document("campuses").get()
        if cfg_snap.exists:
            raw_map = cfg_snap.to_dict() or {}
            if isinstance(raw_map.get(clean_code), dict):
                existing = dict(raw_map[clean_code])
    except Exception:
        existing = {}

    if not is_builtin or (persist_builtin_override and has_explicit_details):
        payload = {
            "code": clean_code,
            "name": (name or existing.get("name") or clean_code).strip(),
            "short": (short or existing.get("short") or clean_code).strip().upper(),
            "sub": (sub or city or existing.get("sub") or "Campus").strip(),
            "city": (city or existing.get("city") or "Lusaka").strip(),
            "cluster": (cluster or existing.get("cluster") or clean_code.lower()).strip().lower(),
            "crest": (crest or existing.get("crest") or "/static/assets/images/UNZA.png").strip(),
        }
        if isinstance(coords, list) and len(coords) == 2:
            payload["coords"] = [float(coords[0]), float(coords[1])]
        elif isinstance(existing.get("coords"), list) and len(existing.get("coords")) == 2:
            payload["coords"] = existing["coords"]

        if existing or not is_builtin or persist_builtin_override:
            db.collection("CONFIG").document("campuses").set(
                {clean_code: payload},
                merge=True,
            )

    invalidate_campus_cache()
    for c in list_all_campuses(force_refresh=True):
        if c["code"] == clean_code:
            return c
    return _normalize_entry(clean_code, existing, builtin=is_builtin)


def get_dynamic_cluster_codes(code: str) -> List[str]:
    """Return all campus codes sharing the same cluster group as `code`."""
    clean = sanitize_campus_code(code)
    if not clean:
        return []
    campuses = list_all_campuses()
    match = next((c for c in campuses if c["code"] == clean), None)
    if not match:
        return [clean]
    cluster_key = str(match.get("cluster") or "").strip().lower()
    if not cluster_key:
        return [clean]
    peers = [c["code"] for c in campuses if str(c.get("cluster") or "").strip().lower() == cluster_key]
    return peers or [clean]


class CampusCreatePayload(BaseModel):
    code: str = Field(..., min_length=2, max_length=20)
    name: str = Field(..., min_length=2, max_length=80)
    short: Optional[str] = Field(None, max_length=20)
    sub: Optional[str] = Field(None, max_length=40)
    city: Optional[str] = Field("Lusaka", max_length=40)
    cluster: Optional[str] = Field(None, max_length=40)
    lat: Optional[float] = None
    lng: Optional[float] = None
    crest: Optional[str] = None


@router.get("/", response_model=dict)
@router.get("", response_model=dict)
async def get_campuses():
    """Public list of built-in and admin-created university campuses."""
    return {"data": list_all_campuses()}


@router.post("/admin", response_model=dict)
async def create_or_update_campus(
    payload: CampusCreatePayload,
    current_user: dict = Depends(get_current_admin),
):
    """Create or update a university campus and auto-initialize HOME/{code}."""
    coords = None
    if payload.lat is not None and payload.lng is not None:
        if not (-90 <= payload.lat <= 90 and -180 <= payload.lng <= 180):
            raise HTTPException(status_code=400, detail="Invalid campus GPS coordinates.")
        coords = [float(payload.lat), float(payload.lng)]

    try:
        campus = ensure_campus_registered(
            payload.code,
            name=payload.name,
            short=payload.short,
            sub=payload.sub,
            city=payload.city,
            cluster=payload.cluster,
            coords=coords,
            crest=payload.crest,
            persist_builtin_override=True,
        )
        return {
            "message": f"Campus {campus['code']} saved",
            "campus": campus,
            "data": list_all_campuses(force_refresh=True),
        }
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    except Exception as exc:
        logger.exception("Error saving campus %s: %s", payload.code, exc)
        raise HTTPException(status_code=500, detail=f"Failed to save campus: {str(exc)}")


@router.delete("/admin/{code}", response_model=dict)
async def delete_custom_campus(
    code: str,
    current_user: dict = Depends(get_current_admin),
):
    """Delete an admin-created campus entry from CONFIG/campuses (built-in campuses cannot be removed)."""
    clean_code = sanitize_campus_code(code)
    if clean_code in _BUILTIN_MAP:
        raise HTTPException(status_code=400, detail="Built-in campuses cannot be deleted.")

    cfg_ref = db.collection("CONFIG").document("campuses")
    snap = cfg_ref.get()
    if not snap.exists or clean_code not in (snap.to_dict() or {}):
        raise HTTPException(status_code=404, detail="Custom campus not found.")

    cfg_ref.update({clean_code: firestore.DELETE_FIELD})
    invalidate_campus_cache()
    return {
        "message": f"Custom campus {clean_code} removed",
        "data": list_all_campuses(force_refresh=True),
    }
