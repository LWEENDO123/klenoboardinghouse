from datetime import datetime, timedelta, timezone
from typing import Optional, Dict, Any
import hashlib
import math
import os
import json
from dotenv import load_dotenv
from google.cloud import firestore
from google.oauth2 import service_account

load_dotenv()

# ------------------------------
# Firestore client initialization
# ------------------------------
# Prefer the shared app Firestore client from CUZ.core.firebase so all modules
# share one client (and unit tests can cleanly stub CUZ.core.firebase.db).
try:
    from CUZ.core.firebase import db
except Exception:
    SERVICE_ACCOUNT_JSON = os.getenv("serviceAccountKey")
    SERVICE_ACCOUNT_FILE = os.getenv("GOOGLE_APPLICATION_CREDENTIALS")

    if not SERVICE_ACCOUNT_JSON and SERVICE_ACCOUNT_FILE and os.path.exists(SERVICE_ACCOUNT_FILE):
        with open(SERVICE_ACCOUNT_FILE, "r", encoding="utf-8") as file:
            SERVICE_ACCOUNT_JSON = file.read()

    if not SERVICE_ACCOUNT_JSON:
        raise FileNotFoundError(
            "Set serviceAccountKey or GOOGLE_APPLICATION_CREDENTIALS to a Firebase service-account JSON"
        )

    try:
        try:
            service_account_info = json.loads(SERVICE_ACCOUNT_JSON)
        except json.JSONDecodeError:
            service_account_info = json.loads(
                "{" + SERVICE_ACCOUNT_JSON.strip().rstrip(",") + "}"
            )
        nested = service_account_info.get("GOOGLE_APPLICATION_CREDENTIALS") or service_account_info.get("serviceAccountKey")
        if nested:
            service_account_info = json.loads(nested) if isinstance(nested, str) else nested
    except json.JSONDecodeError as e:
        raise ValueError(f"Invalid JSON in 'serviceAccountKey': {str(e)}")

    credentials = service_account.Credentials.from_service_account_info(service_account_info)
    db = firestore.Client(credentials=credentials, project=os.getenv("FIREBASE_PROJECT_ID", "boardinghouse-af901"))

print("🔥 firestore_adapter using project:", getattr(db, "project", "custom"))




# ------------------------------
# Helpers
# ------------------------------
def _server_ts():
    # Prefer Firestore server timestamp where auditability matters
    return firestore.SERVER_TIMESTAMP


def parse_iso_datetime(value: Any) -> Optional[datetime]:
    """Parse an ISO timestamp string or datetime into timezone-aware UTC datetime."""
    if value is None:
        return None
    if isinstance(value, datetime):
        if value.tzinfo is None:
            return value.replace(tzinfo=timezone.utc)
        return value.astimezone(timezone.utc)
    if isinstance(value, str):
        raw = value.strip()
        if not raw:
            return None
        if raw.endswith("Z"):
            raw = raw[:-1] + "+00:00"
        try:
            dt = datetime.fromisoformat(raw)
        except ValueError:
            return None
        if dt.tzinfo is None:
            return dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)
    return None


# ------------------------------
# Student record functions
# ------------------------------
def get_student_record(student_id: str, university: str) -> dict:
    doc = (
        db.collection("USERS")
        .document(university)
        .collection("students")
        .document(student_id)
        .get()
    )
    if doc.exists:
        return doc.to_dict()
    # Provide stable defaults
    return {
        "payments": [],
        "used_referral_codes": [],
        "msisdn": None,
        "phone_number": None,
        "premium": False,
    }

def save_student_record(student_id: str, university: str, record: dict) -> None:
    # Ensure we keep audit-friendly timestamps
    if "updated_at" not in record:
        record["updated_at"] = datetime.utcnow().isoformat()
    (
        db.collection("USERS")
        .document(university)
        .collection("students")
        .document(student_id)
        .set(record)
    )

def append_payment(student_id: str, university: str, payment: dict) -> None:
    # Keep a summary array (optional if you move fully to subcollection)
    (
        db.collection("USERS")
        .document(university)
        .collection("students")
        .document(student_id)
        .update({"payments": firestore.ArrayUnion([payment])})
    )

def append_payment_idempotent(student_id: str, university: str, transaction_id: str, payment: dict) -> None:
    """
    Idempotent payment write:
    - Stores payment under a subcollection keyed by transaction_id.
    - Optionally mirrors to summary array for fast aggregation.
    """
    payments_ref = (
        db.collection("USERS")
        .document(university)
        .collection("students")
        .document(student_id)
        .collection("payments")
        .document(transaction_id)
    )
    snap = payments_ref.get()
    if not snap.exists:
        payment_record = {
            **payment,
            "created_at": datetime.utcnow().isoformat(),
            "created_at_server": _server_ts(),
        }
        payments_ref.set(payment_record)

    # Mirror to summary (safe even if duplicate — ArrayUnion ensures set semantics on exact object match)
    append_payment(student_id, university, payment)


