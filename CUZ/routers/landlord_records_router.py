"""Landlord student record-keeping, room price auto-fill, rent reminders, and yearly summary."""

import logging
import re
import uuid
from datetime import date, datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Tuple

from fastapi import APIRouter, Depends, HTTPException, Query
from firebase_admin import messaging
from google.cloud import firestore
from pydantic import BaseModel, Field

from CUZ.core.firebase import db
from CUZ.core.security import get_admin_or_landlord

logger = logging.getLogger("routers.landlord_records")
router = APIRouter(prefix="/landlord/records", tags=["Landlord Records"])

LUSAKA_TZ = timezone(timedelta(hours=2))

ROOM_PRICE_SPECS: Dict[str, Tuple[str, str]] = {
    "single": ("Single Room", "price_1"),
    "shared_2": ("2 Shared", "price_2"),
    "shared_3": ("3 Shared", "price_3"),
    "shared_4": ("4 Shared", "price_4"),
    "shared_5": ("5 Shared", "price_5"),
    "shared_6": ("6 Shared", "price_6"),
    "shared_12": ("12 Shared", "price_12"),
    "apartment": ("Apartment", "price_apartment"),
}


def lusaka_today() -> date:
    """Return current Lusaka (CAT UTC+2) calendar date."""
    return datetime.now(LUSAKA_TZ).date()


def _parse_iso_date(raw: str, field_name: str = "date") -> date:
    text = str(raw or "").strip()[:10]
    try:
        return date.fromisoformat(text)
    except ValueError:
        raise HTTPException(status_code=400, detail=f"Invalid {field_name}: expected YYYY-MM-DD.")


def _parse_price(raw: Any) -> float:
    if raw is None or isinstance(raw, bool):
        return 0.0
    if isinstance(raw, (int, float)):
        return max(0.0, float(raw))
    cleaned = re.sub(r"[^0-9.]", "", str(raw).replace(",", ""))
    if not cleaned:
        return 0.0
    try:
        return max(0.0, float(cleaned))
    except ValueError:
        return 0.0


def _room_label(room_type: str) -> str:
    spec = ROOM_PRICE_SPECS.get(str(room_type or "").strip())
    return spec[0] if spec else str(room_type or "Room").replace("_", " ").title()


def _resolve_owner_id(current_user: dict, landlord_id: Optional[str] = None) -> str:
    uid = str(current_user.get("user_id") or "").strip()
    role = str(current_user.get("role") or "").strip().lower()
    if role == "admin" and landlord_id and str(landlord_id).strip():
        return str(landlord_id).strip()
    if not uid:
        raise HTTPException(status_code=403, detail="Missing landlord identity.")
    return uid


def _enrich_record(rec_id: str, raw: dict, today: Optional[date] = None) -> Dict[str, Any]:
    ref_today = today or lusaka_today()
    data = dict(raw or {})
    status = str(data.get("status") or "active").strip().lower()
    due_str = str(data.get("due_date") or "").strip()[:10]
    paid_str = str(data.get("paid_date") or "").strip()[:10]
    reminder_days = int(data.get("reminder_days_before") if data.get("reminder_days_before") is not None else 3)

    days_until_due: Optional[int] = None
    due_status = "paid"
    if status == "moved_out":
        due_status = "moved_out"
    elif due_str:
        try:
            due_d = date.fromisoformat(due_str)
            days_until_due = (due_d - ref_today).days
            if days_until_due < 0:
                due_status = "overdue"
            elif days_until_due == 0:
                due_status = "due_today"
            elif days_until_due <= reminder_days:
                due_status = "due_soon"
            else:
                due_status = "paid"
        except ValueError:
            due_status = "paid"

    payments = [p for p in (data.get("payments") or []) if isinstance(p, dict)]
    payments.sort(key=lambda p: str(p.get("paid_date") or p.get("recorded_at") or ""), reverse=True)
    total_paid_all_time = round(sum(_parse_price(p.get("amount")) for p in payments), 2)
    if not payments and _parse_price(data.get("amount_paid")) > 0:
        total_paid_all_time = round(_parse_price(data.get("amount_paid")), 2)

    room_type = str(data.get("room_type") or "single")
    return {
        "id": rec_id,
        "landlord_id": str(data.get("landlord_id") or ""),
        "boardinghouse_id": str(data.get("boardinghouse_id") or ""),
        "boardinghouse_name": str(data.get("boardinghouse_name") or "Boarding House"),
        "student_name": str(data.get("student_name") or ""),
        "student_phone": str(data.get("student_phone") or ""),
        "room_type": room_type,
        "room_label": str(data.get("room_label") or _room_label(room_type)),
        "room_number": str(data.get("room_number") or ""),
        "monthly_price": round(_parse_price(data.get("monthly_price")), 2),
        "amount_paid": round(_parse_price(data.get("amount_paid")), 2),
        "paid_date": paid_str,
        "due_date": due_str,
        "year": int(data.get("year") or (int(paid_str[:4]) if len(paid_str) >= 4 and paid_str[:4].isdigit() else ref_today.year)),
        "reminder_days_before": reminder_days,
        "status": status,
        "due_status": due_status,
        "days_until_due": days_until_due,
        "notes": str(data.get("notes") or ""),
        "payments": payments,
        "payment_count": len(payments),
        "total_paid_all_time": total_paid_all_time,
        "last_reminded_due_date": data.get("last_reminded_due_date"),
        "created_at": str(data.get("created_at") or ""),
        "updated_at": str(data.get("updated_at") or ""),
    }


