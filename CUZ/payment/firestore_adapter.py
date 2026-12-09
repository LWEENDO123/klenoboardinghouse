from datetime import datetime, timedelta, timezone
from typing import Optional, Dict, Any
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
