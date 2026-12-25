# CUZ/HOME/user_routes.py
import logging
import math
import re
from typing import Optional, List
from datetime import datetime, timezone

from fastapi import APIRouter, Body, Query, Depends, HTTPException, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel
from CUZ.yearbook.profile.storage import s3_client, RAILWAY_BUCKET 





from CUZ.USERS.firebase import db
from CUZ.core.config import expand_university_aliases
from CUZ.HOME.models import BoardingHouseHomepage, BoardingHouseSummary
from CUZ.HOME.security import get_current_user, get_premium_student
from CUZ.USERS.security import get_admin_or_landlord
from CUZ.payment.firestore_adapter import (
    get_student_record,
    reveal_landlord_contact_atomic,
    save_availability_report,
    _normalize_id_list,
)
from CUZ.routers.region_router import build_yango_link, build_yango_link_bundle, get_boardinghouse_coords, resolve_region_offset

FREE_CONTACT_UNLOCK_LIMIT = 3
FREE_CONTACT_COOLDOWN_HOURS = 24
PREMIUM_MONTHLY_CONTACT_LIMIT = 15
from CUZ.utils.commute import commute_for_house, pick_campus
from CUZ.utils.token_utils import build_opaque_yango_response, generate_location_token, decode_location_token

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/home", tags=["HOME"])

# Example region dictionary (keep or import your real REGIONS)
REGIONS = {
    "lusaka_west": ["UNZAM", "CUZM"],
    # add other regions as needed
}



logger = logging.getLogger("bucket_inspect")

def list_admin_bucket_contents():
    try:
        prefix = "ALL/adminL-id/"
        resp = s3_client.list_objects_v2(Bucket=RAILWAY_BUCKET, Prefix=prefix)
        contents = resp.get("Contents", [])
        if not contents:
            logger.warning(f"No objects found under prefix {prefix}")
            return []

        keys = [obj["Key"] for obj in contents]
        logger.info(f"Found {len(keys)} objects under {prefix}")
        for k in keys:
            print(k)
        return keys
    except Exception as e:
        logger.exception(f"Error listing bucket contents: {e}")
        return []



# -------------------------
# Helper: Normalize Firestore media URLs
def normalize_media_url(url: str) -> str:
    """
    Normalize Firestore-stored media URLs into clean /media/{key} paths.
    """
    if not url:
        return None
    if url.startswith("http://") or url.startswith("https://"):
        if "/media/" in url:
            url = url.split("/media/", 1)[1]
    return f"/media/{url}" if not url.startswith("/media/") else url


def resolve_student_university(university: str, student_id: str) -> str:
    """Resolve and verify the Firestore university collection containing `student_id`."""
    if not university:
        raise HTTPException(status_code=400, detail="University is required")
    try:
        candidates = expand_university_aliases([university]) or [university]
        for uni_candidate in candidates:
            user_ref = db.collection("USERS").document(uni_candidate).collection("students").document(student_id)
            if user_ref.get().exists:
                return uni_candidate
    except Exception:
        logger.exception("Firestore error resolving student uni=%s student_id=%s", university, student_id)
        raise HTTPException(status_code=500, detail="Error validating student identity")
    raise HTTPException(status_code=403, detail="Invalid student identity")
def validate_student_identity(university: str, student_id: str, requester_uni: Optional[str] = None, allow_cross_university: bool = False) -> bool:
    """
    Ensure the student exists in USERS/{university}/students/{student_id}.

    Parameters
    - university: the target university to check (e.g., selected from dropdown)
    - student_id: the student's id to validate
    - requester_uni: the authenticated user's university (used when allow_cross_university=True)
    - allow_cross_university: if True, validate the student_id against requester_uni instead of `university`

    Behavior
    - If allow_cross_university is False (default), validate student_id under `university`.
    - If allow_cross_university is True, validate student_id under `requester_uni`. If requester_uni is None, raises 400.
    """
    # Decide which university to validate against
    target_uni = university
    if allow_cross_university:
        if not requester_uni:
            logger.error("allow_cross_university=True but requester_uni is missing")
            raise HTTPException(status_code=400, detail="Requester university required for cross-university validation")
        target_uni = requester_uni

    if not target_uni:
        logger.error("validate_student_identity called with empty university (student_id=%s)", student_id)
        raise HTTPException(status_code=400, detail="University is required")

    logger.debug("Validating student identity student_id=%s against university=%s (allow_cross=%s requester_uni=%s)",
                 student_id, target_uni, allow_cross_university, requester_uni)

    try:
        candidates = expand_university_aliases([target_uni]) or [target_uni]
        for uni_candidate in candidates:
            user_ref = db.collection("USERS").document(uni_candidate).collection("students").document(student_id)
            snap = user_ref.get()
            if snap.exists:
                logger.debug("Student validated: USERS/%s/students/%s exists", uni_candidate, student_id)
                return True
    except Exception:
        logger.exception("Firestore error checking student identity uni=%s student_id=%s", target_uni, student_id)
        raise HTTPException(status_code=500, detail="Error validating student identity")

    logger.debug("Student not found: USERS/%s/students/%s", target_uni, student_id)
    raise HTTPException(status_code=403, detail="Invalid student identity")



# Replace the existing handlers with this code in CUZ/HOME/user_routes.py