def _record_belongs_to_year(rec: Dict[str, Any], target_year: int) -> bool:
    yr_prefix = f"{target_year}-"
    if rec.get("year") == target_year:
        return True
    if str(rec.get("paid_date") or "").startswith(yr_prefix):
        return True
    if str(rec.get("due_date") or "").startswith(yr_prefix):
        return True
    for p in rec.get("payments") or []:
        if str(p.get("paid_date") or "").startswith(yr_prefix):
            return True
    paid_s = str(rec.get("paid_date") or "")
    due_s = str(rec.get("due_date") or "")
    if paid_s and paid_s <= f"{target_year}-12-31":
        if rec.get("status") == "active" and (not due_s or due_s >= f"{target_year}-01-01"):
            return True
    return False


def _collected_in_year(rec: Dict[str, Any], target_year: int) -> float:
    yr_prefix = f"{target_year}-"
    payments = rec.get("payments") or []
    if payments:
        return round(
            sum(_parse_price(p.get("amount")) for p in payments if str(p.get("paid_date") or "").startswith(yr_prefix)),
            2,
        )
    if str(rec.get("paid_date") or "").startswith(yr_prefix):
        return round(_parse_price(rec.get("amount_paid")), 2)
    return 0.0


def _collect_available_years(records: List[Dict[str, Any]], current_year: int) -> List[int]:
    years = {current_year}
    for rec in records:
        if isinstance(rec.get("year"), int):
            years.add(rec["year"])
        for field in (rec.get("paid_date"), rec.get("due_date")):
            if field and len(str(field)) >= 4 and str(field)[:4].isdigit():
                years.add(int(str(field)[:4]))
        for p in rec.get("payments") or []:
            pd = str(p.get("paid_date") or "")
            if len(pd) >= 4 and pd[:4].isdigit():
                years.add(int(pd[:4]))
    return sorted(years, reverse=True)


def _lookup_house_and_price(
    boardinghouse_id: str,
    room_type: str,
    owner_id: str,
    is_admin: bool,
) -> Tuple[str, float]:
    snap = db.collection("BOARDINGHOUSES").document(boardinghouse_id).get()
    if not snap.exists:
        raise HTTPException(status_code=404, detail="Selected boarding house was not found.")
    data = snap.to_dict() or {}
    if not is_admin and str(data.get("landlord_id") or "") != owner_id:
        raise HTTPException(status_code=403, detail="You can only add student records to your own boarding houses.")
    house_name = str(data.get("name") or data.get("name_boardinghouse") or boardinghouse_id)
    spec = ROOM_PRICE_SPECS.get(room_type)
    configured_price = _parse_price(data.get(spec[1])) if spec else 0.0
    return house_name, configured_price


