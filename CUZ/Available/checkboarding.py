# CUZ/available/check_boarding.py
from typing import Optional, List
from datetime import datetime

from fastapi import APIRouter, Depends, HTTPException, Query

from CUZ.USERS.firebase import db
from CUZ.HOME.user_routes import normalize_and_build_response, _is_room_available
from CUZ.core.security import get_current_user
from CUZ.core.config import CLUSTERS, expand_university_aliases

router = APIRouter(prefix="/available", tags=["available"])

_AVAILABILITY_FIELDS = (
    "sharedroom_12", "sharedroom_6", "sharedroom_5",
    "sharedroom_4", "sharedroom_3", "sharedroom_2",
    "singleroom", "apartment",
)


@router.get("", response_model=dict)
@router.get("/", response_model=dict)
async def get_available(
    university: Optional[str] = None,
    region: Optional[str] = None,
    student_id: str = Query(...),
    page: int = Query(1, ge=1),
    limit: int = Query(10, ge=1, le=50),
    filter: str = Query("all"),
    current_user: dict = Depends(get_current_user),
):
    """
    Paginated "available" listing that mirrors the homepage summary behavior.
    - Accepts university or region (region maps to CLUSTERS).
    - Expands university aliases (e.g. CUZ -> CUZM/CUZMED) and matches trimmed, case-insensitive availability.
    - Only returns boarding houses that have at least one available room/apartment.
    """
    try:
        uni = university or current_user.get("university")

        # Determine universities to query
        if region:
            if region not in CLUSTERS:
                raise HTTPException(status_code=400, detail="Invalid region")
            universities = CLUSTERS[region]
        elif university:
            universities = [university]
        else:
            universities = [uni]

        universities = expand_university_aliases(universities)

        # Primary query: global BOARDINGHOUSES
        boardinghouses_docs = (
            db.collection("BOARDINGHOUSES")
            .where("universities", "array_contains_any", universities)
            .get()
        )

        # Fallback: scoped HOME/{alias}/BOARDHOUSE or boardinghouse
        if not boardinghouses_docs:
            for alias in universities:
                docs = db.collection("HOME").document(alias).collection("BOARDHOUSE").get()
                if not docs:
                    docs = db.collection("HOME").document(alias).collection("boardinghouse").get()
                if docs:
                    boardinghouses_docs = docs
                    break

        available_docs = []
        for doc in boardinghouses_docs or []:
            data = doc.to_dict() or {}
            if any(_is_room_available(data.get(field)) for field in _AVAILABILITY_FIELDS):
                available_docs.append(doc)

        return normalize_and_build_response(
            available_docs, page, limit, filter, university=uni, only_available_rooms=True
        )

    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Error fetching available: {str(e)}")