# -------------------------
# Default homepage (no scoped behavior)
@router.get("", response_model=dict)
@router.get("/", response_model=dict)
async def get_home(
    university: Optional[str] = None,
    region: Optional[str] = None,
    student_id: str = Query(...),
    scope: Optional[str] = Query(None, description="Use 'scoped' when selecting a university from the dropdown"),
    page: int = Query(1, ge=1),
    limit: int = Query(10, ge=1, le=50),
    filter: str = Query("all"),
    current_user: dict = Depends(get_current_user),
):
    logger.debug(
        "get_home called: university=%s region=%s scope=%s student_id=%s page=%d limit=%d filter=%s",
        university, region, scope, student_id, page, limit, filter
    )
    try:
        # Decide which university will be used for querying
        uni = university or current_user.get("university")
        requester_uni = current_user.get("university") or uni

        # Always validate student identity against the authenticated student's own
        # university so browsing/filtering other campuses never fails 403.
        try:
            logger.debug("Validating student_id=%s against requester_uni=%s (target_uni=%s scope=%s)", student_id, requester_uni, uni, scope)
            validate_student_identity(requester_uni, student_id)
        except HTTPException:
            raise
        except Exception:
            logger.exception("validate_student_identity unexpected error for uni=%s student_id=%s", requester_uni, student_id)
            raise HTTPException(status_code=500, detail="Error validating student identity")

        # Determine universities for broad/global queries and expand Firestore aliases
        if region:
            logger.debug("Region provided: %s", region)
            if region not in REGIONS:
                raise HTTPException(status_code=400, detail="Invalid region")
            universities = REGIONS[region]
        elif university:
            universities = [university]
        else:
            universities = [uni]
        universities = expand_university_aliases(universities)
        logger.debug("Universities to query (with aliases): %s", universities)

        # Run global query safely (array_contains_any) or fallback to scoped HOME
        boardinghouses_docs = []
        if universities:
            if len(universities) > 10:
                raise HTTPException(status_code=400, detail="Too many universities in query; reduce to 10 or fewer")
            try:
                logger.debug("Querying BOARDINGHOUSES with universities=%s", universities)
                boardinghouses_docs = safe_array_contains_any(db.collection("BOARDINGHOUSES"), "universities", universities)
                logger.debug("Global query returned %d docs", len(boardinghouses_docs) if boardinghouses_docs is not None else 0)
            except HTTPException:
                raise
            except Exception:
                logger.exception("Global BOARDINGHOUSES query failed for universities=%s", universities)
                raise HTTPException(status_code=500, detail="Error querying boardinghouses")

        # Fallback: scoped HOME/{alias}/BOARDHOUSE
        if not boardinghouses_docs:
            try:
                for alias in universities or [uni]:
                    logger.debug("Falling back to HOME/%s/BOARDHOUSE (limit=100)", alias)
                    docs = db.collection("HOME").document(alias).collection("BOARDHOUSE").limit(100).get()
                    if not docs:
                        docs = db.collection("HOME").document(alias).collection("boardinghouse").limit(100).get()
                    if docs:
                        boardinghouses_docs = docs
                        break
                logger.debug("Scoped fallback returned %d docs", len(boardinghouses_docs) if boardinghouses_docs is not None else 0)
            except Exception:
                logger.exception("Scoped fallback query failed for HOME/%s/BOARDHOUSE", uni)
                raise HTTPException(status_code=500, detail="Error querying scoped boardinghouses")

        # Normalize and return
        return normalize_and_build_response(boardinghouses_docs, page, limit, filter, university=uni)

    except HTTPException:
        raise
    except Exception:
        logger.exception("Unhandled error in get_home")
        raise HTTPException(status_code=500, detail="Error fetching homepage data")



# -------------------------
# Scoped endpoint (called by dropdown)
@router.get("/scoped", response_model=dict)
async def get_home_scoped(
    university: str = Query(..., description="University selected from dropdown"),
    student_id: str = Query(...),
    page: int = Query(1, ge=1),
    limit: int = Query(10, ge=1, le=50),
    filter: str = Query("all"),
    current_user: dict = Depends(get_current_user),
):
    logger.debug("get_home_scoped called: selected_uni=%s requester_uni=%s student_id=%s page=%d limit=%d filter=%s",
                 university, current_user.get("university"), student_id, page, limit, filter)
    try:
        # Step 1: validate requester against their own university (allow browsing other unis)
        user_uni = current_user.get("university")
        logger.debug("Validating requester student_id=%s against user_uni=%s", student_id, user_uni)
        try:
            validate_student_identity(user_uni, student_id)
        except HTTPException:
            raise
        except Exception:
            logger.exception("validate_student_identity unexpected error for uni=%s student_id=%s", user_uni, student_id)
            raise HTTPException(status_code=500, detail="Error validating student identity")

        # Step 2: ensure selected university exists (HOME doc)
        try:
            uni_ref = db.collection("HOME").document(university)
            exists = uni_ref.get().exists
            logger.debug("HOME/%s exists=%s", university, exists)
            if not exists:
                raise HTTPException(status_code=400, detail="Selected university not available")
        except HTTPException:
            raise
        except Exception:
            logger.exception("Error checking existence of HOME/%s", university)
            raise HTTPException(status_code=500, detail="Error validating selected university")

        # Step 3: check collection casing and presence
        try:
            bh_upper = db.collection("HOME").document(university).collection("BOARDHOUSE").limit(1).get()
            bh_lower = db.collection("HOME").document(university).collection("boardinghouse").limit(1).get()
            has_upper = bool(bh_upper)
            has_lower = bool(bh_lower)
            logger.debug("HOME/%s/BOARDHOUSE exists=%s; HOME/%s/boardinghouse exists=%s", university, has_upper, university, has_lower)
            collection_name = "BOARDHOUSE" if has_upper else ("boardinghouse" if has_lower else "BOARDHOUSE")
        except Exception:
            logger.exception("Error checking BOARDHOUSE collection existence for %s", university)
            raise HTTPException(status_code=500, detail="Error checking scoped collection")

        # Step 4: query the chosen scoped collection
        try:
            logger.debug("Querying HOME/%s/%s for boardinghouses", university, collection_name)
            boardinghouses_docs = db.collection("HOME").document(university).collection(collection_name).get()
            logger.debug("Scoped query returned %d docs", len(boardinghouses_docs) if boardinghouses_docs is not None else 0)
        except Exception:
            logger.exception("Firestore query failed for HOME/%s/%s", university, collection_name)
            raise HTTPException(status_code=500, detail="Error querying boardinghouses")

        # Step 5: normalize and build response
        return normalize_and_build_response(boardinghouses_docs, page, limit, filter, university=university)

    except HTTPException:
        raise
    except Exception:
        logger.exception("Unhandled error in get_home_scoped")
        raise HTTPException(status_code=500, detail="Error fetching scoped homepage data")


# -------------------------

# -------------------------
# Shared helper: safe array_contains_any
def safe_array_contains_any(collection_ref, field, values):
    logger.debug("safe_array_contains_any called with %d values: %s", len(values) if values else 0, values)
    if not values:
        logger.debug("safe_array_contains_any: empty values -> returning []")
        return []
    if len(values) > 10:
        logger.warning("safe_array_contains_any: values length > 10 -> rejecting request")
        raise HTTPException(status_code=400, detail="Too many values for array_contains_any; reduce to 10 or fewer")
    try:
        docs = collection_ref.where(field, "array_contains_any", values).get()
        logger.debug("safe_array_contains_any: returned %d docs", len(docs) if docs is not None else 0)
        return docs or []
    except Exception:
        logger.exception("Firestore array_contains_any failed for field=%s values=%s", field, values)
        raise HTTPException(status_code=500, detail="Error querying boardinghouses")