def mark_code_used(student_id: str, university: str, code: str) -> None:
    (
        db.collection("USERS")
        .document(university)
        .collection("students")
        .document(student_id)
        .update({"used_referral_codes": firestore.ArrayUnion([code])})
    )


# ------------------------------
# Referral code functions
# ------------------------------
def ensure_referral_code_doc(code: str) -> None:
    """
    Ensure referral code doc exists with sane defaults to avoid update failures.
    """
    ref = db.collection("referral_codes").document(code)
    snap = ref.get()
    if not snap.exists:
        ref.set({
            "currentUses": 0,
            "usages": [],
            "created_at": datetime.utcnow().isoformat(),
            "created_at_server": _server_ts(),
        })

def increment_referral_use(code: str, used_by: str, payout_id: str, payout_status: str, payout_amount: float = 20) -> None:
    ensure_referral_code_doc(code)
    usage = {
        "usedBy": used_by,
        "usedAt": datetime.utcnow().isoformat(),
        "payoutId": payout_id,
        "payoutAmount": payout_amount,
        "payoutStatus": payout_status,
        "usedAtServer": _server_ts(),
    }
    (
        db.collection("referral_codes")
        .document(code)
        .update({
            "currentUses": firestore.Increment(1),
            "usages": firestore.ArrayUnion([usage]),
        })
    )


# ------------------------------
# Union member functions
# ------------------------------
def get_union_member_by_code(university: str, code: str):
    """
    Look up a union member by referral code in USERS/{university}/studentunion.
    Returns (union_id, union_doc) if found, otherwise (None, None).
    """
    docs = (
        db.collection("USERS")
        .document(university)
        .collection("studentunion")
        .where("referral_code", "==", code)
        .stream()
    )
    for doc in docs:
        return doc.id, doc.to_dict()
    return None, None

def log_union_payout(university: str, union_id: str, payout: dict) -> None:
    """
    Append a payout record to the union member document.
    """
    payout_record = {
        **payout,
        "logged_at": datetime.utcnow().isoformat(),
        "logged_at_server": _server_ts(),
    }
    (
        db.collection("USERS")
        .document(university)
        .collection("studentunion")
        .document(union_id)
        .update({"payouts": firestore.ArrayUnion([payout_record])})
    )


# ------------------------------
# Gateway error logs
# ------------------------------
def log_gateway_error(entry: dict) -> None:
    payload = {
        **entry,
        "ts": datetime.utcnow().isoformat(),
        "ts_server": _server_ts(),
    }
    db.collection("gateway_logs").add(payload)


# ------------------------------
# Duplicate payout guard
# ------------------------------
def has_payout_for_transaction(transaction_id: str) -> bool:
    """
    Check across all universities and union members if a transactionId
    has already been logged in payouts.
    """
    universities = db.collection("USERS").stream()
    for uni_doc in universities:
        unions = (
            db.collection("USERS")
            .document(uni_doc.id)
            .collection("studentunion")
            .stream()
        )
        for union_doc in unions:
            payouts = union_doc.to_dict().get("payouts", [])
            if any(p.get("transactionId") == transaction_id or p.get("payoutId") == transaction_id for p in payouts):
                return True
    return False


# ------------------------------
# Union notifications (simplified for dashboard)
# ------------------------------
def log_union_simple_notification(university: str, union_id: str, transaction_id: str, status: str) -> None:
    """
    Store a simplified notification for a union member.
    Only transactionId + message + timestamp are visible to the union dashboard.
    Full payout details remain logged via log_union_payout.
    """
    notif = {
        "transactionId": transaction_id,
        "message": f"Referral payout update - Status: {status}",
        "timestamp": datetime.utcnow().isoformat(),
        "timestamp_server": _server_ts(),
        "read": False,
    }
    (
        db.collection("USERS")
        .document(university)
        .collection("studentunion")
        .document(union_id)
        .collection("notifications")
        .add(notif)
    )