class StudentRecordCreate(BaseModel):
    boardinghouse_id: str = Field(..., min_length=2)
    student_name: str = Field(..., min_length=2, max_length=80)
    student_phone: Optional[str] = Field("", max_length=30)
    room_type: str = Field("single", max_length=30)
    room_number: Optional[str] = Field("", max_length=30)
    monthly_price: Optional[float] = Field(None, ge=0)
    amount_paid: Optional[float] = Field(None, ge=0)
    paid_date: str = Field(..., min_length=10, max_length=10)
    due_date: str = Field(..., min_length=10, max_length=10)
    reminder_days_before: int = Field(3, ge=0, le=30)
    notes: Optional[str] = Field("", max_length=500)


class StudentRecordUpdate(BaseModel):
    boardinghouse_id: Optional[str] = None
    student_name: Optional[str] = Field(None, min_length=2, max_length=80)
    student_phone: Optional[str] = Field(None, max_length=30)
    room_type: Optional[str] = Field(None, max_length=30)
    room_number: Optional[str] = Field(None, max_length=30)
    monthly_price: Optional[float] = Field(None, ge=0)
    paid_date: Optional[str] = Field(None, min_length=10, max_length=10)
    due_date: Optional[str] = Field(None, min_length=10, max_length=10)
    reminder_days_before: Optional[int] = Field(None, ge=0, le=30)
    status: Optional[str] = Field(None, pattern="^(active|moved_out)$")
    notes: Optional[str] = Field(None, max_length=500)


class RentPaymentPayload(BaseModel):
    amount: float = Field(..., gt=0)
    paid_date: str = Field(..., min_length=10, max_length=10)
    next_due_date: str = Field(..., min_length=10, max_length=10)
    note: Optional[str] = Field("", max_length=300)


@router.get("", response_model=dict)
@router.get("/", response_model=dict)
async def list_student_records(
    year: Optional[int] = Query(None, ge=2020, le=2100),
    boardinghouse_id: Optional[str] = Query(None),
    status: Optional[str] = Query(None),
    landlord_id: Optional[str] = Query(None),
    current_user: dict = Depends(get_admin_or_landlord),
):
    """Return landlord student records, urgent due reminders, and yearly summary totals."""
    owner_id = _resolve_owner_id(current_user, landlord_id)
    today = lusaka_today()
    target_year = year or today.year

    docs = list(db.collection("LANDLORDS").document(owner_id).collection("tenant_records").stream())
    all_records = [_enrich_record(doc.id, doc.to_dict() or {}, today=today) for doc in docs]

    reminders = [
        rec for rec in all_records
        if rec["status"] == "active" and rec["due_status"] in ("overdue", "due_today", "due_soon")
    ]
    reminders.sort(key=lambda r: (r["days_until_due"] if r["days_until_due"] is not None else 9999))

    available_years = _collect_available_years(all_records, today.year)
    total_students_year = sum(1 for r in all_records if _record_belongs_to_year(r, target_year))
    active_students = sum(1 for r in all_records if r["status"] == "active")
    moved_out_students = sum(1 for r in all_records if r["status"] == "moved_out")
    overdue_count = sum(1 for r in reminders if r["due_status"] == "overdue")
    due_today_count = sum(1 for r in reminders if r["due_status"] == "due_today")
    due_soon_count = sum(1 for r in reminders if r["due_status"] == "due_soon")
    total_collected_year = round(sum(_collected_in_year(r, target_year) for r in all_records), 2)

    by_house: Dict[str, Dict[str, Any]] = {}
    for rec in all_records:
        hid = rec["boardinghouse_id"] or "unknown"
        entry = by_house.setdefault(hid, {
            "boardinghouse_id": hid,
            "name": rec["boardinghouse_name"] or hid,
            "active": 0,
            "total_year": 0,
            "collected_year": 0.0,
        })
        if rec["status"] == "active":
            entry["active"] += 1
        if _record_belongs_to_year(rec, target_year):
            entry["total_year"] += 1
        entry["collected_year"] = round(entry["collected_year"] + _collected_in_year(rec, target_year), 2)

    filtered = list(all_records)
    if boardinghouse_id:
        filtered = [r for r in filtered if r["boardinghouse_id"] == boardinghouse_id]
    if year is not None:
        filtered = [r for r in filtered if _record_belongs_to_year(r, year)]
    if status == "active":
        filtered = [r for r in filtered if r["status"] == "active"]
    elif status == "moved_out":
        filtered = [r for r in filtered if r["status"] == "moved_out"]
    elif status == "due":
        filtered = [r for r in filtered if r["status"] == "active" and r["due_status"] in ("overdue", "due_today", "due_soon")]

    filtered.sort(
        key=lambda r: (
            0 if r["status"] == "active" else 1,
            r["days_until_due"] if r["days_until_due"] is not None else 9999,
            r["student_name"].lower(),
        )
    )

    return {
        "data": filtered,
        "reminders": reminders,
        "summary": {
            "year": target_year,
            "available_years": available_years,
            "total_students_year": total_students_year,
            "active_students": active_students,
            "moved_out_students": moved_out_students,
            "overdue_count": overdue_count,
            "due_today_count": due_today_count,
            "due_soon_count": due_soon_count,
            "total_collected_year": total_collected_year,
            "by_house": by_house,
        },
    }