_ROOM_PRICE_SPECS = (
    ("single", "Single Room", "singleroom", "price_1"),
    ("shared_2", "2 Shared Room", "sharedroom_2", "price_2"),
    ("shared_3", "3 Shared Room", "sharedroom_3", "price_3"),
    ("shared_4", "4 Shared Room", "sharedroom_4", "price_4"),
    ("shared_5", "5 Shared Room", "sharedroom_5", "price_5"),
    ("shared_6", "6 Shared Room", "sharedroom_6", "price_6"),
    ("shared_12", "12 Shared Room", "sharedroom_12", "price_12"),
    ("apartment", "Apartment", "apartment", "price_apartment"),
)

_ROOM_SLUG_TO_SPEC = {
    slug: (label, status_key, price_key)
    for slug, label, status_key, price_key in _ROOM_PRICE_SPECS
}

_FILTER_ALIASES = {
    "": "all",
    "all": "all",
    "new": "new",
    "newest": "new",
    "near": "near_campus",
    "near_campus": "near_campus",
    "single": "single",
    "single_room": "single",
    "single_rooms": "single",
    "singleroom": "single",
    "shared": "shared",
    "shared_rooms": "shared",
    "shared_2": "shared_2",
    "2_shared": "shared_2",
    "two_shared": "shared_2",
    "sharedroom_2": "shared_2",
    "shared_3": "shared_3",
    "3_shared": "shared_3",
    "three_shared": "shared_3",
    "sharedroom_3": "shared_3",
    "shared_4": "shared_4",
    "4_shared": "shared_4",
    "four_shared": "shared_4",
    "sharedroom_4": "shared_4",
    "shared_5": "shared_5",
    "5_shared": "shared_5",
    "sharedroom_5": "shared_5",
    "shared_6": "shared_6",
    "6_shared": "shared_6",
    "sharedroom_6": "shared_6",
    "shared_12": "shared_12",
    "12_shared": "shared_12",
    "sharedroom_12": "shared_12",
    "apartment": "apartment",
    "female": "female",
    "female_only": "female",
    "male": "male",
    "male_only": "male",
    "mixed": "mixed",
    "both": "mixed",
}


def _normalize_filter_key(filter_str: Optional[str]) -> str:
    key = re.sub(r"[\s-]+", "_", str(filter_str or "").strip().lower())
    return _FILTER_ALIASES.get(key, key or "all")


def _is_room_available(status_val) -> bool:
    s = str(status_val or "").strip().lower()
    return "available" in s and "unavailable" not in s


def _parse_numeric_price(val) -> Optional[int]:
    if val is None:
        return None
    match = re.search(r"\d+(?:,\d+)*", str(val))
    if not match:
        return None
    digits = match.group(0).replace(",", "")
    if not digits:
        return None
    num = int(digits)
    return num if num > 0 else None


def _is_room_supported(status_val, price_val) -> bool:
    s = str(status_val or "").strip().lower()
    if s and "not supported" not in s and s not in {"none", "null", "n/a", "false", "0", "-"}:
        return True
    return _parse_numeric_price(price_val) is not None


def _infer_slug_from_label(room_type_val: Optional[str]) -> Optional[str]:
    text = str(room_type_val or "").strip().lower()
    if not text:
        return None
    if "single" in text:
        return "single"
    if "apartment" in text:
        return "apartment"
    for num in ("12", "6", "5", "4", "3", "2"):
        if num in text:
            return f"shared_{num}"
    if "shared" in text:
        return "shared"
    return None


def _extract_room_types(raw: dict) -> tuple[list[str], list[str]]:
    supported: list[str] = []
    available: list[str] = []
    for slug, _, status_key, price_key in _ROOM_PRICE_SPECS:
        status_val = raw.get(status_key)
        price_val = raw.get(price_key)
        if _is_room_supported(status_val, price_val):
            supported.append(slug)
        if _is_room_available(status_val):
            available.append(slug)

    if not supported:
        fallback_slug = _infer_slug_from_label(raw.get("room_type"))
        if fallback_slug:
            supported.append(fallback_slug)
    return supported, available


def _pick_starting_price(
    raw: dict,
    preferred_slug: Optional[str] = None,
    supported_slugs: Optional[list[str]] = None,
) -> Optional[str]:
    if preferred_slug and preferred_slug in _ROOM_SLUG_TO_SPEC:
        _, _, price_key = _ROOM_SLUG_TO_SPEC[preferred_slug]
        num = _parse_numeric_price(raw.get(price_key))
        if num is not None:
            return str(num)
    elif preferred_slug == "shared":
        shared_avail_prices = []
        shared_any_prices = []
        for slug, _, status_key, price_key in _ROOM_PRICE_SPECS:
            if not slug.startswith("shared_"):
                continue
            num = _parse_numeric_price(raw.get(price_key))
            if num is None:
                continue
            shared_any_prices.append(num)
            if _is_room_available(raw.get(status_key)):
                shared_avail_prices.append(num)
        if shared_avail_prices:
            return str(min(shared_avail_prices))
        if shared_any_prices:
            return str(min(shared_any_prices))

    avail_prices = []
    any_prices = []
    for _, _, status_key, price_key in _ROOM_PRICE_SPECS:
        num = _parse_numeric_price(raw.get(price_key))
        if num is None:
            continue
        any_prices.append(num)
        if _is_room_available(raw.get(status_key)):
            avail_prices.append(num)
    if avail_prices:
        return str(min(avail_prices))
    if any_prices:
        return str(min(any_prices))
    direct = _parse_numeric_price(raw.get("price"))
    return str(direct) if direct is not None else None


def _pick_room_summary(
    raw: dict,
    preferred_slug: Optional[str] = None,
    supported_slugs: Optional[list[str]] = None,
) -> Optional[str]:
    supported = supported_slugs or []
    if preferred_slug and preferred_slug in _ROOM_SLUG_TO_SPEC:
        if not supported or preferred_slug in supported:
            return _ROOM_SLUG_TO_SPEC[preferred_slug][0]
    elif preferred_slug == "shared":
        for slug, label, status_key, _ in _ROOM_PRICE_SPECS:
            if slug.startswith("shared_") and _is_room_available(raw.get(status_key)):
                return label
        for slug in supported:
            if slug.startswith("shared_") and slug in _ROOM_SLUG_TO_SPEC:
                return _ROOM_SLUG_TO_SPEC[slug][0]

    for _, label, status_key, _ in _ROOM_PRICE_SPECS:
        if _is_room_available(raw.get(status_key)):
            return label
    for _, label, _, price_key in _ROOM_PRICE_SPECS:
        if _parse_numeric_price(raw.get(price_key)) is not None:
            return label
    for slug in supported:
        if slug in _ROOM_SLUG_TO_SPEC:
            return _ROOM_SLUG_TO_SPEC[slug][0]
    return raw.get("room_type")


