# file: CUZ/HOME/add_boardinghouse.py
import logging
from fastapi import APIRouter, Depends, HTTPException, Body, Form, File, UploadFile, Path, Query
from CUZ.HOME.models import BoardingHouse              # ✅ models inside CUZ/HOME
from CUZ.core.firebase import db                       # ✅ firebase inside CUZ/core
from CUZ.core.config import CLUSTERS, canonical_university  # ✅ config inside CUZ/core
from CUZ.Notification.notification import broadcast_boardinghouse_notification
from CUZ.utils.commute import commute_for_house, detect_nearby_campuses, load_campuses, recompute_all
from CUZ.USERS.firebase import link_boardinghouses_by_phone
from datetime import datetime, timezone
from firebase_admin import messaging
from CUZ.USERS.security import get_current_admin, get_admin_or_landlord  # ✅ security inside CUZ/USERS
from CUZ.payment.firestore_adapter import (
    list_availability_reports_grouped,
    resolve_house_availability_reports,
)
import random
import string
from CUZ.yearbook.profile.compress import compress_to_720
from CUZ.yearbook.profile.storage import s3_client, RAILWAY_BUCKET, BASE_URL
import asyncio
import aiohttp
import tempfile
import subprocess
import os
from pathlib import Path as FilePath
from typing import List, Dict, Optional

from google.cloud import firestore  # if you use Firestore (you already do)
import uuid
from google.cloud.firestore_v1 import SERVER_TIMESTAMP

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/boardinghouse", tags=["boardinghouse"])

_AVAILABILITY_ALLOWED_FIELDS = {
    "singleroom", "price_1",
    "sharedroom_2", "price_2",
    "sharedroom_3", "price_3",
    "sharedroom_4", "price_4",
    "sharedroom_5", "price_5",
    "sharedroom_6", "price_6",
    "sharedroom_12", "price_12",
    "apartment", "price_apartment",
}

_FULL_EDIT_ALLOWED_FIELDS = {
    "name",
    "location",
    "region",
    "universities",
    "landlord_id",
    "phone_number",
    "description",
    "space_description",
    "conditions",
    "amenities",
    "cover_image",
    "gallery",
    "images",
    "videos",
    "voice_notes",
    "GPS_coordinates",
    "yango_coordinates",
    "public_T",
    "rating",
    "gender_male",
    "gender_female",
    "gender_both",
    "image_1",
    "image_2",
    "image_3",
    "image_4",
    "image_5",
    "image_6",
    "image_12",
    "image_apartment",
    *_AVAILABILITY_ALLOWED_FIELDS,
}


def _to_json_value(val):
    if hasattr(val, "to_datetime"):
        return val.to_datetime().isoformat()
    if isinstance(val, datetime):
        return val.isoformat()
    if isinstance(val, dict):
        return {k: _to_json_value(v) for k, v in val.items()}
    if isinstance(val, list):
        return [_to_json_value(v) for v in val]
    return val


def _created_ts(raw: dict) -> float:
    val = raw.get("created_at")
    try:
        dt = val.to_datetime() if hasattr(val, "to_datetime") else val
        if isinstance(dt, datetime):
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            return dt.timestamp()
    except Exception:
        pass
    return 0.0


def _serialize_doc(doc) -> dict:
    raw = doc.to_dict() or {}
    out = _to_json_value(raw)
    out["id"] = str(doc.id or raw.get("id") or "")
    return out


def _normalize_universities(raw_unis, fallback_uni: Optional[str] = None) -> List[str]:
    cleaned = []
    for u in raw_unis or []:
        code = canonical_university(u) if u else ""
        if code and code != "ALL" and code not in cleaned:
            cleaned.append(code)
    if not cleaned and fallback_uni and str(fallback_uni).upper() != "ALL":
        cleaned.append(canonical_university(fallback_uni))
    return cleaned or ["UNZAM"]


def _build_gallery_and_cover(boardinghouse: BoardingHouse) -> tuple[List[Dict], Optional[str]]:
    gallery: List[Dict] = []
    if boardinghouse.gallery:
        gallery = [item.dict() for item in boardinghouse.gallery]
    else:
        for img in (boardinghouse.images or []):
            gallery.append({"type": "image", "url": img, "thumbnail_url": None})
        for v in (boardinghouse.videos or []):
            gallery.append({"type": "video", "url": v, "thumbnail_url": None})
    cover = boardinghouse.cover_image
    if not cover:
        first_img = next((g.get("url") for g in gallery if g.get("type") == "image" and g.get("url")), None)
        cover = first_img or (boardinghouse.images[0] if boardinghouse.images else None)
    return gallery, cover