@router.get("/reminders", response_model=dict)
async def get_landlord_reminders(
    landlord_id: Optional[str] = Query(None),
    current_user: dict = Depends(get_admin_or_landlord),
):
    """Return active due reminders and recent stored reminder log entries."""
    owner_id = _resolve_owner_id(current_user, landlord_id)
    today = lusaka_today()

    docs = list(db.collection("LANDLORDS").document(owner_id).collection("tenant_records").stream())
    live = []
    for doc in docs:
        rec = _enrich_record(doc.id, doc.to_dict() or {}, today=today)
        if rec["status"] == "active" and rec["due_status"] in ("overdue", "due_today", "due_soon"):
            live.append(rec)
    live.sort(key=lambda r: (r["days_until_due"] if r["days_until_due"] is not None else 9999))

    log_docs = list(
        db.collection("LANDLORDS")
        .document(owner_id)
        .collection("reminders")
        .order_by("created_at", direction=firestore.Query.DESCENDING)
        .limit(20)
        .stream()
    )
    history = [{"id": d.id, **(d.to_dict() or {})} for d in log_docs]
    return {"reminders": live, "history": history}


@router.post("", response_model=dict)
@router.post("/", response_model=dict)
async def create_student_record(
    payload: StudentRecordCreate,
    landlord_id: Optional[str] = Query(None),
    current_user: dict = Depends(get_admin_or_landlord),
):
    """Create a landlord student record, auto-filling monthly rent from house config if omitted."""
    owner_id = _resolve_owner_id(current_user, landlord_id)
    is_admin = str(current_user.get("role") or "").lower() == "admin"

    paid_d = _parse_iso_date(payload.paid_date, "paid_date")
    due_d = _parse_iso_date(payload.due_date, "due_date")
    if due_d < paid_d:
        raise HTTPException(status_code=400, detail="Rent due date cannot be earlier than paid date.")

    house_name, configured_price = _lookup_house_and_price(
        payload.boardinghouse_id,
        payload.room_type,
        owner_id,
        is_admin,
    )

    monthly_price = round(
        float(payload.monthly_price) if payload.monthly_price is not None else configured_price,
        2,
    )
    amount_paid = round(
        float(payload.amount_paid) if payload.amount_paid is not None else monthly_price,
        2,
    )

    now_iso = datetime.now(timezone.utc).isoformat()
    record_id = f"TR{uuid.uuid4().hex[:10].upper()}"
    payments = []
    if amount_paid > 0:
        payments.append({
            "id": f"PAY{uuid.uuid4().hex[:8].upper()}",
            "amount": amount_paid,
            "paid_date": paid_d.isoformat(),
            "next_due_date": due_d.isoformat(),
            "note": (payload.notes or "Initial rent payment").strip(),
            "recorded_at": now_iso,
        })

    doc_data = {
        "landlord_id": owner_id,
        "boardinghouse_id": payload.boardinghouse_id,
        "boardinghouse_name": house_name,
        "student_name": payload.student_name.strip(),
        "student_phone": (payload.student_phone or "").strip(),
        "room_type": payload.room_type.strip(),
        "room_label": _room_label(payload.room_type),
        "room_number": (payload.room_number or "").strip(),
        "monthly_price": monthly_price,
        "amount_paid": amount_paid,
        "paid_date": paid_d.isoformat(),
        "due_date": due_d.isoformat(),
        "year": paid_d.year,
        "reminder_days_before": payload.reminder_days_before,
        "status": "active",
        "notes": (payload.notes or "").strip(),
        "payments": payments,
        "last_reminded_due_date": None,
        "created_at": now_iso,
        "updated_at": now_iso,
    }

    db.collection("LANDLORDS").document(owner_id).collection("tenant_records").document(record_id).set(doc_data)
    return {
        "message": "Student record created",
        "record": _enrich_record(record_id, doc_data),
    }