def _to_utc_timestamp(val) -> float:
    try:
        dt = val.to_datetime() if hasattr(val, "to_datetime") else val
        if isinstance(dt, datetime):
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            return dt.timestamp()
    except Exception:
        pass
    return 0.0


# -------------------------
# Shared helper: normalize documents and build homepage response
def normalize_and_build_response(
    boardinghouses_docs,
    page: int,
    limit: int,
    filter: str,
    university: Optional[str] = None,
    only_available_rooms: bool = False,
):
    """
    Normalize Firestore docs into the homepage response shape.
    Defensive: skips malformed docs, normalizes created_at, computes cover image, room types, and gender.
    Applies all filters before pagination so matches on later pages are not missed.
    """
    fkey = _normalize_filter_key(filter)
    preferred_slug = (
        fkey
        if (fkey in _ROOM_SLUG_TO_SPEC or fkey == "shared")
        else None
    )

    houses = []
    for doc in boardinghouses_docs or []:
        try:
            raw = doc.to_dict() or {}
        except Exception:
            logger.exception("Failed to parse Firestore doc id=%s", getattr(doc, "id", "<unknown>"))
            continue

        doc_id = getattr(doc, "id", raw.get("id", ""))
        created_at_ts = _to_utc_timestamp(raw.get("created_at"))
        commute_map = raw.get("commute") or commute_for_house(raw)
        picked = pick_campus(commute_map, university) or {}

        supported_rooms, available_rooms = _extract_room_types(raw)
        gender = (
            "mixed" if raw.get("gender_both")
            else "male" if raw.get("gender_male")
            else "female" if raw.get("gender_female")
            else "both"
        )

        safe = {
            "id": str(doc_id),
            "name": raw.get("name") or raw.get("name_boardinghouse") or "Unnamed",
            "cover_image": raw.get("cover_image") or raw.get("image") or None,
            "gallery_images": list(raw.get("gallery_images") or raw.get("images") or []),
            "location": raw.get("location") or "",
            "rating": raw.get("rating") if isinstance(raw.get("rating"), (int, float)) else None,
            "type": raw.get("type") or "boardinghouse",
            "created_at_ts": created_at_ts,
            "gender": gender,
            "teaser_video": raw.get("teaser_video") or raw.get("video") or None,
            "price": _pick_starting_price(raw, preferred_slug=preferred_slug, supported_slugs=supported_rooms),
            "room_type": _pick_room_summary(raw, preferred_slug=preferred_slug, supported_slugs=supported_rooms),
            "room_types": supported_rooms,
            "available_room_types": available_rooms,
            "amenities": list(raw.get("amenities") or []),
            "commute": commute_map,
            "walk_minutes": picked.get("walk_minutes"),
            "distance_m": picked.get("distance_m"),
            "campus": picked.get("campus"),
        }
        houses.append(safe)

    # Apply filter before pagination
    if fkey == "new":
        houses.sort(key=lambda h: h.get("created_at_ts", 0.0), reverse=True)
    elif fkey == "near_campus":
        houses = [
            h for h in houses
            if (h.get("walk_minutes") is not None and h["walk_minutes"] <= 25)
            or (h.get("distance_m") is not None and h["distance_m"] <= 2000)
        ]
        houses.sort(key=lambda h: h.get("walk_minutes") if h.get("walk_minutes") is not None else 9999)
    elif fkey == "female":
        houses = [h for h in houses if h.get("gender") == "female"]
    elif fkey == "male":
        houses = [h for h in houses if h.get("gender") == "male"]
    elif fkey == "mixed":
        houses = [h for h in houses if h.get("gender") in ("mixed", "both")]
    elif fkey == "shared":
        houses = [
            h for h in houses
            if any(
                r.startswith("shared_") or r == "shared"
                for r in (h.get("available_room_types") if only_available_rooms else h.get("room_types")) or []
            )
        ]
    elif fkey in _ROOM_SLUG_TO_SPEC:
        houses = [
            h for h in houses
            if fkey in ((h.get("available_room_types") if only_available_rooms else h.get("room_types")) or [])
        ]

    # Pagination
    total = len(houses)
    start = (page - 1) * limit
    end = min(start + limit, total)
    paginated = houses[start:end]

    homepage_data = []
    for data in paginated:
        images_list = [str(x) for x in (data.get("gallery_images") or []) if x]
        legacy_image = data.get("cover_image") or (images_list[0] if images_list else None)
        cover = str(legacy_image) if legacy_image else "https://via.placeholder.com/400x200"

        try:
            item_kwargs = {
                "id": str(data.get("id", "")),
                "name_boardinghouse": str(data.get("name", "Unnamed")),
                "image": cover,
                "cover_image": str(data.get("cover_image") or cover),
                "gender": data.get("gender") or "both",
                "location": str(data.get("location", "") or ""),
                "rating": (data.get("rating") if isinstance(data.get("rating"), (int, float)) else None),
                "type": str(data.get("type", "boardinghouse")),
                "teaser_video": (str(data.get("teaser_video")) if data.get("teaser_video") else None),
                "price": data.get("price"),
                "room_type": data.get("room_type"),
                "room_types": data.get("room_types") or [],
                "available_room_types": data.get("available_room_types") or [],
                "amenities": data.get("amenities") or [],
                "commute": data.get("commute"),
                "walk_minutes": data.get("walk_minutes"),
                "distance_m": data.get("distance_m"),
                "campus": data.get("campus"),
            }
            homepage_data.append(BoardingHouseHomepage(**item_kwargs).dict())
        except Exception:
            logger.exception("Failed to build BoardingHouseHomepage for doc id=%s", data.get("id"))
            continue

    return {
        "data": homepage_data,
        "total": total,
        "current_page": page,
        "total_pages": (total + limit - 1) // limit if limit else 0,
        "has_more": end < total,
    }