def log_payout_atomic(university: str, union_id: str, referral_code: str,
                      student_id: str, payout_id: str, payout_status: str,
                      payout_data: dict) -> None:
    """
    Atomically log a payout, increment referral usage, and add a notification.
    """
    @firestore.transactional
    def txn_fn(transaction):
        union_ref = db.collection("USERS").document(university).collection("studentunion").document(union_id)
        referral_ref = db.collection("referral_codes").document(referral_code)
        notif_ref = union_ref.collection("notifications").document()
        now_iso = datetime.now(timezone.utc).isoformat()

        # Union payout
        transaction.update(union_ref, {
            "payouts": firestore.ArrayUnion([{
                **payout_data,
                "loggedAt": now_iso,
                "loggedAtServer": _server_ts(),
            }])
        })

        # Referral usage
        usage = {
            "usedBy": student_id,
            "usedAt": now_iso,
            "payoutId": payout_id,
            "payoutStatus": payout_status,
            "usedAtServer": _server_ts(),
        }
        transaction.update(referral_ref, {
            "currentUses": firestore.Increment(1),
            "usages": firestore.ArrayUnion([usage]),
        })

        # Notification
        notif = {
            "transactionId": payout_id,
            "message": f"Referral payout update - Status: {payout_status}",
            "timestamp": now_iso,
            "timestampServer": _server_ts(),
            "read": False,
        }
        transaction.set(notif_ref, notif)

    txn_fn(db.transaction())


def log_collection_atomic(student_id: str, university: str, transaction_id: str,
                          amount: float, status: str, operator: str, reference: str) -> None:
    """
    Atomically log a mobile money collection into student record.
    """
    @firestore.transactional
    def txn_fn(transaction):
        student_ref = db.collection("USERS").document(university).collection("students").document(student_id)
        payment = {
            "transactionId": transaction_id,
            "amount": amount,
            "status": status,
            "operator": operator,
            "reference": reference,
            "loggedAt": datetime.now(timezone.utc).isoformat(),
            "loggedAtServer": _server_ts(),
        }
        transaction.set(student_ref, {
            "payments": firestore.ArrayUnion([payment]),
        }, merge=True)

    txn_fn(db.transaction())


# ------------------------------
# Subscription payment ledger & atomic self-serve unlock
# ------------------------------
def create_pending_payment(
    reference: str,
    lenco_id: Optional[str],
    student_id: str,
    university: str,
    amount: float,
    tier: str,
    operator: str,
    phone: str,
    duration_days: int = 30,
) -> dict:
    """Persist an initialized mobile-money payment in PAYMENTS/{reference}."""
    now_iso = datetime.now(timezone.utc).isoformat()
    record = {
        "reference": reference,
        "lenco_id": lenco_id,
        "student_id": student_id,
        "university": university,
        "amount": float(amount),
        "currency": "ZMW",
        "tier": tier,
        "operator": operator,
        "phone": phone,
        "duration_days": int(duration_days),
        "status": "PENDING",
        "unlocked": False,
        "created_at": now_iso,
        "updated_at": now_iso,
    }
    db.collection("PAYMENTS").document(reference).set(record)
    return record


def find_payment_record(
    reference: Optional[str] = None,
    lenco_id: Optional[str] = None,
) -> Optional[dict]:
    """Look up a payment record by reference first, then by lenco_id."""
    if reference:
        snap = db.collection("PAYMENTS").document(reference).get()
        if snap.exists:
            data = snap.to_dict() or {}
            data.setdefault("reference", snap.id)
            return data
    if lenco_id:
        docs = db.collection("PAYMENTS").where("lenco_id", "==", lenco_id).limit(1).stream()
        for doc in docs:
            data = doc.to_dict() or {}
            data.setdefault("reference", doc.id)
            return data
    return None


def get_latest_pending_payment_for_student(student_id: str, university: str) -> Optional[dict]:
    """Return the most recent PENDING payment for a student, if any."""
    docs = (
        db.collection("PAYMENTS")
        .where("student_id", "==", student_id)
        .where("status", "==", "PENDING")
        .stream()
    )
    candidates = []
    for doc in docs:
        data = doc.to_dict() or {}
        if data.get("university") == university:
            data.setdefault("reference", doc.id)
            candidates.append(data)
    if not candidates:
        return None
    candidates.sort(key=lambda r: r.get("created_at") or "", reverse=True)
    return candidates[0]


def _sanitize_raw_payload(raw_payload: Optional[dict]) -> Optional[dict]:
    if not isinstance(raw_payload, dict):
        return None
    allowed_keys = (
        "id",
        "reference",
        "lencoReference",
        "status",
        "amount",
        "fee",
        "currency",
        "reasonForFailure",
        "failureReason",
        "completedAt",
        "initiatedAt",
    )
    return {k: raw_payload.get(k) for k in allowed_keys if k in raw_payload}