def _sync_home_collections(
    bh_id: str,
    merged_doc: dict,
    old_universities: List[str],
    new_universities: List[str],
):
    from CUZ.routers.campuses_router import ensure_campus_registered

    for univ in new_universities:
        try:
            ensure_campus_registered(univ)
        except Exception as exc:
            logger.warning("Auto-register campus %s failed (falling back to HOME write): %s", univ, exc)
            univ_ref = db.collection("HOME").document(univ)
            if not univ_ref.get().exists:
                univ_ref.set({
                    "created_at": SERVER_TIMESTAMP,
                    "status": "active",
                    "description": f"Auto-created HOME/{univ}",
                })
        db.collection("HOME").document(univ).collection("BOARDHOUSE").document(bh_id).set(merged_doc, merge=True)

    removed = set(old_universities) - set(new_universities)
    for univ in removed:
        scoped_ref = db.collection("HOME").document(univ).collection("BOARDHOUSE").document(bh_id)
        if scoped_ref.get().exists:
            scoped_ref.delete()


# ---------------------------
# Helper: Generate boarding house ID
# ---------------------------
def generate_boardinghouse_id(landlord_name: str) -> str:
    """
    Generate a boarding house ID like ShJohn123456789
    """
    try:
        parts = landlord_name.strip().split()
        if len(parts) >= 2:
            first_letter = parts[0][0].upper()
            second_letter = parts[1][0].upper()
        else:
            first_letter = parts[0][0].upper()
            second_letter = random.choice(string.ascii_uppercase)
        random_digits = ''.join(random.choices(string.digits, k=9))
        return f"{first_letter}{second_letter}{random_digits}"
    except Exception:
        return ''.join(random.choices(string.ascii_uppercase + string.digits, k=10))


# ---------------------------
# ADMIN: Assign boarding house
# ---------------------------



# import boto3  # if you use S3
# from google.cloud import storage  # if you use GCS

# existing imports and router setup assumed
# db = firestore.Client()  # your existing Firestore client

async def _download_to_tempfile(url: str, timeout: int = 30) -> Optional[str]:
    """Download a remote file to a temporary file and return the local path, or None on failure."""
    try:
        async with aiohttp.ClientSession() as session:
            async with session.get(url, timeout=timeout) as resp:
                if resp.status != 200:
                    return None
                suffix = FilePath(url).suffix or ".bin"
                with tempfile.NamedTemporaryFile(delete=False, suffix=suffix) as tmp:
                    content = await resp.read()
                    tmp.write(content)
                    return tmp.name
    except Exception as e:
        # log if you have a logger
        print(f"_download_to_tempfile error for {url}: {e}")
        return None

