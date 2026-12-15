# CUZ/utils/commute.py
"""
Pre-computed walking commute estimates from a boarding house to each campus.

Why pre-compute?
  Live GPS / routing every time a student scrolls is CPU and battery heavy.
  Instead we calculate the walk once on the server (when a boarding house is
  created, its coordinates change, or an admin runs the backfill) and store the
  result on the document. Clients then simply READ the stored values.

Method:
  1. Great-circle (haversine) distance between the boarding house and campus gate.
  2. Multiply by a street "detour" factor, because people walk on roads, not in
     straight lines (typical urban route circuity is ~1.2-1.4).
  3. Divide by the average walking speed of people aged 15-29.
     Research on comfortable walking speed (e.g. Bohannon 1997/2011) puts
     ages 15-29 at roughly 1.34-1.43 m/s -> we use 1.39 m/s (~5.0 km/h).
"""
import math
from datetime import datetime
from typing import Dict, List, Optional, Tuple

# Average comfortable walking speed for people aged 15-29 (metres per second).
WALKING_SPEED_MPS = 1.39
# Street-network detour factor applied to the straight-line distance.
ROUTE_DETOUR_FACTOR = 1.3
# Version tag so we know which formula produced stored values.
COMMUTE_MODEL_VERSION = "walk-v1"

# Campus main-gate coordinates (lat, lon).
# NOTE: verify on Google Maps and adjust if needed; values can also be
# overridden at runtime through Firestore CONFIG/campuses (see load_campuses).
CAMPUSES: Dict[str, dict] = {
    "UNZAM": {"name": "UNZA Main Campus", "coords": (-15.393400, 28.328700)},
    "CUZM": {"name": "Cavendish Main Campus", "coords": (-15.403314, 28.278487)},
    "CUZMED": {"name": "Cavendish Medical Campus", "coords": (-15.404706, 28.331178)},
    "UNILUSM": {"name": "UNILUS Main Campus", "coords": (-15.401500, 28.313500)},
    "CHRESO": {"name": "Chreso University", "coords": (-15.406200, 28.336000)},
}