def finalize_payment_and_unlock_atomic(
    reference: str,
    status: str,
    lenco_id: Optional[str] = None,
    raw_payload: Optional[dict] = None,
    fallback_student_id: Optional[str] = None,
    fallback_university: Optional[str] = None,
    fallback_amount: Optional[float] = None,
    fallback_operator: Optional[str] = None,
    duration_days: int = 30,
) -> Dict[str, Any]:
    """
    Atomically update PAYMENTS/{reference} and, when status == 'SUCCESS',
    unlock/extend the student's premium subscription idempotently.
    """
    norm_status = str(status or "PENDING").upper()

    @firestore.transactional
    def txn_fn(transaction):
        payment_ref = db.collection("PAYMENTS").document(reference)
        payment_snap = payment_ref.get(transaction=transaction)
        existing_payment = payment_snap.to_dict() if payment_snap.exists else {}

        student_id = existing_payment.get("student_id") or fallback_student_id
        university = existing_payment.get("university") or fallback_university
        if not student_id or not university:
            return {
                "ok": False,
                "unlocked": False,
                "already_unlocked": False,
                "status": norm_status,
                "reference": reference,
                "error": "Missing student_id or university for payment",
            }

        eff_lenco_id = lenco_id or existing_payment.get("lenco_id")
        eff_amount = existing_payment.get("amount")
        if eff_amount is None:
            eff_amount = fallback_amount if fallback_amount is not None else 0.0
        eff_operator = existing_payment.get("operator") or fallback_operator or "airtel"
        eff_tier = existing_payment.get("tier") or ("intro" if float(eff_amount) <= 15 else "renewal")
        eff_duration = int(existing_payment.get("duration_days") or duration_days)

        student_ref = (
            db.collection("USERS")
            .document(university)
            .collection("students")
            .document(student_id)
        )
        student_snap = student_ref.get(transaction=transaction)
        student_data = student_snap.to_dict() if student_snap.exists else {}

        # Idempotency guard: already unlocked on a previous poll/webhook
        if existing_payment.get("unlocked") is True and str(existing_payment.get("status", "")).upper() == "SUCCESS":
            return {
                "ok": True,
                "unlocked": True,
                "already_unlocked": True,
                "status": "SUCCESS",
                "reference": reference,
                "lenco_id": eff_lenco_id,
                "student_id": student_id,
                "university": university,
                "amount": eff_amount,
                "tier": eff_tier,
                "premium_expires_at": existing_payment.get("granted_expires_at")
                or student_data.get("premiumExpiresAt")
                or student_data.get("premium_expires_at"),
            }

        now = datetime.now(timezone.utc)
        now_iso = now.isoformat()
        payment_update: Dict[str, Any] = {
            "reference": reference,
            "student_id": student_id,
            "university": university,
            "amount": float(eff_amount),
            "currency": existing_payment.get("currency") or "ZMW",
            "tier": eff_tier,
            "operator": eff_operator,
            "duration_days": eff_duration,
            "status": norm_status,
            "updated_at": now_iso,
        }
        if not payment_snap.exists:
            payment_update["created_at"] = now_iso
            payment_update["unlocked"] = False
        if eff_lenco_id:
            payment_update["lenco_id"] = eff_lenco_id
        sanitized = _sanitize_raw_payload(raw_payload)
        if sanitized is not None:
            payment_update["raw_payload"] = sanitized

        if norm_status == "SUCCESS":
            existing_exp = parse_iso_datetime(
                student_data.get("premiumExpiresAt") or student_data.get("premium_expires_at")
            )
            base_time = existing_exp if (existing_exp and existing_exp > now) else now
            new_expiry = base_time + timedelta(days=eff_duration)
            new_expiry_iso = new_expiry.isoformat()

            payment_log_entry = {
                "transactionId": eff_lenco_id or reference,
                "reference": reference,
                "amount": float(eff_amount),
                "status": "SUCCESS",
                "operator": eff_operator,
                "tier": eff_tier,
                "loggedAt": now_iso,
            }

            transaction.set(
                student_ref,
                {
                    "premium": True,
                    "premiumActivatedAt": now_iso,
                    "premiumExpiresAt": new_expiry_iso,
                    "premium_expires_at": new_expiry_iso,
                    "intro_price_used": True,
                    "last_payment_reference": reference,
                    "updated_at": now_iso,
                    "payments": firestore.ArrayUnion([payment_log_entry]),
                },
                merge=True,
            )

            payment_update["unlocked"] = True
            payment_update["unlocked_at"] = now_iso
            payment_update["granted_expires_at"] = new_expiry_iso
            transaction.set(payment_ref, payment_update, merge=True)

            return {
                "ok": True,
                "unlocked": True,
                "already_unlocked": False,
                "status": "SUCCESS",
                "reference": reference,
                "lenco_id": eff_lenco_id,
                "student_id": student_id,
                "university": university,
                "amount": float(eff_amount),
                "tier": eff_tier,
                "premium_expires_at": new_expiry_iso,
            }

        transaction.set(payment_ref, payment_update, merge=True)
        return {
            "ok": norm_status != "FAILED",
            "unlocked": False,
            "already_unlocked": False,
            "status": norm_status,
            "reference": reference,
            "lenco_id": eff_lenco_id,
            "student_id": student_id,
            "university": university,
            "amount": float(eff_amount),
            "tier": eff_tier,
            "premium_expires_at": student_data.get("premiumExpiresAt") or student_data.get("premium_expires_at"),
        }

    return txn_fn(db.transaction())