def _generate_thumbnail_ffmpeg(video_path: str, out_path: str, time_sec: int = 2, width: int = 640) -> bool:
    """
    Use ffmpeg to generate a single-frame JPEG thumbnail.
    Returns True on success, False on failure.
    """
    try:
        cmd = [
            "ffmpeg",
            "-y",
            "-ss", str(time_sec),
            "-i", video_path,
            "-vframes", "1",
            "-vf", f"scale={width}:-1",
            "-q:v", "3",
            out_path,
        ]
        # run synchronously; ffmpeg must be installed on the server
        subprocess.run(cmd, check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        return os.path.exists(out_path)
    except Exception as e:
        print(f"_generate_thumbnail_ffmpeg error for {video_path}: {e}")
        return False

async def _generate_and_upload_thumbnail(video_url: str, dest_key_prefix: str = "thumbnails/") -> Optional[str]:
    """
    Download video_url, generate thumbnail, upload it, and return the public thumbnail URL.
    Returns None on failure.
    """
    local_video = None
    local_thumb = None
    try:
        local_video = await _download_to_tempfile(video_url)
        if not local_video:
            print(f"Failed to download video: {video_url}")
            return None

        # create temp file for thumbnail
        with tempfile.NamedTemporaryFile(delete=False, suffix=".jpg") as tmp_thumb:
            local_thumb = tmp_thumb.name

        ok = _generate_thumbnail_ffmpeg(local_video, local_thumb, time_sec=2, width=640)
        if not ok:
            print(f"ffmpeg failed to create thumbnail for {video_url}")
            return None

        # Build destination path/key for storage (customize naming as needed)
        filename = FilePath(video_url).stem
        dest_key = f"{dest_key_prefix}{filename}_thumb.jpg"

        # Upload the thumbnail and return the public URL
        # You must implement upload_file_to_storage(local_path, dest_key) to match your storage provider.
        # Example: return await upload_file_to_storage(local_thumb, dest_key)
        thumb_url = await upload_file_to_storage(local_thumb, dest_key)
        return thumb_url
    except Exception as e:
        print(f"_generate_and_upload_thumbnail error for {video_url}: {e}")
        return None
    finally:
        # cleanup temp files
        try:
            if local_video and os.path.exists(local_video):
                os.remove(local_video)
            if local_thumb and os.path.exists(local_thumb):
                os.remove(local_thumb)
        except Exception:
            pass

# Placeholder: implement this for your storage provider.
# Example implementations:
# - For Google Cloud Storage: use google.cloud.storage.Client().bucket(...).blob(dest_key).upload_from_filename(...)
# - For AWS S3: use boto3.client('s3').upload_file(local_path, bucket, dest_key, ExtraArgs={'ACL':'public-read', 'ContentType':'image/jpeg'})
# storage.py already defines: s3_client, RAILWAY_BUCKET, BASE_URL

async def upload_file_to_storage(local_path: str, dest_key: str) -> Optional[str]:
    """
    Upload local_path to Railway Object Storage and return a permanent proxy URL.
    """
    try:
        # Read file bytes
        with open(local_path, "rb") as f:
            file_bytes = f.read()

        # Upload to bucket
        s3_client.put_object(
            Bucket=RAILWAY_BUCKET,
            Key=dest_key,
            Body=file_bytes,
            ContentType="image/jpeg",
        )

        # Return proxy URL (served via your FastAPI /media route)
        return f"{BASE_URL}/media/{dest_key}"
    except Exception as e:
        logger.error(f"❌ Failed to upload {local_path} to storage: {e}", exc_info=True)
        return None


# ---------------------------
# LISTING READ ENDPOINTS (ADMIN & LANDLORD)
# ---------------------------
@router.get("/admin/list")
async def admin_list_boardinghouses(
    university: Optional[str] = Query(None),
    search: Optional[str] = Query(None),
    current_user: dict = Depends(get_current_admin),
):
    """List all boarding houses for the admin management portal, newest first."""
    try:
        docs = db.collection("BOARDINGHOUSES").stream()
        items = []
        uni_filter = canonical_university(university) if university and university.upper() != "ALL" else None
        q = (search or "").strip().lower()

        for doc in docs:
            raw = doc.to_dict() or {}
            if uni_filter:
                doc_unis = [canonical_university(u) for u in (raw.get("universities") or []) if u]
                if uni_filter not in doc_unis:
                    continue
            if q:
                hay = f"{raw.get('name', '')} {raw.get('location', '')} {doc.id}".lower()
                if q not in hay:
                    continue
            item = _serialize_doc(doc)
            item["_sort_ts"] = _created_ts(raw)
            items.append(item)

        items.sort(key=lambda x: x.get("_sort_ts", 0.0), reverse=True)
        for item in items:
            item.pop("_sort_ts", None)
        return {"data": items, "total": len(items)}
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Error listing boarding houses: {str(e)}")


@router.get("/detect-campuses")
async def detect_campuses_from_gps(
    lat: float = Query(...),
    lng: float = Query(...),
    current_user: dict = Depends(get_admin_or_landlord),
):
    """Auto-detect nearby university campuses and cluster from GPS coordinates."""
    return detect_nearby_campuses([lat, lng], load_campuses(db))


@router.get("/landlord/mine")
async def landlord_list_boardinghouses(
    current_user: dict = Depends(get_admin_or_landlord),
):
    """List boarding houses belonging to the authenticated landlord (with phone-link self-heal)."""
    try:
        user_id = current_user.get("user_id")
        if not user_id:
            raise HTTPException(status_code=403, detail="Missing user identity")

        def _query_mine():
            return list(
                db.collection("BOARDINGHOUSES")
                .where("landlord_id", "==", user_id)
                .stream()
            )

        docs = _query_mine()
        if not docs and current_user.get("role") == "landlord":
            ll_snap = db.collection("LANDLORDS").document(user_id).get()
            if ll_snap.exists:
                phone = (ll_snap.to_dict() or {}).get("phone_number") or ""
                if phone and link_boardinghouses_by_phone(user_id, phone):
                    docs = _query_mine()

        items = []
        for doc in docs:
            raw = doc.to_dict() or {}
            item = _serialize_doc(doc)
            item["_sort_ts"] = _created_ts(raw)
            items.append(item)
        items.sort(key=lambda x: x.get("_sort_ts", 0.0), reverse=True)
        for item in items:
            item.pop("_sort_ts", None)
        return {"data": items, "total": len(items)}
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Error fetching landlord boarding houses: {str(e)}")


# ---------------- Updated endpoint ----------------
@router.post("/admin/assign_boardinghouse")
async def assign_boardinghouse(
    boardinghouse: BoardingHouse,
    current_user: dict = Depends(get_current_admin)
):
    try:
        landlord_name = boardinghouse.name
        universities = _normalize_universities(
            getattr(boardinghouse, "universities", None),
            fallback_uni=current_user.get("university"),
        )
        landlord_id = boardinghouse.landlord_id or current_user.get("user_id") or "adminL-id"
        bh_id = generate_boardinghouse_id(landlord_name)

        gallery, cover_image = _build_gallery_and_cover(boardinghouse)

        # Prepare data for storage
        boardinghouse_data = boardinghouse.dict(exclude_unset=True)
        boardinghouse_data.update({
            "id": bh_id,
            "landlord_id": landlord_id,
            "universities": universities,
            "created_at": SERVER_TIMESTAMP,
            "gallery": gallery,
            "space_description": boardinghouse.space_description or "Kleno will update you when number of space is available.",
            "conditions": boardinghouse.conditions or None,
            "public_T": boardinghouse.public_T or None,
            "rating": boardinghouse.rating,
            "gender_male": bool(boardinghouse.gender_male),
            "gender_female": bool(boardinghouse.gender_female),
            "gender_both": bool(boardinghouse.gender_both),
            "GPS_coordinates": boardinghouse.GPS_coordinates or None,
            "yango_coordinates": boardinghouse.yango_coordinates or boardinghouse.GPS_coordinates or None,
            "region": boardinghouse.region.lower().strip() if boardinghouse.region else None,
            "cover_image": cover_image,
            "phone_number": boardinghouse.phone_number or None,
        })

        commute = commute_for_house(boardinghouse_data, load_campuses(db))
        if commute:
            boardinghouse_data["commute"] = commute

        # Save under each university's HOME collection
        _sync_home_collections(bh_id, boardinghouse_data, [], universities)

        # Save globally
        db.collection("BOARDINGHOUSES").document(bh_id).set(boardinghouse_data)

        notify_result = broadcast_boardinghouse_notification(
            universities,
            house_id=bh_id,
            house_name=landlord_name,
            title="New Boarding House Listed",
            body=f"{landlord_name} is now available on KLENO.",
            detail_url=f"/home/boardinghouse/{bh_id}",
            expand_cluster=True,
        )

        return {
            "message": "✅ Boarding house assigned successfully",
            "boardinghouse_id": bh_id,
            "stored_in": [f"HOME/{u}/BOARDHOUSE" for u in universities] + ["BOARDINGHOUSES (global)"],
            "notified_universities": notify_result["notified_universities"],
        }

    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Error assigning boarding house: {str(e)}")



@router.patch("/admin/update/{id}")
async def admin_update_boardinghouse(
    id: str,
    updates: dict = Body(...),
    current_user: dict = Depends(get_current_admin)
):
    """
    Admin can update any boarding house listing.

    - Updates global BOARDINGHOUSES collection
    - Updates all HOME/{university}/BOARDHOUSE copies (including added/removed universities)
    - Sends boarding house update notifications
    """

    try:
        bh_ref = db.collection("BOARDINGHOUSES").document(id)
        bh_doc = bh_ref.get()

        if not bh_doc.exists:
            raise HTTPException(status_code=404, detail="Boarding house not found")

        data = bh_doc.to_dict() or {}
        old_universities = list(data.get("universities") or [])

        update_data = {k: v for k, v in updates.items() if k in _FULL_EDIT_ALLOWED_FIELDS}
        if not update_data:
            raise HTTPException(status_code=400, detail="No valid fields to update")

        if "region" in update_data and isinstance(update_data["region"], str):
            update_data["region"] = update_data["region"].strip().lower() or None

        if "universities" in update_data:
            update_data["universities"] = _normalize_universities(update_data["universities"], fallback_uni="UNZAM")

        merged = {**data, **update_data}
        if "GPS_coordinates" in update_data or "yango_coordinates" in update_data:
            commute = commute_for_house(merged, load_campuses(db))
            if commute:
                update_data["commute"] = commute
                merged["commute"] = commute

        notify_updates = dict(update_data)
        update_data["updated_at"] = SERVER_TIMESTAMP
        merged["updated_at"] = SERVER_TIMESTAMP

        # Update global document
        bh_ref.set(update_data, merge=True)

        # Sync university collections
        new_universities = list(update_data.get("universities") or old_universities)
        _sync_home_collections(id, merged, old_universities, new_universities)

        bh_name = merged.get("name", "A boarding house")
        broadcast_boardinghouse_notification(
            new_universities or ["UNZAM"],
            house_id=id,
            house_name=bh_name,
            title="Boarding House Updated",
            body=f"{bh_name} has new updates available.",
            updates=notify_updates,
            detail_url=f"/home/boardinghouse/{id}",
            expand_cluster=True,
        )

        return {
            "message": "Admin updated boarding house successfully",
            "boardinghouse_id": id,
            "updated_fields": list(notify_updates.keys()),
        }

    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(
            status_code=500,
            detail=f"Admin update failed: {str(e)}"
        )


# ---------------------------
# LANDLORD: Create boarding house
# ---------------------------
@router.post("/landlord/create", response_model=dict)
async def create_boardinghouse(
    boardinghouse: BoardingHouse,
    current_user: dict = Depends(get_admin_or_landlord)
):
    """
    Landlord creates a boarding house listing.
    - Stores globally and under each university HOME collection.
    - Computes walking commute and preserves structured gallery.
    - Broadcasts to landlords_{university} and cluster student channels.
    """
    try:
        landlord_id = current_user.get("user_id")
        if current_user.get("role") not in ["landlord", "admin"]:
            raise HTTPException(status_code=403, detail="Only landlords or admins can create boarding houses")

        campuses = load_campuses(db)
        detected = None
        if boardinghouse.GPS_coordinates and (
            current_user.get("role") == "landlord" or not boardinghouse.universities
        ):
            detected = detect_nearby_campuses(boardinghouse.GPS_coordinates, campuses)
            universities = detected["universities"]
        else:
            universities = _normalize_universities(
                getattr(boardinghouse, "universities", None),
                fallback_uni=current_user.get("university"),
            )

        bh_id = generate_boardinghouse_id(boardinghouse.name)
        gallery, cover_image = _build_gallery_and_cover(boardinghouse)

        boardinghouse_data = boardinghouse.dict(exclude_unset=True)
        boardinghouse_data.update({
            "id": bh_id,
            "landlord_id": landlord_id,
            "universities": universities,
            "created_at": SERVER_TIMESTAMP,
            "gallery": gallery,
            "space_description": boardinghouse.space_description or "Kleno will update you when number of space is available.",
            "conditions": boardinghouse.conditions or None,
            "public_T": boardinghouse.public_T or None,
            "rating": boardinghouse.rating,
            "gender_male": bool(boardinghouse.gender_male),
            "gender_female": bool(boardinghouse.gender_female),
            "gender_both": bool(boardinghouse.gender_both),
            "GPS_coordinates": boardinghouse.GPS_coordinates or None,
            "yango_coordinates": boardinghouse.yango_coordinates or boardinghouse.GPS_coordinates or None,
            "region": boardinghouse.region.lower().strip() if boardinghouse.region else None,
            "cover_image": cover_image,
            "phone_number": boardinghouse.phone_number or None,
        })

        commute = (detected["commute"] if detected else None) or commute_for_house(boardinghouse_data, campuses)
        if commute:
            boardinghouse_data["commute"] = commute

        # Save under each university HOME collection + globally
        _sync_home_collections(bh_id, boardinghouse_data, [], universities)
        db.collection("BOARDINGHOUSES").document(bh_id).set(boardinghouse_data)

        # Broadcast to landlords channel
        photo_count = len(gallery or boardinghouse.images or [])
        for univ in universities:
            try:
                topic = f"landlords_{canonical_university(univ)}"
                message = messaging.Message(
                    notification=messaging.Notification(
                        title="New Boarding House Added",
                        body=f"{boardinghouse.name} has been listed with {photo_count} photos."
                    ),
                    topic=topic,
                    data={"boardinghouse_id": bh_id}
                )
                messaging.send(message)
            except Exception:
                pass

        # Broadcast to students across cluster universities
        notify_result = broadcast_boardinghouse_notification(
            universities,
            house_id=bh_id,
            house_name=boardinghouse.name,
            title="New Boarding House Listed",
            body=f"{boardinghouse.name} is now available on KLENO.",
            detail_url=f"/home/boardinghouse/{bh_id}",
            expand_cluster=True,
        )

        return {
            "message": "✅ Boarding house created successfully",
            "boardinghouse_id": bh_id,
            "stored_in": [f"HOME/{u}/BOARDHOUSE" for u in universities] + ["BOARDINGHOUSES (global)"],
            "notified_universities": notify_result["notified_universities"],
        }

    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Error creating boarding house: {str(e)}")


@router.patch("/landlord/update/{id}")
async def update_boardinghouse(
    id: str,
    university: Optional[str] = Body(None),
    updates: dict = Body(...),
    current_user: dict = Depends(get_admin_or_landlord)
):
    """
    Full boarding house update endpoint for landlords (or admin).
    """

    try:
        user_uni = current_user.get("university")
        if (
            university
            and user_uni
            and str(user_uni).upper() != "ALL"
            and university != user_uni
            and current_user.get("role") != "admin"
        ):
            raise HTTPException(status_code=403, detail="University mismatch")

        landlord_id = current_user.get("user_id")
        bh_ref = db.collection("BOARDINGHOUSES").document(id)
        bh_doc = bh_ref.get()

        if not bh_doc.exists:
            raise HTTPException(status_code=404, detail="Boarding house not found")

        data = bh_doc.to_dict() or {}
        if data.get("landlord_id") != landlord_id and current_user.get("role") != "admin":
            raise HTTPException(status_code=403, detail="You cannot update this boarding house")

        landlord_allowed = _FULL_EDIT_ALLOWED_FIELDS - {"landlord_id", "rating"}
        update_data = {k: v for k, v in updates.items() if k in landlord_allowed}
        if not update_data:
            raise HTTPException(status_code=400, detail="No valid fields provided")

        if "region" in update_data and isinstance(update_data["region"], str):
            update_data["region"] = update_data["region"].strip().lower() or None

        old_universities = list(data.get("universities") or [])
        if "universities" in update_data:
            update_data["universities"] = _normalize_universities(update_data["universities"], fallback_uni="UNZAM")

        merged = {**data, **update_data}
        if "GPS_coordinates" in update_data or "yango_coordinates" in update_data:
            campuses = load_campuses(db)
            gps_val = update_data.get("GPS_coordinates")
            if gps_val and current_user.get("role") == "landlord" and "universities" not in update_data:
                detected = detect_nearby_campuses(gps_val, campuses)
                update_data["universities"] = detected["universities"]
                merged["universities"] = detected["universities"]
                if detected.get("commute"):
                    update_data["commute"] = detected["commute"]
                    merged["commute"] = detected["commute"]
            else:
                commute = commute_for_house(merged, campuses)
                if commute:
                    update_data["commute"] = commute
                    merged["commute"] = commute

        notify_updates = dict(update_data)
        update_data["updated_at"] = SERVER_TIMESTAMP
        merged["updated_at"] = SERVER_TIMESTAMP

        bh_ref.set(update_data, merge=True)

        new_universities = list(update_data.get("universities") or old_universities)
        _sync_home_collections(id, merged, old_universities, new_universities)

        bh_name = merged.get("name", "A boarding house")
        broadcast_boardinghouse_notification(
            new_universities or ([university] if university else ["UNZAM"]),
            house_id=id,
            house_name=bh_name,
            title="Boarding House Updated",
            body=f"{bh_name} has new updates. Tap to view.",
            updates=notify_updates,
            detail_url=f"/home/boardinghouse/{id}",
            expand_cluster=True,
        )

        return {
            "message": "Boarding house updated successfully",
            "boardinghouse_id": id,
            "updated_fields": list(notify_updates.keys()),
        }

    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Update failed: {str(e)}")


# ---------------------------
# LANDLORD: Update availability
# ---------------------------
@router.patch("/landlord/update_availability/{id}")
async def update_availability(
    id: str,
    university: Optional[str] = Query(None),
    updates: dict = Body(...),
    current_user: dict = Depends(get_admin_or_landlord)
):
    """
    Landlord (or admin) updates availability/prices of a boarding house and notifies students.
    """
    user_uni = current_user.get("university")
    if (
        university
        and user_uni
        and str(user_uni).upper() != "ALL"
        and university != user_uni
        and current_user.get("role") != "admin"
    ):
        raise HTTPException(status_code=403, detail="University mismatch")

    try:
        boardinghouse_ref = db.collection("BOARDINGHOUSES").document(id)
        boardinghouse_doc = boardinghouse_ref.get()
        if not boardinghouse_doc.exists:
            raise HTTPException(status_code=404, detail="Boarding house not found")

        data = boardinghouse_doc.to_dict() or {}
        landlord_id = current_user.get("user_id")

        if data.get("landlord_id") != landlord_id and current_user.get("role") != "admin":
            raise HTTPException(status_code=403, detail="You do not have permission to update this boarding house")

        update_data = {key: value for key, value in updates.items() if key in _AVAILABILITY_ALLOWED_FIELDS}
        if not update_data:
            raise HTTPException(status_code=400, detail="No valid fields to update")

        notify_updates = dict(update_data)
        update_data["updated_at"] = SERVER_TIMESTAMP

        boardinghouse_ref.set(update_data, merge=True)
        universities = list(data.get("universities") or [])
        for univ in universities:
            db.collection("HOME").document(univ).collection("BOARDHOUSE").document(id).set(update_data, merge=True)

        bh_name = data.get("name", "A boarding house")
        notify_result = broadcast_boardinghouse_notification(
            universities or ([university] if university else ["UNZAM"]),
            house_id=id,
            house_name=bh_name,
            title="New Availability",
            body=f"{bh_name} has updated room availability.",
            updates=notify_updates,
            detail_url=f"/home/boardinghouse/{id}",
            expand_cluster=True,
        )

        return {
            "message": f"Availability updated for boarding house {id}",
            "notified_universities": notify_result["notified_universities"],
        }

    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Error updating availability: {str(e)}")


@router.delete("/admin/delete/{id}", response_model=dict)
async def delete_boardinghouse(
    id: str = Path(..., description="Boarding house ID to delete"),
    university: Optional[str] = Body(None, embed=True, description="Optional university to delete from"),
    current_user: dict = Depends(get_current_admin)
):
    """
    Permanently delete a boarding house from both global and all university collections.
    Admin-only access.
    """
    try:
        global_ref = db.collection("BOARDINGHOUSES").document(id)
        global_doc = global_ref.get()
        if not global_doc.exists:
            raise HTTPException(status_code=404, detail="Boarding house not found")

        raw = global_doc.to_dict() or {}
        target_unis = list(raw.get("universities") or [])
        if university and university not in target_unis:
            target_unis.append(university)

        global_ref.delete()

        deleted_from = ["BOARDINGHOUSES"]
        for univ in target_unis:
            scoped_ref = db.collection("HOME").document(univ).collection("BOARDHOUSE").document(id)
            if scoped_ref.get().exists:
                scoped_ref.delete()
                deleted_from.append(f"HOME/{univ}/BOARDHOUSE")

        return {
            "message": f"🗑️ Boarding house {id} deleted successfully",
            "deleted_from": deleted_from,
        }

    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Error deleting boarding house: {str(e)}")


@router.post("/upload")
async def upload_media(
    university: str = Form("ALL"),
    student_id: str = Form(None),
    file: UploadFile = File(...),
    current_user: dict = Depends(get_admin_or_landlord),
):
    try:
        from CUZ.yearbook.profile.storage import upload_file_bytes

        contents = await file.read()
        if not contents:
            raise HTTPException(status_code=400, detail="Empty file upload")

        content_type = file.content_type or "application/octet-stream"
        if content_type.startswith("image/"):
            contents = compress_to_720(contents)

        sid = student_id or current_user.get("user_id") or "admin"
        uni_segment = (university or "ALL").strip() or "ALL"
        unique_id = uuid.uuid4()
        original_name = file.filename or "upload.bin"
        clean_filename = original_name.replace(" ", "_")
        key = f"{uni_segment}/{sid}/{unique_id}_{clean_filename}"

        url = upload_file_bytes(
            key=key,
            file_bytes=contents,
            content_type=content_type,
        )

        return {
            "url": url,
            "filename": original_name,
            "content_type": content_type,
            "uploaded_at": datetime.utcnow().isoformat(),
        }

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Upload error: {str(e)}")
        raise HTTPException(status_code=500, detail=f"Upload failed: {str(e)}")


@router.post("/admin/recompute-commute")
async def admin_recompute_commute(current_user: dict = Depends(get_current_admin)):
    """Backfill pre-computed walking commute metrics on all boarding house documents."""
    stats = recompute_all(db)
    return {"status": "ok", **stats}


_SCOUT_ROOM_STATUS_FIELDS = (
    "singleroom",
    "sharedroom_2",
    "sharedroom_3",
    "sharedroom_4",
    "sharedroom_5",
    "sharedroom_6",
    "sharedroom_12",
    "apartment",
)


@router.get("/admin/availability-reports", response_model=dict)
async def admin_list_availability_reports(
    include_resolved: bool = Query(False),
    current_user: dict = Depends(get_current_admin),
):
    """
    List student scout availability reports grouped by boarding house so Admin can
    phone the landlord and confirm before changing room availability.
    """
    try:
        items = list_availability_reports_grouped(include_resolved=include_resolved)
        priority_count = sum(1 for item in items if item.get("severity") == "priority")
        return {
            "data": items,
            "total": len(items),
            "priority_count": priority_count,
        }
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to load availability reports: {str(e)}")


@router.post("/admin/availability-reports/{house_id}/resolve", response_model=dict)
async def admin_resolve_availability_report(
    house_id: str,
    payload: dict = Body(...),
    current_user: dict = Depends(get_current_admin),
):
    """
    Resolve open student scout reports for a boarding house after Admin confirmation.
    - action: 'confirmed_full' | 'confirmed_available' | 'dismissed'
    - mark_open_rooms_full: if true, updates currently 'Available' room fields to 'Unavailable'
    """
    action = str((payload or {}).get("action") or "dismissed").strip().lower()
    if action not in {"confirmed_full", "confirmed_available", "dismissed"}:
        raise HTTPException(status_code=400, detail="Invalid resolution action")

    mark_open_rooms_full = bool((payload or {}).get("mark_open_rooms_full", False))
    updated_rooms: List[str] = []

    if mark_open_rooms_full:
        bh_ref = db.collection("BOARDINGHOUSES").document(house_id)
        bh_doc = bh_ref.get()
        if not bh_doc.exists:
            raise HTTPException(status_code=404, detail="Boarding house not found")

        data = bh_doc.to_dict() or {}
        room_updates = {}
        for field in _SCOUT_ROOM_STATUS_FIELDS:
            if str(data.get(field) or "").strip().lower() == "available":
                room_updates[field] = "Unavailable"
                updated_rooms.append(field)

        if room_updates:
            room_updates["updated_at"] = SERVER_TIMESTAMP
            bh_ref.set(room_updates, merge=True)
            universities = list(data.get("universities") or [])
            for univ in universities:
                db.collection("HOME").document(univ).collection("BOARDHOUSE").document(house_id).set(room_updates, merge=True)

            bh_name = data.get("name", "A boarding house")
            broadcast_boardinghouse_notification(
                universities or ["UNZAM"],
                house_id=house_id,
                house_name=bh_name,
                title="Availability Updated",
                body=f"{bh_name} has been updated after landlord verification.",
                updates=room_updates,
                detail_url=f"/home/boardinghouse/{house_id}",
                expand_cluster=True,
            )

    admin_id = str(current_user.get("user_id") or "admin")
    resolved_count = resolve_house_availability_reports(
        house_id=house_id,
        action=action,
        admin_id=admin_id,
    )

    return {
        "ok": True,
        "house_id": house_id,
        "action": action,
        "resolved_reports": resolved_count,
        "rooms_marked_full": updated_rooms,
    }