# ---------------------------
# GET /home/boardinghouse/{id} (summary)
# ---------------------------
@router.get("/boardinghouse/{id}", response_model=BoardingHouseSummary)
async def get_boardinghouse_summary(
    id: str,
    university: str,
    student_id: str,
    current_user: dict = Depends(get_current_user),
):
    validate_student_identity(current_user.get("university") or university, student_id)

    # Try global collection first
    ref = db.collection("BOARDINGHOUSES").document(id).get()
    if not ref.exists:
        ref = db.collection("HOME").document(university).collection("BOARDHOUSE").document(id).get()
    if not ref.exists:
        raise HTTPException(status_code=404, detail="Boarding house not found")

    data = ref.to_dict() or {}

    # --- Build normalized structured gallery ---
    gallery_items: list[dict] = []
    raw_gallery = data.get("gallery")

    if isinstance(raw_gallery, list) and raw_gallery:
        for item in raw_gallery:
            if not item:
                continue
            if isinstance(item, dict):
                media_type = str(item.get("type", "")).lower() or None
                url = item.get("url") or item.get("video") or item.get("image") or item.get("src")
                thumbnail = item.get("thumbnail_url") or item.get("thumbnail") or item.get("thumb")
                caption = item.get("caption") or item.get("title")
                if url:
                    if media_type not in ("image", "video"):
                        lower = str(url).lower()
                        media_type = "video" if lower.endswith((".mp4", ".m3u8", ".webm")) or "video" in lower else "image"
                    gallery_items.append({
                        "type": media_type,
                        "url": normalize_media_url(url),
                        "thumbnail_url": thumbnail,   # ✅ preserve full thumbnail URL
                        "caption": str(caption) if caption else None,
                    })
            else:
                url = str(item)
                lower = url.lower()
                media_type = "video" if lower.endswith((".mp4", ".m3u8", ".webm")) or "video" in lower else "image"
                gallery_items.append({
                    "type": media_type,
                    "url": normalize_media_url(url),
                    "thumbnail_url": None,
                    "caption": None
                })

    if not gallery_items:
        images = data.get("images") or []
        if isinstance(images, list):
            for img in images:
                if img:
                    gallery_items.append({"type": "image", "url": normalize_media_url(img), "thumbnail_url": None, "caption": None})
        videos = data.get("videos") or []
        if isinstance(videos, list):
            for v in videos:
                if v:
                    gallery_items.append({"type": "video", "url": normalize_media_url(v), "thumbnail_url": None, "caption": None})

    cover_image = normalize_media_url(
        data.get("cover_image")
        or data.get("coverImage")
        or data.get("image")
        or (gallery_items[0]["url"] if gallery_items else None)
    )

    commute_map = data.get("commute") or commute_for_house(data)
    picked = pick_campus(commute_map, university) or {}

    payload = {
        "id": id,
        "name": data.get("name", "Unnamed"),
        # legacy room fields (normalized)
        "image_12": normalize_media_url(data.get("image_12")),
        "price_12": data.get("price_12"),
        "sharedroom_12": data.get("sharedroom_12"),
        "image_6": normalize_media_url(data.get("image_6")),
        "price_6": data.get("price_6"),
        "sharedroom_6": data.get("sharedroom_6"),
        "image_5": normalize_media_url(data.get("image_5")),
        "price_5": data.get("price_5"),
        "sharedroom_5": data.get("sharedroom_5"),
        "image_4": normalize_media_url(data.get("image_4")),
        "price_4": data.get("price_4"),
        "sharedroom_4": data.get("sharedroom_4"),
        "image_3": normalize_media_url(data.get("image_3")),
        "price_3": data.get("price_3"),
        "sharedroom_3": data.get("sharedroom_3"),
        "image_2": normalize_media_url(data.get("image_2")),
        "price_2": data.get("price_2"),
        "sharedroom_2": data.get("sharedroom_2"),
        "image_1": normalize_media_url(data.get("image_1")),
        "price_1": data.get("price_1"),
        "singleroom": data.get("singleroom"),
        "image_apartment": normalize_media_url(data.get("image_apartment")),
        "price_apartment": data.get("price_apartment"),
        "apartment": data.get("apartment"),

        # new structured fields
        "cover_image": cover_image,
        "gallery": gallery_items,

        # other fields
        "voice_notes": data.get("voice_notes", []) or [],
        "space_description": data.get("space_description") or data.get("spaceDescription") or "",
        "conditions": data.get("conditions"),
        "amenities": data.get("amenities", []) or [],
        "location": data.get("location", "") or "",
        "GPS_coordinates": data.get("GPS_coordinates"),
        "yango_coordinates": data.get("yango_coordinates"),
        "phone_number": None,  # Never expose landlord phone in detail payload; gated via /landlord-phone
        "commute": commute_map,
        "walk_minutes": picked.get("walk_minutes"),
        "distance_m": picked.get("distance_m"),
        "campus": picked.get("campus"),
    }

    # ✅ Debug print before returning
    logger.info("BoardingHouseSummary payload for id=%s: %s", id, payload)

    try:
        return BoardingHouseSummary(**payload)
    except Exception as e:
        logger.exception("BoardingHouseSummary validation failed for id=%s", id)
        raise HTTPException(status_code=500, detail=f"Boarding house payload validation error: {str(e)}")



def _format_cooldown_duration(seconds: int) -> str:
    mins = max(1, math.ceil(max(0, int(seconds or 0)) / 60))
    hours, rem_mins = divmod(mins, 60)
    if hours > 0 and rem_mins > 0:
        return f"{hours}h {rem_mins}m"
    if hours > 0:
        return f"{hours}h"
    return f"{rem_mins}m"


class AvailabilityReportPayload(BaseModel):
    university: str
    student_id: str
    status: str
    note: Optional[str] = None