# ------------------------------
# Landlord contact-unlock quota (Free trial + Premium monthly cap)
# ------------------------------
def _normalize_id_list(raw: Any) -> list[str]:
    if not isinstance(raw, list):
        return []
    seen = set()
    out: list[str] = []
    for item in raw:
        val = str(item or "").strip()
        if val and val not in seen:
            seen.add(val)
            out.append(val)
    return out


def _contact_device_doc_id(device_token: Optional[str]) -> Optional[str]:
    raw = str(device_token or "").strip()
    if not raw or len(raw) < 6:
        return None
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:32]


def compute_free_cooldown_state(
    student_data: Optional[Dict[str, Any]],
    device_data: Optional[Dict[str, Any]] = None,
    *,
    free_limit: int = 3,
    cooldown_hours: int = 24,
    now: Optional[datetime] = None,
) -> Dict[str, Any]:
    """Compute free-tier 24h daily cooldown state across account and device."""
    current_time = now or datetime.now(timezone.utc)
    if current_time.tzinfo is None:
        current_time = current_time.replace(tzinfo=timezone.utc)

    s_data = student_data if isinstance(student_data, dict) else {}
    d_data = device_data if isinstance(device_data, dict) else {}

    free_houses = _normalize_id_list(s_data.get("free_contact_houses"))
    device_houses = _normalize_id_list(d_data.get("unlocked_house_ids"))
    free_used = max(len(free_houses), int(s_data.get("free_contacts_used") or 0))
    free_remaining = max(0, free_limit - free_used)

    student_last = parse_iso_datetime(s_data.get("last_contact_unlocked_at"))
    device_last = parse_iso_datetime(d_data.get("last_unlocked_at"))

    student_dt = student_last if (student_last and free_used > 0) else None
    device_dt = device_last if (device_last and len(device_houses) > 0) else None

    effective_dt = None
    source = "student"
    if student_dt and device_dt:
        if device_dt > student_dt and free_used == 0:
            effective_dt = device_dt
            source = "device"
        else:
            effective_dt = max(student_dt, device_dt)
            source = "device" if (device_dt > student_dt and free_used == 0) else "student"
    elif student_dt:
        effective_dt = student_dt
        source = "student"
    elif device_dt:
        effective_dt = device_dt
        source = "device"

    cooldown_active = False
    retry_after_seconds = 0
    next_free_unlock_at: Optional[str] = None

    if free_remaining > 0 and effective_dt is not None and cooldown_hours > 0:
        next_unlock_dt = effective_dt + timedelta(hours=cooldown_hours)
        if current_time < next_unlock_dt:
            cooldown_active = True
            retry_after_seconds = max(1, int(math.ceil((next_unlock_dt - current_time).total_seconds())))
            next_free_unlock_at = next_unlock_dt.isoformat()

    return {
        "free_houses": free_houses,
        "device_houses": device_houses,
        "free_used": free_used,
        "free_remaining": free_remaining,
        "cooldown_active": cooldown_active,
        "retry_after_seconds": retry_after_seconds,
        "next_free_unlock_at": next_free_unlock_at,
        "source": source,
    }