@router.put("/{record_id}", response_model=dict)
async def update_student_record(
    record_id: str,
    payload: StudentRecordUpdate,
    landlord_id: Optional[str] = Query(None),
    current_user: dict = Depends(get_admin_or_landlord),
):
    """Edit student details, status (active/moved_out), room price, or reminder window."""
    owner_id = _resolve_owner_id(current_user, landlord_id)
    is_admin = str(current_user.get("role") or "").lower() == "admin"

    ref = db.collection("LANDLORDS").document(owner_id).collection("tenant_records").document(record_id)
    snap = ref.get()
    if not snap.exists:
        raise HTTPException(status_code=404, detail="Student record not found.")

    existing = snap.to_dict() or {}
    updates: Dict[str, Any] = {"updated_at": datetime.now(timezone.utc).isoformat()}

    target_house_id = payload.boardinghouse_id or existing.get("boardinghouse_id") or ""
    target_room_type = payload.room_type or existing.get("room_type") or "single"

    if payload.boardinghouse_id and payload.boardinghouse_id != existing.get("boardinghouse_id"):
        house_name, configured_price = _lookup_house_and_price(
            payload.boardinghouse_id,
            target_room_type,
            owner_id,
            is_admin,
        )
        updates["boardinghouse_id"] = payload.boardinghouse_id
        updates["boardinghouse_name"] = house_name
        if payload.monthly_price is None and configured_price > 0:
            updates["monthly_price"] = configured_price

    if payload.room_type is not None:
        updates["room_type"] = payload.room_type.strip()
        updates["room_label"] = _room_label(payload.room_type)

    if payload.student_name is not None:
        updates["student_name"] = payload.student_name.strip()
    if payload.student_phone is not None:
        updates["student_phone"] = payload.student_phone.strip()
    if payload.room_number is not None:
        updates["room_number"] = payload.room_number.strip()
    if payload.monthly_price is not None:
        updates["monthly_price"] = round(float(payload.monthly_price), 2)
    if payload.paid_date is not None:
        pd = _parse_iso_date(payload.paid_date, "paid_date")
        updates["paid_date"] = pd.isoformat()
        updates["year"] = pd.year
    if payload.due_date is not None:
        dd = _parse_iso_date(payload.due_date, "due_date")
        updates["due_date"] = dd.isoformat()
        if dd.isoformat() != existing.get("due_date"):
            updates["last_reminded_due_date"] = None
    if payload.reminder_days_before is not None:
        updates["reminder_days_before"] = payload.reminder_days_before
    if payload.status is not None:
        updates["status"] = payload.status
    if payload.notes is not None:
        updates["notes"] = payload.notes.strip()

    merged = {**existing, **updates}
    ref.set(merged, merge=True)
    return {
        "message": "Student record updated",
        "record": _enrich_record(record_id, merged),
    }


@router.post("/{record_id}/payment", response_model=dict)
async def log_rent_payment(
    record_id: str,
    payload: RentPaymentPayload,
    landlord_id: Optional[str] = Query(None),
    current_user: dict = Depends(get_admin_or_landlord),
):
    """Log a rent renewal/payment transaction and roll the due-date timer forward."""
    owner_id = _resolve_owner_id(current_user, landlord_id)
    ref = db.collection("LANDLORDS").document(owner_id).collection("tenant_records").document(record_id)
    snap = ref.get()
    if not snap.exists:
        raise HTTPException(status_code=404, detail="Student record not found.")

    paid_d = _parse_iso_date(payload.paid_date, "paid_date")
    due_d = _parse_iso_date(payload.next_due_date, "next_due_date")
    if due_d < paid_d:
        raise HTTPException(status_code=400, detail="Next due date cannot be earlier than paid date.")

    existing = snap.to_dict() or {}
    now_iso = datetime.now(timezone.utc).isoformat()
    payments = list(existing.get("payments") or [])
    payments.append({
        "id": f"PAY{uuid.uuid4().hex[:8].upper()}",
        "amount": round(float(payload.amount), 2),
        "paid_date": paid_d.isoformat(),
        "next_due_date": due_d.isoformat(),
        "note": (payload.note or "Rent renewal").strip(),
        "recorded_at": now_iso,
    })

    updates = {
        "amount_paid": round(float(payload.amount), 2),
        "paid_date": paid_d.isoformat(),
        "due_date": due_d.isoformat(),
        "year": paid_d.year,
        "status": "active",
        "last_reminded_due_date": None,
        "payments": payments,
        "updated_at": now_iso,
    }
    merged = {**existing, **updates}
    ref.set(merged, merge=True)
    return {
        "message": "Rent payment recorded",
        "record": _enrich_record(record_id, merged),
    }