# ---------------------------
# GET /home/boardinghouse/{id}/landlord-phone
#-------------------------------------------------------------------------------------------------
@router.get("/boardinghouse/{id}/landlord-phone", response_model=dict)
async def get_landlord_phone(
    id: str,
    university: str,
    student_id: str,
    request: Request,
    current_user: dict = Depends(get_current_user),
):
    role = current_user.get("role")
    if role == "student" and current_user.get("user_id") != student_id:
        raise HTTPException(status_code=403, detail="Invalid student identity")

    requester_uni = current_user.get("university") or university
    resolved_uni = requester_uni if role == "admin" else resolve_student_university(requester_uni, student_id)

    # Fetch boarding house document
    ref = db.collection("BOARDINGHOUSES").document(id).get()
    if not ref.exists:
        ref = db.collection("HOME").document(university).collection("BOARDHOUSE").document(id).get()
    if not ref.exists:
        ref = db.collection("HOME").document(university).collection("boardinghouse").document(id).get()
    if not ref.exists:
        raise HTTPException(status_code=404, detail="Boarding house not found")

    data = ref.to_dict() or {}

    room_statuses = [
        data.get("sharedroom_12"),
        data.get("sharedroom_6"),
        data.get("sharedroom_5"),
        data.get("sharedroom_4"),
        data.get("sharedroom_3"),
        data.get("sharedroom_2"),
        data.get("singleroom"),
        data.get("apartment"),
    ]

    # Normalize: strip spaces, lowercase, exact tokens
    normalized = []
    for s in room_statuses:
        if s:
            val = str(s).strip().lower()
            if val:
                normalized.append(val)

    logger.debug("Normalized room statuses: %s", normalized)

    # Check room availability BEFORE deducting any contact unlock credit
    if any(s == "available" for s in normalized):
        raw_phone = str(data.get("phone_number") or data.get("phoneNumber") or "").strip()
        if not raw_phone:
            return {"message": "Landlord phone number is not available yet."}

        if role == "admin":
            return {
                "phone_number": raw_phone,
                "already_unlocked": True,
                "is_premium": True,
                "free_contacts_used": 0,
                "free_contacts_limit": FREE_CONTACT_UNLOCK_LIMIT,
                "free_contacts_remaining": FREE_CONTACT_UNLOCK_LIMIT,
                "free_cooldown_active": False,
                "retry_after_seconds": 0,
                "next_free_unlock_at": None,
                "premium_contacts_used": 0,
                "premium_contacts_limit": PREMIUM_MONTHLY_CONTACT_LIMIT,
            }

        is_premium = bool(current_user.get("premium", False))
        device_token = request.headers.get("x-device-token")
        quota = reveal_landlord_contact_atomic(
            student_id=student_id,
            university=resolved_uni,
            house_id=id,
            is_premium=is_premium,
            free_limit=FREE_CONTACT_UNLOCK_LIMIT,
            cooldown_hours=FREE_CONTACT_COOLDOWN_HOURS,
            premium_monthly_limit=PREMIUM_MONTHLY_CONTACT_LIMIT,
            device_token=device_token,
        )

        if not quota["allowed"]:
            if quota["reason"] == "premium_limit_reached":
                msg = (
                    f"Monthly landlord contact limit reached ({quota['premium_contacts_limit']}/{quota['premium_contacts_limit']}). "
                    "Please contact support if you need more houses unlocked."
                )
                return JSONResponse(
                    status_code=429,
                    content={
                        "detail": msg,
                        "message": msg,
                        "upgrade_required": False,
                        "reason": quota["reason"],
                        "free_contacts_used": quota["free_contacts_used"],
                        "free_contacts_limit": quota["free_contacts_limit"],
                        "free_contacts_remaining": quota["free_contacts_remaining"],
                        "free_cooldown_active": False,
                        "retry_after_seconds": 0,
                        "next_free_unlock_at": None,
                        "premium_contacts_used": quota["premium_contacts_used"],
                        "premium_contacts_limit": quota["premium_contacts_limit"],
                    },
                )

            if quota["reason"] in ("daily_cooldown", "device_daily_cooldown"):
                wait_str = _format_cooldown_duration(quota.get("retry_after_seconds", 0))
                if quota["reason"] == "device_daily_cooldown":
                    msg = (
                        f"A free landlord call was already used on this device in the last 24 hours. "
                        f"Next free call unlocks in {wait_str} — or upgrade to KLENO Premium (ZMW 15 first month) to call more landlords now."
                    )
                else:
                    msg = (
                        f"You used today's free landlord call ({quota['free_contacts_used']}/{quota['free_contacts_limit']} lifetime used). "
                        f"Next free call unlocks in {wait_str} — or upgrade to KLENO Premium (ZMW 15 first month) to unlock right now."
                    )
                return JSONResponse(
                    status_code=403,
                    content={
                        "detail": msg,
                        "message": msg,
                        "upgrade_required": True,
                        "reason": quota["reason"],
                        "free_contacts_used": quota["free_contacts_used"],
                        "free_contacts_limit": quota["free_contacts_limit"],
                        "free_contacts_remaining": quota["free_contacts_remaining"],
                        "free_cooldown_active": True,
                        "retry_after_seconds": quota.get("retry_after_seconds", 0),
                        "next_free_unlock_at": quota.get("next_free_unlock_at"),
                        "premium_contacts_used": quota["premium_contacts_used"],
                        "premium_contacts_limit": quota["premium_contacts_limit"],
                    },
                )

            if quota["reason"] == "device_free_limit_reached":
                msg = (
                    f"All {quota['free_contacts_limit']} free landlord trial calls on this device have been used. "
                    "Upgrade to KLENO Premium (ZMW 15 first month) to unlock more landlords, Google Maps & Yango."
                )
            else:
                msg = (
                    f"Free contact limit reached ({quota['free_contacts_used']}/{quota['free_contacts_limit']} used). "
                    "Upgrade to KLENO Premium (ZMW 15 first month) to unlock more landlords, Google Maps & Yango."
                )
            return JSONResponse(
                status_code=403,
                content={
                    "detail": msg,
                    "message": msg,
                    "upgrade_required": True,
                    "reason": quota["reason"],
                    "free_contacts_used": quota["free_contacts_used"],
                    "free_contacts_limit": quota["free_contacts_limit"],
                    "free_contacts_remaining": 0,
                    "free_cooldown_active": False,
                    "retry_after_seconds": 0,
                    "next_free_unlock_at": None,
                    "premium_contacts_used": quota["premium_contacts_used"],
                    "premium_contacts_limit": quota["premium_contacts_limit"],
                },
            )

        logger.info(
            "Landlord-phone unlocked: student=%s house=%s reason=%s premium=%s",
            student_id, id, quota["reason"], is_premium,
        )
        return {
            "phone_number": raw_phone,
            "already_unlocked": quota["already_unlocked"],
            "is_premium": quota["is_premium"],
            "free_contacts_used": quota["free_contacts_used"],
            "free_contacts_limit": quota["free_contacts_limit"],
            "free_contacts_remaining": quota["free_contacts_remaining"],
            "free_cooldown_active": quota.get("free_cooldown_active", False),
            "retry_after_seconds": quota.get("retry_after_seconds", 0),
            "next_free_unlock_at": quota.get("next_free_unlock_at"),
            "premium_contacts_used": quota["premium_contacts_used"],
            "premium_contacts_limit": quota["premium_contacts_limit"],
        }
    elif normalized and all(s == "unavailable" for s in normalized):
        logger.info("Landlord-phone logic: all 'unavailable' → returning 'full'")
        return {"message": "This boarding house is currently full."}
    elif normalized and all(s == "not supported" for s in normalized):
        logger.info("Landlord-phone logic: all 'not supported' → returning 'under processing'")
        return {"message": "This boarding house is currently under processing on the shared room types."}
    elif normalized and all(s in ("unavailable", "not supported") for s in normalized):
        logger.info("Landlord-phone logic: mixed 'unavailable' + 'not supported' → returning 'full and will reopen'")
        return {"message": "This boarding house is currently full and will be available when reopened."}
    else:
        logger.info("Landlord-phone logic: no availability information found")
        return {"message": "No availability information found."}