def reveal_landlord_contact_atomic(
    *,
    student_id: str,
    university: str,
    house_id: str,
    is_premium: bool,
    free_limit: int = 3,
    cooldown_hours: int = 24,
    premium_monthly_limit: int = 15,
    device_token: Optional[str] = None,
    now: Optional[datetime] = None,
) -> Dict[str, Any]:
    """
    Atomically check and consume a landlord contact reveal quota slot.

    - Free tier: up to `free_limit` (3) unique `house_id`s lifetime per account
      (and per `device_token` when supplied), paced at max 1 new unlock per
      `cooldown_hours` (24h).
    - Active Premium tier: up to `premium_monthly_limit` unique `house_id`s
      within the current billing/calendar window.
    - Re-tapping an already-unlocked `house_id` is idempotent and never
      consumes a new slot or triggers the 24h cooldown.
    """
    student_ref = (
        db.collection("USERS")
        .document(university)
        .collection("students")
        .document(student_id)
    )
    device_key = _contact_device_doc_id(device_token)
    device_ref = db.collection("CONTACT_TRIAL_DEVICES").document(device_key) if device_key else None
    current_time = now or datetime.now(timezone.utc)
    if current_time.tzinfo is None:
        current_time = current_time.replace(tzinfo=timezone.utc)

    @firestore.transactional
    def txn_fn(transaction):
        student_snap = student_ref.get(transaction=transaction)
        student_data = (student_snap.to_dict() or {}) if student_snap.exists else {}
        device_snap = device_ref.get(transaction=transaction) if device_ref is not None else None
        device_data = (device_snap.to_dict() or {}) if (device_snap is not None and device_snap.exists) else {}

        cooldown_state = compute_free_cooldown_state(
            student_data,
            device_data,
            free_limit=free_limit,
            cooldown_hours=cooldown_hours,
            now=current_time,
        )
        free_houses = cooldown_state["free_houses"]
        device_houses = cooldown_state["device_houses"]

        expiry_dt = parse_iso_datetime(
            student_data.get("premiumExpiresAt") or student_data.get("premium_expires_at")
        )
        window_key = expiry_dt.date().isoformat() if expiry_dt else current_time.strftime("%Y-%m")

        stored_window = str(student_data.get("premium_contact_window") or "").strip()
        if stored_window == window_key:
            premium_houses = _normalize_id_list(student_data.get("premium_contact_houses"))
        else:
            premium_houses = []

        # Free trial path
        if not is_premium:
            if house_id in free_houses:
                return {
                    "allowed": True,
                    "already_unlocked": True,
                    "reason": "already_unlocked",
                    "is_premium": False,
                    "free_contacts_used": len(free_houses),
                    "free_contacts_limit": free_limit,
                    "free_contacts_remaining": max(0, free_limit - len(free_houses)),
                    "free_cooldown_active": cooldown_state["cooldown_active"],
                    "retry_after_seconds": cooldown_state["retry_after_seconds"],
                    "next_free_unlock_at": cooldown_state["next_free_unlock_at"],
                    "premium_contacts_used": len(premium_houses),
                    "premium_contacts_limit": premium_monthly_limit,
                }

            if len(free_houses) >= free_limit:
                return {
                    "allowed": False,
                    "already_unlocked": False,
                    "reason": "free_limit_reached",
                    "is_premium": False,
                    "free_contacts_used": len(free_houses),
                    "free_contacts_limit": free_limit,
                    "free_contacts_remaining": 0,
                    "free_cooldown_active": False,
                    "retry_after_seconds": 0,
                    "next_free_unlock_at": None,
                    "premium_contacts_used": len(premium_houses),
                    "premium_contacts_limit": premium_monthly_limit,
                }

            if device_ref is not None and len(device_houses) >= free_limit and house_id not in device_houses:
                return {
                    "allowed": False,
                    "already_unlocked": False,
                    "reason": "device_free_limit_reached",
                    "is_premium": False,
                    "free_contacts_used": len(free_houses),
                    "free_contacts_limit": free_limit,
                    "free_contacts_remaining": 0,
                    "free_cooldown_active": False,
                    "retry_after_seconds": 0,
                    "next_free_unlock_at": None,
                    "premium_contacts_used": len(premium_houses),
                    "premium_contacts_limit": premium_monthly_limit,
                }

            if cooldown_state["cooldown_active"]:
                block_reason = "device_daily_cooldown" if cooldown_state["source"] == "device" else "daily_cooldown"
                return {
                    "allowed": False,
                    "already_unlocked": False,
                    "reason": block_reason,
                    "is_premium": False,
                    "free_contacts_used": len(free_houses),
                    "free_contacts_limit": free_limit,
                    "free_contacts_remaining": max(0, free_limit - len(free_houses)),
                    "free_cooldown_active": True,
                    "retry_after_seconds": cooldown_state["retry_after_seconds"],
                    "next_free_unlock_at": cooldown_state["next_free_unlock_at"],
                    "premium_contacts_used": len(premium_houses),
                    "premium_contacts_limit": premium_monthly_limit,
                }

            now_iso = current_time.isoformat()
            updated_free = free_houses + [house_id]
            remaining_after = max(0, free_limit - len(updated_free))
            next_unlock_iso = (
                (current_time + timedelta(hours=cooldown_hours)).isoformat()
                if remaining_after > 0 and cooldown_hours > 0
                else None
            )
            transaction.set(
                student_ref,
                {
                    "free_contact_houses": updated_free,
                    "free_contacts_used": len(updated_free),
                    "last_contact_unlocked_at": now_iso,
                    "updated_at": now_iso,
                },
                merge=True,
            )
            if device_ref is not None:
                updated_device_houses = device_houses if house_id in device_houses else device_houses + [house_id]
                transaction.set(
                    device_ref,
                    {
                        "unlocked_house_ids": updated_device_houses,
                        "last_unlocked_at": now_iso,
                        "last_student_id": student_id,
                        "last_university": university,
                        "updated_at": now_iso,
                    },
                    merge=True,
                )

            return {
                "allowed": True,
                "already_unlocked": False,
                "reason": "free_trial_unlocked",
                "is_premium": False,
                "free_contacts_used": len(updated_free),
                "free_contacts_limit": free_limit,
                "free_contacts_remaining": remaining_after,
                "free_cooldown_active": remaining_after > 0 and cooldown_hours > 0,
                "retry_after_seconds": cooldown_hours * 3600 if (remaining_after > 0 and cooldown_hours > 0) else 0,
                "next_free_unlock_at": next_unlock_iso,
                "premium_contacts_used": len(premium_houses),
                "premium_contacts_limit": premium_monthly_limit,
            }

        # Active Premium path (idempotent across free + current window)
        if house_id in premium_houses or house_id in free_houses:
            return {
                "allowed": True,
                "already_unlocked": True,
                "reason": "already_unlocked",
                "is_premium": True,
                "free_contacts_used": len(free_houses),
                "free_contacts_limit": free_limit,
                "free_contacts_remaining": max(0, free_limit - len(free_houses)),
                "free_cooldown_active": False,
                "retry_after_seconds": 0,
                "next_free_unlock_at": None,
                "premium_contacts_used": len(premium_houses),
                "premium_contacts_limit": premium_monthly_limit,
            }

        if len(premium_houses) >= premium_monthly_limit:
            return {
                "allowed": False,
                "already_unlocked": False,
                "reason": "premium_limit_reached",
                "is_premium": True,
                "free_contacts_used": len(free_houses),
                "free_contacts_limit": free_limit,
                "free_contacts_remaining": max(0, free_limit - len(free_houses)),
                "free_cooldown_active": False,
                "retry_after_seconds": 0,
                "next_free_unlock_at": None,
                "premium_contacts_used": len(premium_houses),
                "premium_contacts_limit": premium_monthly_limit,
            }

        now_iso = current_time.isoformat()
        updated_premium = premium_houses + [house_id]
        transaction.set(
            student_ref,
            {
                "premium_contact_window": window_key,
                "premium_contact_houses": updated_premium,
                "last_contact_unlocked_at": now_iso,
                "updated_at": now_iso,
            },
            merge=True,
        )
        return {
            "allowed": True,
            "already_unlocked": False,
            "reason": "premium_unlocked",
            "is_premium": True,
            "free_contacts_used": len(free_houses),
            "free_contacts_limit": free_limit,
            "free_contacts_remaining": max(0, free_limit - len(free_houses)),
            "free_cooldown_active": False,
            "retry_after_seconds": 0,
            "next_free_unlock_at": None,
            "premium_contacts_used": len(updated_premium),
            "premium_contacts_limit": premium_monthly_limit,
        }

    return txn_fn(db.transaction())