def haversine_m(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    """Great-circle distance in metres."""
    r = 6371000.0
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp = math.radians(lat2 - lat1)
    dl = math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * r * math.atan2(math.sqrt(a), math.sqrt(1 - a))


def _parse_coords(value) -> Optional[Tuple[float, float]]:
    try:
        if isinstance(value, dict):
            lat, lon = value.get("lat"), value.get("lon", value.get("lng"))
        elif isinstance(value, (list, tuple)) and len(value) == 2:
            lat, lon = value
        else:
            return None
        lat, lon = float(lat), float(lon)
        if -90 <= lat <= 90 and -180 <= lon <= 180:
            return lat, lon
    except (TypeError, ValueError):
        pass
    return None


def load_campuses(db=None) -> Dict[str, dict]:
    """Return campus table, merged with optional Firestore CONFIG/campuses overrides."""
    campuses = {k: dict(v) for k, v in CAMPUSES.items()}
    if db is None:
        return campuses
    try:
        snap = db.collection("CONFIG").document("campuses").get()
        if snap.exists:
            for code, item in (snap.to_dict() or {}).items():
                if not isinstance(item, dict):
                    continue
                coords = _parse_coords(item.get("coords"))
                if coords:
                    campuses[code.upper()] = {"name": item.get("name") or code, "coords": coords}
    except Exception:
        pass
    return campuses


def house_coords(data: dict) -> Optional[Tuple[float, float]]:
    """Pick the best stored coordinates for a boarding house document."""
    return _parse_coords(data.get("GPS_coordinates")) or _parse_coords(data.get("yango_coordinates"))


def compute_commute(coords, campuses: Optional[Dict[str, dict]] = None) -> Optional[dict]:
    """
    Build the stored `commute` map for a boarding house.

    Returns e.g.
      {
        "UNZAM": {"campus": "UNZA Main Campus", "straight_m": 640,
                  "distance_m": 832, "walk_minutes": 10},
        ...,
        "_meta": {"model": "walk-v1", "speed_mps": 1.39, "detour": 1.3, "computed_at": "..."}
      }
    """
    point = _parse_coords(coords)
    if not point:
        return None
    campuses = campuses or CAMPUSES
    result: Dict[str, dict] = {}
    for code, campus in campuses.items():
        clat, clon = campus["coords"]
        straight = haversine_m(point[0], point[1], clat, clon)
        walk_distance = straight * ROUTE_DETOUR_FACTOR
        minutes = max(1, math.ceil(walk_distance / WALKING_SPEED_MPS / 60))
        result[code] = {
            "campus": campus["name"],
            "straight_m": int(round(straight)),
            "distance_m": int(round(walk_distance)),
            "walk_minutes": int(minutes),
        }
    result["_meta"] = {
        "model": COMMUTE_MODEL_VERSION,
        "speed_mps": WALKING_SPEED_MPS,
        "detour": ROUTE_DETOUR_FACTOR,
        "computed_at": datetime.utcnow().isoformat() + "Z",
    }
    return result


def commute_for_house(data: dict, campuses: Optional[Dict[str, dict]] = None) -> Optional[dict]:
    coords = house_coords(data or {})
    return compute_commute(coords, campuses) if coords else None


def pick_campus(commute: Optional[dict], university: Optional[str]) -> Optional[dict]:
    """Return the commute entry for the student's campus, falling back to the nearest."""
    if not isinstance(commute, dict):
        return None
    entries = {k: v for k, v in commute.items() if not k.startswith("_") and isinstance(v, dict)}
    if not entries:
        return None
    from CUZ.core.config import expand_university_aliases
    for candidate in expand_university_aliases([university]):
        if candidate in entries:
            return {"code": candidate, **entries[candidate]}
    code, best = min(entries.items(), key=lambda kv: kv[1].get("walk_minutes", 10 ** 6))
    return {"code": code, **best}


def recompute_all(db) -> dict:
    """Backfill / refresh commute on every boarding house document (global + scoped copies)."""
    campuses = load_campuses(db)
    stats = {"updated": 0, "skipped_no_coords": 0, "paths": []}

    def _apply(doc_ref, data: dict):
        commute = commute_for_house(data, campuses)
        if not commute:
            stats["skipped_no_coords"] += 1
            return None
        doc_ref.update({"commute": commute})
        stats["updated"] += 1
        stats["paths"].append(doc_ref.path)
        return commute

    global_commutes: Dict[str, dict] = {}
    for doc in db.collection("BOARDINGHOUSES").stream():
        commute = _apply(doc.reference, doc.to_dict() or {})
        if commute:
            global_commutes[doc.id] = commute

    for uni_doc in db.collection("HOME").list_documents():
        for sub in ("BOARDHOUSE", "boardinghouse"):
            for doc in uni_doc.collection(sub).stream():
                data = doc.to_dict() or {}
                if doc.id in global_commutes and not house_coords(data):
                    doc.reference.update({"commute": global_commutes[doc.id]})
                    stats["updated"] += 1
                    stats["paths"].append(doc.reference.path)
                else:
                    _apply(doc.reference, data)
    return stats


def detect_nearby_campuses(coords, campuses: Optional[Dict[str, dict]] = None) -> dict:
    """
    Detect the nearest campus and its cluster / nearby campuses from GPS coordinates.
    Returns:
      - universities: ordered unique list starting with the nearest campus's cluster
      - nearest_campus / nearest_campus_name / walk_minutes / distance_m / cluster_label / commute
    """
    from CUZ.core.config import CLUSTERS, resolve_notification_universities

    commute = compute_commute(coords, campuses)
    if not commute:
        return {
            "universities": ["UNZAM"],
            "nearest_campus": "UNZAM",
            "nearest_campus_name": "UNZA Main Campus",
            "walk_minutes": None,
            "distance_m": None,
            "cluster_label": "UNZAM",
            "commute": None,
        }

    entries = {k: v for k, v in commute.items() if not k.startswith("_") and isinstance(v, dict)}
    nearest_code, nearest_info = min(entries.items(), key=lambda kv: kv[1].get("straight_m", 10 ** 9))

    cluster_unis = resolve_notification_universities([nearest_code], expand_cluster=True)
    for code, info in sorted(entries.items(), key=lambda kv: kv[1].get("straight_m", 10 ** 9)):
        if info.get("straight_m", 10 ** 9) <= 3000 and code not in cluster_unis:
            cluster_unis.append(code)

    if not cluster_unis:
        cluster_unis = [nearest_code]

    cluster_label = (
        "UNZA / CHRESO / UNILUSM / CUZMED Cluster"
        if set(CLUSTERS.get("UNZAM", [])).issubset(set(cluster_unis))
        else ", ".join(cluster_unis)
    )

    return {
        "universities": cluster_unis,
        "nearest_campus": nearest_code,
        "nearest_campus_name": nearest_info.get("campus", nearest_code),
        "walk_minutes": nearest_info.get("walk_minutes"),
        "distance_m": nearest_info.get("distance_m"),
        "cluster_label": cluster_label,
        "commute": commute,
    }