@router.post("/boardinghouse/{id}/availability-report", response_model=dict)
async def submit_availability_report(
    id: str,
    payload: AvailabilityReportPayload = Body(...),
    current_user: dict = Depends(get_current_user),
):
    """
    Live Availability Scout endpoint: allows a student who unlocked this boarding house's
    landlord contact to report whether the landlord had space ('available', 'full', 'no_answer').
    Reports go to Admin review — they never auto-hide a listing without Admin confirmation.
    """
    role = current_user.get("role")
    if role == "student" and current_user.get("user_id") != payload.student_id:
        raise HTTPException(status_code=403, detail="Invalid student identity")

    clean_status = str(payload.status or "").strip().lower()
    if clean_status not in {"full", "available", "no_answer"}:
        raise HTTPException(status_code=400, detail="Status must be 'full', 'available', or 'no_answer'")

    requester_uni = current_user.get("university") or payload.university
    resolved_uni = requester_uni if role == "admin" else resolve_student_university(requester_uni, payload.student_id)

    ref = db.collection("BOARDINGHOUSES").document(id).get()
    if not ref.exists:
        ref = db.collection("HOME").document(payload.university).collection("BOARDHOUSE").document(id).get()
    if not ref.exists:
        ref = db.collection("HOME").document(payload.university).collection("boardinghouse").document(id).get()
    if not ref.exists:
        raise HTTPException(status_code=404, detail="Boarding house not found")

    house_data = ref.to_dict() or {}

    if role == "student":
        student_data = get_student_record(payload.student_id, resolved_uni) or {}
        unlocked_ids = set(
            _normalize_id_list(student_data.get("free_contact_houses"))
            + _normalize_id_list(student_data.get("premium_contact_houses"))
        )
        if id not in unlocked_ids:
            raise HTTPException(
                status_code=403,
                detail="Unlock and call this landlord first before reporting availability.",
            )

    saved = save_availability_report(
        house_id=id,
        house_data=house_data,
        student_id=payload.student_id,
        student_university=resolved_uni,
        status=clean_status,
        note=payload.note,
    )

    msg = (
        "Reported as full. KLENO admin will verify with the landlord."
        if clean_status == "full"
        else "Thanks for updating KLENO with live availability!"
    )
    return {
        "ok": True,
        "house_id": id,
        "status": clean_status,
        "report_id": saved.get("id"),
        "message": msg,
    }





# (Other endpoints such as directions, landlord previews, redirects remain unchanged.
#  Add them below ensuring all referenced helpers and imports exist.)


# --------------------------------------------------
# 🚕 Yango Directions Endpoint (Android-safe)
# --------------------------------------------------
@router.get("/yango/{id}")
async def get_yango_links(
    id: str,
    university: str,
    student_id: str,
    current_lat: float = Query(...),
    current_lon: float = Query(...),
    tariff: str = Query("econom"),
    lang: str = Query("en"),
    secure: bool = Query(False),
    region: Optional[str] = Query(None),
    current_user: dict = Depends(get_premium_student),
):
    validate_student_identity(current_user.get("university") or university, student_id)

    # 🔹 Resolve coordinates from Firestore (with legacy fallback)
    try:
        dest_lat, dest_lon = get_boardinghouse_coords(region, id, university=university)
    except Exception:
        doc = db.collection("BOARDINGHOUSES").document(id).get()
        if not doc.exists:
            doc = db.collection("HOME").document(university).collection("BOARDHOUSE").document(id).get()
        if not doc.exists:
            doc = db.collection("HOME").document(university).collection("boardinghouse").document(id).get()
        if not doc.exists:
            raise HTTPException(status_code=404, detail="Boarding house not found")

        data = doc.to_dict() or {}
        coords = data.get("yango_coordinates") or data.get("GPS_coordinates")
        if not coords or len(coords) != 2:
            raise HTTPException(status_code=400, detail="Yango coordinates missing")
        dest_lat, dest_lon = coords

    # ✅ Apply drift correction via Firestore-backed region_router
    dest_lat, dest_lon = resolve_region_offset(region, dest_lat, dest_lon)

    # Build links (both main Yango app + Yango Lite fallback)
    links = build_yango_link_bundle(
        end_lat=dest_lat,
        end_lon=dest_lon,
        start_lat=current_lat,
        start_lon=current_lon,
        tariff=tariff,
        lang=lang,
    )

    if secure:
        return build_opaque_yango_response(links)

    return {
        **links,
        "pickup": [current_lat, current_lon],
        "dropoff": [dest_lat, dest_lon],
        "region": region or "direct",
        "service": "yango",
    }





# --------------------------------------------------
# 🗺️ Google Maps Directions Endpoint
@router.get("/google/{id}")
async def get_google_directions(
    id: str,
    university: str,
    student_id: str,
    current_lat: Optional[float] = Query(None),
    current_lon: Optional[float] = Query(None),
    secure: bool = Query(False),
    region: Optional[str] = Query(None),
    current_user: dict = Depends(get_premium_student),
):
    validate_student_identity(current_user.get("university") or university, student_id)

    # 🔹 Resolve coordinates from Firestore (with legacy fallback)
    try:
        dest_lat, dest_lon = get_boardinghouse_coords(region, id, university=university)
    except Exception:
        ref = db.collection("BOARDINGHOUSES").document(id).get()
        if not ref.exists:
            ref = db.collection("HOME").document(university).collection("BOARDHOUSE").document(id).get()
        if not ref.exists:
            ref = db.collection("HOME").document(university).collection("boardinghouse").document(id).get()
        if not ref.exists:
            raise HTTPException(status_code=404, detail="Boarding house not found")

        data = ref.to_dict() or {}
        coords = data.get("GPS_coordinates")
        if not coords or len(coords) != 2:
            raise HTTPException(status_code=400, detail="Google coordinates not available")
        dest_lat, dest_lon = coords

    # ✅ Apply regional drift correction
    dest_lat, dest_lon = resolve_region_offset(region, dest_lat, dest_lon)

    # Build link
    if current_lat is not None and current_lon is not None:
        link = f"https://www.google.com/maps/dir/?api=1&origin={current_lat},{current_lon}&destination={dest_lat},{dest_lon}"
    else:
        link = f"https://www.google.com/maps/dir/?api=1&destination={dest_lat},{dest_lon}"

    return {
        "link": link,
        "region": region or "direct",
        "service": "google",
    }