# ------------------------------
# Live Availability Scouts (post-call reports for Admin review)
# ------------------------------
def save_availability_report(
    *,
    house_id: str,
    house_data: Dict[str, Any],
    student_id: str,
    student_university: str,
    status: str,
    note: Optional[str] = None,
    now: Optional[datetime] = None,
) -> Dict[str, Any]:
    """
    Record or update a student's post-call availability report for Admin review.
    Keyed by `{house_id}__{student_id}` so each student holds one active vote per house.
    """
    current_time = now or datetime.now(timezone.utc)
    if current_time.tzinfo is None:
        current_time = current_time.replace(tzinfo=timezone.utc)
    now_iso = current_time.isoformat()

    report_id = f"{house_id}__{student_id}"
    report_ref = db.collection("AVAILABILITY_REPORTS").document(report_id)
    existing_snap = report_ref.get()
    existing_data = (existing_snap.to_dict() or {}) if existing_snap.exists else {}
    created_at = existing_data.get("created_at") or now_iso

    payload = {
        "id": report_id,
        "house_id": house_id,
        "house_name": str(house_data.get("name") or house_id),
        "house_location": str(house_data.get("location") or ""),
        "landlord_phone": str(house_data.get("phone_number") or house_data.get("phoneNumber") or ""),
        "universities": list(house_data.get("universities") or []),
        "student_id": student_id,
        "student_university": student_university,
        "status": status,
        "note": (note or "").strip()[:280] or None,
        "resolution_status": "open",
        "created_at": created_at,
        "updated_at": now_iso,
    }
    report_ref.set(payload, merge=True)
    return payload