@router.delete("/{record_id}", response_model=dict)
async def delete_student_record(
    record_id: str,
    landlord_id: Optional[str] = Query(None),
    current_user: dict = Depends(get_admin_or_landlord),
):
    """Permanently delete a landlord student record."""
    owner_id = _resolve_owner_id(current_user, landlord_id)
    ref = db.collection("LANDLORDS").document(owner_id).collection("tenant_records").document(record_id)
    if not ref.get().exists:
        raise HTTPException(status_code=404, detail="Student record not found.")
    ref.delete()
    return {"message": "Student record deleted", "id": record_id}


def scan_landlord_rent_reminders() -> int:
    """Periodic job that saves landlord rent due reminders and sends best-effort FCM push alerts."""
    today = lusaka_today()
    triggered = 0
    try:
        landlord_docs = list(db.collection("LANDLORDS").list_documents())
    except Exception as exc:
        logger.warning("Rent reminder scan failed listing LANDLORDS: %s", exc)
        return 0

    for ll_ref in landlord_docs:
        owner_id = ll_ref.id
        try:
            records = list(ll_ref.collection("tenant_records").stream())
        except Exception:
            continue

        due_items: List[Dict[str, Any]] = []
        for doc in records:
            rec = _enrich_record(doc.id, doc.to_dict() or {}, today=today)
            if rec["status"] != "active" or rec["due_status"] not in ("overdue", "due_today", "due_soon"):
                continue
            if rec.get("last_reminded_due_date") == rec["due_date"] and rec["due_status"] != "overdue":
                continue

            status_label = (
                f"overdue by {abs(rec['days_until_due'])} day(s)"
                if rec["due_status"] == "overdue"
                else "due today"
                if rec["due_status"] == "due_today"
                else f"due in {rec['days_until_due']} day(s)"
            )
            title = f"Rent Reminder: {rec['student_name']}"
            body = (
                f"{rec['student_name']} ({rec['room_label']} @ {rec['boardinghouse_name']}) "
                f"is {status_label} — ZMW {rec['monthly_price']:,.0f} (Due {rec['due_date']})."
            )
            ll_ref.collection("reminders").add({
                "title": title,
                "body": body,
                "record_id": rec["id"],
                "student_name": rec["student_name"],
                "boardinghouse_id": rec["boardinghouse_id"],
                "boardinghouse_name": rec["boardinghouse_name"],
                "due_date": rec["due_date"],
                "monthly_price": rec["monthly_price"],
                "created_at": datetime.now(timezone.utc).isoformat(),
                "read": False,
            })
            doc.reference.set({"last_reminded_due_date": rec["due_date"]}, merge=True)
            due_items.append({"title": title, "body": body, "record_id": rec["id"]})
            triggered += 1

        if due_items:
            try:
                dev_snap = db.collection("DEVICES").document(owner_id).get()
                dev = dev_snap.to_dict() or {} if dev_snap.exists else {}
                token = str(dev.get("device_token") or "")
                if token and not token.startswith("web-") and dev.get("active", False):
                    first = due_items[0]
                    msg = messaging.Message(
                        notification=messaging.Notification(
                            title=first["title"] if len(due_items) == 1 else f"{len(due_items)} Rent Reminders Due",
                            body=first["body"],
                        ),
                        token=token,
                        data={"type": "rent_reminder", "record_id": first["record_id"]},
                    )
                    messaging.send(msg)
            except Exception as fcm_exc:
                logger.debug("Optional landlord FCM send skipped for %s: %s", owner_id, fcm_exc)

    logger.info("Rent reminder scan complete: %d reminder(s) logged.", triggered)
    return triggered