# --------------------------------------------------


# 🔐 Redirect Endpoints (Unchanged)
@router.get("/yango/redirect/{token}")
async def redirect_to_yango(token: str):
    data = decode_location_token(token)
    if not data:
        raise HTTPException(status_code=401, detail="Invalid or expired token")

    yango_url = build_yango_link(
        end_lat=data["end_lat"],
        end_lon=data["end_lon"],
        start_lat=data.get("start_lat"),
        start_lon=data.get("start_lon"),
    )
    return RedirectResponse(url=yango_url)


@router.get("/google/redirect/{token}")
async def redirect_to_google(token: str):
    data = decode_location_token(token)
    if not data:
        raise HTTPException(status_code=401, detail="Invalid or expired token")

    if data["start_lat"] and data["start_lon"]:
        link = (
            f"https://www.google.com/maps/dir/?api=1"
            f"&origin={data['start_lat']},{data['start_lon']}"
            f"&destination={data['end_lat']},{data['end_lon']}"
        )
    else:
        link = f"https://www.google.com/maps/dir/?api=1&destination={data['end_lat']},{data['end_lon']}"
    return RedirectResponse(url=link)
  
#---------------------------
# GET /home/directions/busstop/{id}
# ---------------------------
@router.get("/directions/busstop/{id}")
async def get_busstop_directions(
    id: str,
    university: str,
    student_id: str,
    current_lat: float = Query(...),
    current_lon: float = Query(...),
    current_user: dict = Depends(get_premium_student),
):
    """
    Returns Google Maps directions from student's current location to the bus stop
    defined in public_T, along with human-readable bus instructions.
    """
    # Validate student identity
    user_ref = db.collection("USERS").document(university).collection("students").document(student_id)
    if not user_ref.get().exists:
        raise HTTPException(status_code=403, detail="Invalid student identity")

    # Fetch boarding house
    ref = db.collection("BOARDINGHOUSES").document(id).get()
    if not ref.exists:
        ref = db.collection("HOME").document(university).collection("boardinghouse").document(id).get()
    if not ref.exists:
        raise HTTPException(status_code=404, detail="Boarding house not found")

    data = ref.to_dict()
    public_T = data.get("public_T")

    if not public_T:
        return {
            "message": "This boarding house is close to the university. No bus stop directions required."
        }

    coords = public_T.get("coordinates")
    instructions = public_T.get("instructions", "")

    if not coords or len(coords) != 2:
        raise HTTPException(status_code=400, detail="Bus stop coordinates missing")

    dest_lat, dest_lon = coords

    # Build Google Maps link
    link = (
        f"https://www.google.com/maps/dir/?api=1"
        f"&origin={current_lat},{current_lon}"
        f"&destination={dest_lat},{dest_lon}"
    )

    return {
        "bus_stop_link": link,
        "bus_stop_coordinates": coords,
        "instructions": instructions,
        "service": "google"
    }


# ---------------------------
# Landlord: Google preview for a boarding house
# ---------------------------
@router.get("/landlord/{house_id}/google", response_model=dict)
async def landlord_google_preview(
    house_id: str,
    university: str,
    region: Optional[str] = Query(None),
    current_user: dict = Depends(get_admin_or_landlord),
):
    """
    Landlord/admin preview of Google Maps directions for their boarding house.
    Returns a destination-only deep link, with optional regional offset applied.
    """
    if current_user.get("role") not in ["landlord", "admin"]:
        raise HTTPException(status_code=403, detail="Unauthorized")

    # Try global collection first, then scoped
    ref = db.collection("BOARDINGHOUSES").document(house_id).get()
    if not ref.exists:
        ref = db.collection("HOME").document(university).collection("boardinghouse").document(house_id).get()
    if not ref.exists:
        raise HTTPException(status_code=404, detail="Boarding house not found")

    data = ref.to_dict()
    coords = data.get("GPS_coordinates")
    if not coords or len(coords) != 2:
        raise HTTPException(status_code=400, detail="Google coordinates not available")

    dest_lat, dest_lon = coords
    # Optional subtle drift correction if your helper is present in this file
    try:
        dest_lat, dest_lon = resolve_region_offset(region, dest_lat, dest_lon)
    except Exception:
        pass

    link = f"https://www.google.com/maps/dir/?api=1&destination={dest_lat},{dest_lon}"

    return {
        "link": link,
        "service": "google",
        "boardinghouse_id": house_id,
        "region": region or "direct",
    }


# ---------------------------
# Landlord: Yango preview for a boarding house
# ---------------------------
@router.get("/landlord/{house_id}/yango", response_model=dict)
async def landlord_yango_preview(
    house_id: str,
    university: str,
    region: Optional[str] = Query(None),
    tariff: str = Query("econom"),
    lang: str = Query("en"),
    current_user: dict = Depends(get_admin_or_landlord),
):
    """
    Landlord/admin preview of Yango directions for their boarding house.
    Returns both browser and deep links, with optional regional offset applied.
    """
    if current_user.get("role") not in ["landlord", "admin"]:
        raise HTTPException(status_code=403, detail="Unauthorized")

    # Try global collection first, then scoped
    ref = db.collection("BOARDINGHOUSES").document(house_id).get()
    if not ref.exists:
        ref = db.collection("HOME").document(university).collection("boardinghouse").document(house_id).get()
    if not ref.exists:
        raise HTTPException(status_code=404, detail="Boarding house not found")

    data = ref.to_dict()
    coords = data.get("yango_coordinates") or data.get("GPS_coordinates")
    if not coords or len(coords) != 2:
        raise HTTPException(status_code=400, detail="Yango coordinates not available")

    dest_lat, dest_lon = coords
    # Optional subtle drift correction if your helper is present in this file
    try:
        dest_lat, dest_lon = resolve_region_offset(region, dest_lat, dest_lon)
    except Exception:
        pass

    links = build_yango_link_bundle(
        end_lat=dest_lat,
        end_lon=dest_lon,
        tariff=tariff,
        lang=lang,
    )

    return {
        **links,
        "service": "yango",
        "boardinghouse_id": house_id,
        "region": region or "direct",
        "tariff": tariff,
        "lang": lang,
    }