def list_availability_reports_grouped(
    *,
    include_resolved: bool = False,
) -> list[Dict[str, Any]]:
    """
    Aggregate student availability scout reports by boarding house for Admin review.
    Houses with >= 2 'full' reports are flagged as priority, while single reports remain
    visible so Admin can review and call the landlord before updating availability.
    """
    docs = list(db.collection("AVAILABILITY_REPORTS").stream())
    grouped: Dict[str, Dict[str, Any]] = {}

    for doc in docs:
        raw = doc.to_dict() or {}
        res_status = str(raw.get("resolution_status") or "open").strip().lower()
        if not include_resolved and res_status != "open":
            continue

        hid = str(raw.get("house_id") or "").strip()
        if not hid:
            continue

        entry = grouped.get(hid)
        if entry is None:
            entry = {
                "house_id": hid,
                "house_name": raw.get("house_name") or hid,
                "house_location": raw.get("house_location") or "",
                "landlord_phone": raw.get("landlord_phone") or "",
                "universities": list(raw.get("universities") or []),
                "full_count": 0,
                "available_count": 0,
                "no_answer_count": 0,
                "total_reports": 0,
                "open_reports": 0,
                "latest_reported_at": "",
                "reports": [],
            }
            grouped[hid] = entry

        status_val = str(raw.get("status") or "").strip().lower()
        if status_val == "full":
            entry["full_count"] += 1
        elif status_val == "available":
            entry["available_count"] += 1
        elif status_val == "no_answer":
            entry["no_answer_count"] += 1

        entry["total_reports"] += 1
        if res_status == "open":
            entry["open_reports"] += 1

        ts = str(raw.get("updated_at") or raw.get("created_at") or "")
        if ts > entry["latest_reported_at"]:
            entry["latest_reported_at"] = ts

        entry["reports"].append({
            "report_id": doc.id,
            "student_id": raw.get("student_id"),
            "student_university": raw.get("student_university"),
            "status": status_val,
            "note": raw.get("note"),
            "resolution_status": res_status,
            "updated_at": ts,
        })

    # Enrich with live house details (fresh phone number & current open room count)
    room_fields = (
        "singleroom",
        "sharedroom_2",
        "sharedroom_3",
        "sharedroom_4",
        "sharedroom_5",
        "sharedroom_6",
        "sharedroom_12",
        "apartment",
    )
    out: list[Dict[str, Any]] = []
    for hid, item in grouped.items():
        house_snap = db.collection("BOARDINGHOUSES").document(hid).get()
        if house_snap.exists:
            hdata = house_snap.to_dict() or {}
            item["house_name"] = hdata.get("name") or item["house_name"]
            item["house_location"] = hdata.get("location") or item["house_location"]
            item["landlord_phone"] = hdata.get("phone_number") or hdata.get("phoneNumber") or item["landlord_phone"]
            item["universities"] = list(hdata.get("universities") or item["universities"])
            open_rooms = [
                f for f in room_fields
                if str(hdata.get(f) or "").strip().lower() == "available"
            ]
            item["open_room_fields"] = open_rooms
            item["has_open_rooms"] = len(open_rooms) > 0
        else:
            item["open_room_fields"] = []
            item["has_open_rooms"] = False

        if item["full_count"] >= 2:
            item["severity"] = "priority"
        elif item["full_count"] == 1:
            item["severity"] = "watch"
        else:
            item["severity"] = "info"

        item["reports"].sort(key=lambda r: r.get("updated_at") or "", reverse=True)
        out.append(item)

    out.sort(
        key=lambda x: (
            1 if x["full_count"] >= 2 else 0,
            x["full_count"],
            x["total_reports"],
            x["latest_reported_at"],
        ),
        reverse=True,
    )
    return out


def resolve_house_availability_reports(
    *,
    house_id: str,
    action: str,
    admin_id: str,
    now: Optional[datetime] = None,
) -> int:
    """Mark all open scout reports for `house_id` as resolved after admin review."""
    current_time = now or datetime.now(timezone.utc)
    if current_time.tzinfo is None:
        current_time = current_time.replace(tzinfo=timezone.utc)
    now_iso = current_time.isoformat()

    docs = list(db.collection("AVAILABILITY_REPORTS").where("house_id", "==", house_id).stream())
    resolved_count = 0
    for doc in docs:
        raw = doc.to_dict() or {}
        if str(raw.get("resolution_status") or "open").strip().lower() != "open":
            continue
        doc_ref = db.collection("AVAILABILITY_REPORTS").document(doc.id)
        doc_ref.set(
            {
                "resolution_status": action,
                "resolved_at": now_iso,
                "resolved_by": admin_id,
                "updated_at": now_iso,
            },
            merge=True,
        )
        resolved_count += 1
    return resolved_count
