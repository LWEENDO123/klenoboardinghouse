# file: C:\Users\lweendo\project\baodinghouse\CUZ\payment\lenco_gateway.py
"""
Lenco gateway (production-ready, async).
- Uses the account info you supplied (hard-coded as requested).
- Low-level functions:
    initialize_collection, get_collection_status,
    initialize_transfer, get_transfer_status
- High-level helpers: collect_payment, payout
- Webhook signature verification helper: verify_lenco_signature
- Exposes a FastAPI router for manual testing: POST /payments/collect
Notes:
- This implementation uses x-api-key header (Lenco expects API key header).
- Idempotency header is provided for init calls.
- Provider auto-detection is implemented via prefix map; falls back to 'airtel'.
"""
from CUZ.payment.firestore_adapter import (
    log_collection_atomic,
    log_payout_atomic,
    get_student_record,
    create_pending_payment,
    find_payment_record,
    get_latest_pending_payment_for_student,
    finalize_payment_and_unlock_atomic,
)
from datetime import datetime, timezone
from google.cloud import firestore
from CUZ.core.firebase import db
from CUZ.core.security import get_student_or_admin
import json
import re
import uuid
import logging
import asyncio
import hmac
import hashlib
from typing import Dict, Any, Optional, Tuple

import httpx
from fastapi import HTTPException, APIRouter, Depends
from pydantic import BaseModel
import os


router = APIRouter(prefix="/payments", tags=["payments"])


# ----------------------
# Logging
# ----------------------
logger = logging.getLogger("payment.lenco_v2")
if not logger.handlers:
    h = logging.StreamHandler()
    h.setFormatter(logging.Formatter("%(asctime)s [%(levelname)s] %(message)s"))
    logger.addHandler(h)
logger.setLevel(logging.INFO)

# ----------------------
# Hard-coded config (as requested)
# Replace these in future with env vars / secrets manager.
# ----------------------
# CUZ/payment/lenco_config.py



# ==============================
# Lenco API Settings
# ==============================

LENCO_API_KEY = os.getenv("LENCO_API_KEY")  # secret (dashboard)
LENCO_PUBLIC_API_KEY = os.getenv("LENCO_PUBLIC_API_KEY")  # public key
LENCO_WEBHOOK_SIGNATURE_KEY = os.getenv("LENCO_WEBHOOK_SIGNATURE_KEY")  # webhook signature key (hex)

# Base URL from your dashboard (includes /access/v2)
LENCO_BASE_URL = os.getenv("LENCO_BASE_URL", "https://api.lenco.co/access/v2")


# timeouts
TIMEOUT = 30

# Default request headers. We include x-api-key (primary) and Authorization Bearer for compatibility.
DEFAULT_HEADERS = {
    "Content-Type": "application/json",
}
if LENCO_API_KEY:
    DEFAULT_HEADERS.update({
        "x-api-key": LENCO_API_KEY,
        "Authorization": f"Bearer {LENCO_API_KEY}",
    })

_client = httpx.AsyncClient(base_url=LENCO_BASE_URL, headers=DEFAULT_HEADERS, timeout=TIMEOUT)

# Allowed providers
ALLOWED_PROVIDERS = {"airtel", "mtn", "zamtel"}

# Format passed to Lenco API (`260` -> 26097XXXXXXX, `local` -> 097XXXXXXX, `e164` -> +26097XXXXXXX)
LENCO_PHONE_FORMAT = os.getenv("LENCO_PHONE_FORMAT", "260").lower()

# Complete Zambian mobile money prefixes
_ZM_PREFIX_TO_OPERATOR = {
    "097": "airtel",
    "077": "airtel",
    "096": "mtn",
    "076": "mtn",
    "095": "zamtel",
    "075": "zamtel",
}


def _extract_zm_local9(msisdn: str) -> str:
    """
    Extract the 9-digit Zambian subscriber number from local, 260..., or +260... formats.
    Raises ValueError if the phone number is not a valid 9-digit Zambian mobile number.
    """
    digits = re.sub(r"\D", "", str(msisdn or ""))
    if digits.startswith("260") and len(digits) == 12:
        local9 = digits[3:]
    elif digits.startswith("0") and len(digits) == 10:
        local9 = digits[1:]
    elif len(digits) == 9:
        local9 = digits
    else:
        raise ValueError("Invalid Zambian mobile number. Expected 09X/07X or +2609X/2607X format.")

    if not local9 or local9[0] not in {"9", "7", "5"}:
        raise ValueError("Invalid Zambian mobile number prefix.")
    return local9


def _detect_provider_from_msisdn(msisdn: str) -> Optional[str]:
    """
    Detect Zambian mobile money operator ('airtel', 'mtn', 'zamtel') from MSISDN.
    Returns None if the number is invalid or the prefix is unrecognized.
    """
    try:
        local9 = _extract_zm_local9(msisdn)
    except ValueError:
        return None
    prefix3 = "0" + local9[:2]
    return _ZM_PREFIX_TO_OPERATOR.get(prefix3)


def _normalize_msisdn(msisdn: str) -> str:
    """Normalize a Zambian phone number to +260XXXXXXXXX display format."""
    if not msisdn:
        return msisdn
    try:
        return f"+260{_extract_zm_local9(msisdn)}"
    except ValueError:
        s = msisdn.strip()
        if s.startswith("+"):
            return s
        if s.startswith("260"):
            return f"+{s}"
        if s.startswith("0"):
            return f"+260{s[1:]}"
        return f"+260{s}"


def _normalize_msisdn_for_lenco(msisdn: str) -> str:
    """Normalize a Zambian phone number into the format expected by Lenco v2."""
    local9 = _extract_zm_local9(msisdn)
    if LENCO_PHONE_FORMAT == "local":
        return f"0{local9}"
    if LENCO_PHONE_FORMAT == "e164":
        return f"+260{local9}"
    return f"260{local9}"


def _lenco_headers(idempotency_key: Optional[str] = None) -> Dict[str, str]:
    headers = {"Content-Type": "application/json"}
    if LENCO_API_KEY:
        headers["x-api-key"] = LENCO_API_KEY
        headers["Authorization"] = f"Bearer {LENCO_API_KEY}"
    if idempotency_key:
        headers["Idempotency-Key"] = idempotency_key
    return headers


def _classify_lenco_status(raw_status: Optional[str]) -> str:
    """Normalize Lenco transaction statuses into SUCCESS, FAILED, or PENDING."""
    state = str(raw_status or "").strip().upper()
    if state in {"SUCCESSFUL", "COMPLETED", "SUCCESS", "PAID"}:
        return "SUCCESS"
    if state in {"FAILED", "DECLINED", "ERROR", "CANCELLED", "EXPIRED"}:
        return "FAILED"
    return "PENDING"


# ----------------------
# Utilities
# ----------------------
def _idempotency_key(prefix: str = "kleno") -> str:
    return f"{prefix}-{uuid.uuid4().hex}"

def _safe_json(resp: httpx.Response) -> Any:
    """Return parsed json or text if JSON fails."""
    try:
        return resp.json()
    except Exception:
        return resp.text


# ----------------------
# Webhook signature verification
# ----------------------
def verify_lenco_signature(signature_header: Optional[str], payload_bytes: bytes) -> bool:
    """
    Verify Lenco webhook signature.
    Supports:
      1. Lenco v2 standard: HMAC-SHA512(sha256(LENCO_API_KEY).hexdigest(), raw_body)
      2. Explicit LENCO_WEBHOOK_SIGNATURE_KEY / WEBHOOK_SIGNING_SECRET (HMAC-SHA512 & HMAC-SHA256)
    """
    if not signature_header:
        logger.debug("[Lenco Signature] No signature header provided")
        return False

    header = signature_header.strip()
    if "=" in header and header.split("=", 1)[0].lower() in {"sha256", "sha512", "sha1"}:
        header_val = header.split("=", 1)[1].strip()
    else:
        header_val = header

    candidates = []

    # 1. Lenco API v2 documented signing method
    if LENCO_API_KEY:
        webhook_hash_key = hashlib.sha256(LENCO_API_KEY.encode("utf-8")).hexdigest()
        candidates.append(
            hmac.new(webhook_hash_key.encode("utf-8"), payload_bytes, hashlib.sha512).hexdigest()
        )

    # 2. Explicit webhook secret fallback (if configured in env)
    for raw_secret in (
        LENCO_WEBHOOK_SIGNATURE_KEY,
        os.getenv("WEBHOOK_SIGNING_SECRET"),
    ):
        if not raw_secret:
            continue
        candidates.append(
            hmac.new(raw_secret.encode("utf-8"), payload_bytes, hashlib.sha512).hexdigest()
        )
        candidates.append(
            hmac.new(raw_secret.encode("utf-8"), payload_bytes, hashlib.sha256).hexdigest()
        )
        try:
            hex_bytes = bytes.fromhex(raw_secret)
            candidates.append(hmac.new(hex_bytes, payload_bytes, hashlib.sha256).hexdigest())
        except Exception:
            pass

    if not candidates:
        logger.warning("[Lenco Signature] No LENCO_API_KEY or webhook secret configured")
        return False

    header_lower = header_val.lower()
    valid = any(hmac.compare_digest(c.lower(), header_lower) for c in candidates)
    if not valid:
        logger.warning("[Lenco Signature] signature mismatch")
    return valid

# ----------------------
# Low-level Lenco v2 functions (async)
# ----------------------
async def initialize_collection(
    amount: str,
    currency: str,
    provider: str,
    phone_number: str,
    reference: str,
    narration: Optional[str] = None,
    metadata: Optional[Dict[str, Any]] = None,
    idempotency_key: Optional[str] = None,
) -> Dict[str, Any]:

    """
    POST /collections/mobile-money
    - amount: string or numeric value
    - provider: airtel, mtn, zamtel
    - phone: MSISDN in +260 format
    - country: 'zm'
    - bearer: who bears the cost ('merchant' or 'customer')
    """
    prov = (provider or "airtel").lower()
    if prov not in ALLOWED_PROVIDERS:
        raise HTTPException(status_code=400, detail=f"Unsupported provider '{prov}'")

    if idempotency_key is None:
        idempotency_key = _idempotency_key("collection")

    try:
        lenco_phone = _normalize_msisdn_for_lenco(phone_number)
    except ValueError:
        lenco_phone = phone_number

    payload = {
        "operator": prov,
        "bearer": "merchant",   # default: merchant pays fees
        "phone": lenco_phone,
        "amount": str(amount),
        "currency": currency or "ZMW",
        "country": "zm",
        "reference": reference,
    }
    if narration:
        payload["narration"] = narration
    if metadata:
        payload["metadata"] = metadata

    logger.info("[Lenco] initialize_collection reference=%s provider=%s amount=%s", reference, prov, amount)

    headers = _lenco_headers(idempotency_key)
    try:
        resp = await _client.post("/collections/mobile-money", json=payload, headers=headers)
    except httpx.RequestError as e:
        logger.exception("[Lenco] request error initialize_collection")
        raise HTTPException(status_code=503, detail=f"Lenco request error: {str(e)}")

    body = _safe_json(resp)
    if resp.status_code >= 400:
        logger.error("[Lenco] initialize_collection error %s %s", resp.status_code, body)
        raise HTTPException(status_code=resp.status_code, detail=body)

    return body


async def get_collection_status(collection_id: str) -> Dict[str, Any]:
    """
    GET /collections/{id}
    """
    logger.debug("[Lenco] get_collection_status id=%s", collection_id)
    headers = _lenco_headers()
    try:
        resp = await _client.get(f"/collections/{collection_id}", headers=headers)
    except httpx.RequestError as e:
        logger.exception("[Lenco] request error get_collection_status")
        raise HTTPException(status_code=503, detail=f"Lenco request error: {str(e)}")

    body = _safe_json(resp)
    if resp.status_code >= 400:
        logger.error("[Lenco] get_collection_status error %s %s", resp.status_code, body)
        raise HTTPException(status_code=resp.status_code, detail=body)

    return body


async def get_collection_status_by_reference(reference: str) -> Dict[str, Any]:
    """
    GET /collections/status/{reference}
    """
    logger.debug("[Lenco] get_collection_status_by_reference ref=%s", reference)
    headers = _lenco_headers()
    try:
        resp = await _client.get(f"/collections/status/{reference}", headers=headers)
    except httpx.RequestError as e:
        logger.exception("[Lenco] request error get_collection_status_by_reference")
        raise HTTPException(status_code=503, detail=f"Lenco request error: {str(e)}")

    body = _safe_json(resp)
    if resp.status_code >= 400:
        logger.error("[Lenco] get_collection_status_by_reference error %s %s", resp.status_code, body)
        raise HTTPException(status_code=resp.status_code, detail=body)

    return body


async def initialize_transfer(
    amount: str,
    currency: str,
    provider: str,
    phone_number: str,
    reference: str,
    narration: Optional[str] = None,
    idempotency_key: Optional[str] = None,
) -> Dict[str, Any]:
    """
    POST /transfers
    """
    prov = (provider or "airtel").lower()
    if prov not in ALLOWED_PROVIDERS:
        raise HTTPException(status_code=400, detail=f"Unsupported provider '{prov}'")

    if idempotency_key is None:
        idempotency_key = _idempotency_key("transfer")

    payload = {
        "amount": str(amount),
        "currency": currency,
        "provider": prov,
        "phone_number": phone_number,
        "reference": reference,
    }
    if narration:
        payload["narration"] = narration

    logger.info("[Lenco] initialize_transfer reference=%s provider=%s amount=%s", reference, prov, amount)
    headers = _lenco_headers(idempotency_key)
    try:
        resp = await _client.post("/transfers", json=payload, headers=headers)
    except httpx.RequestError as e:
        logger.exception("[Lenco] request error initialize_transfer")
        raise HTTPException(status_code=503, detail=f"Lenco request error: {str(e)}")

    if resp.status_code >= 400:
        body = _safe_json(resp)
        logger.error("[Lenco] initialize_transfer error %s %s", resp.status_code, body)
        raise HTTPException(status_code=resp.status_code, detail=body)

    return _safe_json(resp)

async def get_transfer_status(transfer_id: str) -> Dict[str, Any]:
    """
    GET /transfers/{id}
    """
    logger.debug("[Lenco] get_transfer_status id=%s", transfer_id)
    headers = _lenco_headers()
    try:
        resp = await _client.get(f"/transfers/{transfer_id}", headers=headers)
    except httpx.RequestError as e:
        logger.exception("[Lenco] request error get_transfer_status")
        raise HTTPException(status_code=503, detail=f"Lenco request error: {str(e)}")

    if resp.status_code >= 400:
        body = _safe_json(resp)
        logger.error("[Lenco] get_transfer_status error %s %s", resp.status_code, body)
        raise HTTPException(status_code=resp.status_code, detail=body)

    return _safe_json(resp)

# ----------------------
# High-level wrappers (preserve your existing logic)
# ----------------------
async def collect_payment(student_id: str, university: str, msisdn: str,
                          amount: float, provider: Optional[str] = None,
                          poll: bool = True, poll_timeout_seconds: int = 30,
                          poll_interval_seconds: float = 2.0) -> Dict[str, Any]:
    """
    High-level convenience to create a collection and optionally poll until final status.
    If provider is None, we attempt to auto-detect from msisdn.
    """
    prov = provider or _detect_provider_from_msisdn(msisdn)
    if prov not in ALLOWED_PROVIDERS:
        prov = "airtel"

    reference = f"student-{student_id}-{uuid.uuid4().hex[:12]}"

    init = await initialize_collection(
        amount=str(amount),
        currency="ZMW",
        provider=prov,
        phone_number=msisdn,
        reference=reference,
        narration="KLENO premium subscription",
        metadata={"student_id": student_id, "university": university},
        idempotency_key=None
    )

    # parse lenco internal id robustly
    lenco_id = None
    if isinstance(init, dict):
        data = init.get("data")
        if isinstance(data, dict):
            lenco_id = data.get("id")
        lenco_id = lenco_id or init.get("id")

    result = {"reference": reference, "initialize": init, "lenco_id": lenco_id}

    elapsed = 0.0
    while poll and elapsed < poll_timeout_seconds and lenco_id:
        try:
            status_resp = await get_collection_status(lenco_id)
        except Exception as e:
            logger.debug("[Lenco Poll] get_collection_status error: %s", e)
            result["latest_status"] = {"error": str(e)}
            await asyncio.sleep(poll_interval_seconds)
            elapsed += poll_interval_seconds
            continue

        st = status_resp.get("data") if isinstance(status_resp, dict) else status_resp
        result["latest_status"] = st
        state = None
        if isinstance(st, dict):
            state = st.get("status") or st.get("state") or st.get("payment_status")

        if state and str(state).upper() in {"SUCCESSFUL", "COMPLETED", "SUCCESS", "PAID"}:
            result["final_status"] = st
            return result
        if state and str(state).upper() in {"FAILED", "DECLINED", "ERROR"}:
            result["final_status"] = st
            return result

        await asyncio.sleep(poll_interval_seconds)
        elapsed += poll_interval_seconds

    return result

async def payout(union_id: str, university: str, msisdn: str, amount: float,
                 provider: Optional[str] = None,
                 poll: bool = True, poll_timeout_seconds: int = 30,
                 poll_interval_seconds: float = 2.0) -> Dict[str, Any]:
    """
    High-level transfer / payout helper. Auto-detects provider if not supplied.
    """
    prov = provider or _detect_provider_from_msisdn(msisdn)
    if prov not in ALLOWED_PROVIDERS:
        prov = "airtel"

    reference = f"payout-{union_id}-{uuid.uuid4().hex[:12]}"

    init = await initialize_transfer(
        amount=str(amount),
        currency="ZMW",
        provider=prov,
        phone_number=msisdn,
        reference=reference,
        narration="KLENO referral payout",
        idempotency_key=None,
    )

    transfer_id = None
    if isinstance(init, dict):
        data = init.get("data")
        if isinstance(data, dict):
            transfer_id = data.get("id")
        transfer_id = transfer_id or init.get("id")

    result = {"reference": reference, "initialize": init, "lenco_id": transfer_id}
    elapsed = 0.0
    while poll and elapsed < poll_timeout_seconds and transfer_id:
        try:
            status_resp = await get_transfer_status(transfer_id)
        except Exception as e:
            logger.debug("[Lenco Poll] get_transfer_status error: %s", e)
            result["latest_status"] = {"error": str(e)}
            await asyncio.sleep(poll_interval_seconds)
            elapsed += poll_interval_seconds
            continue

        st = status_resp.get("data") if isinstance(status_resp, dict) else status_resp
        result["latest_status"] = st
        state = None
        if isinstance(st, dict):
            state = st.get("status") or st.get("state") or st.get("transfer_status")

        if state and str(state).upper() in {"SUCCESSFUL", "COMPLETED", "SUCCESS"}:
            result["final_status"] = st
            return result
        if state and str(state).upper() in {"FAILED", "DECLINED", "ERROR"}:
            result["final_status"] = st
            return result

        await asyncio.sleep(poll_interval_seconds)
        elapsed += poll_interval_seconds

    return result

# ----------------------
# Compatibility exports (names expected by orchestrator)
# ----------------------
initialize_collection = initialize_collection
get_collection_status = get_collection_status
initialize_transfer = initialize_transfer
get_transfer_status = get_transfer_status
# ----------------------
# ----------------------
# Mobile Money Collection (low-level helper)
# ----------------------
async def initialize_mobile_money_collection(
    payload: Dict[str, Any],
    idempotency_key: Optional[str] = None,
) -> Dict[str, Any]:
    """
    POST /collections/mobile-money
    Expects full payload dict with:
      - operator: airtel, mtn, zamtel
      - bearer: who bears the cost ('merchant' or 'customer')
      - phone: MSISDN in Lenco format (default 260XXXXXXXXX)
      - amount: numeric value
      - currency: e.g. 'ZMW'
      - country: e.g. 'zm'
      - reference: unique external reference
    """
    if idempotency_key is None:
        idempotency_key = _idempotency_key("mobile-money")

    logger.info(f"[Lenco] initialize_mobile_money_collection payload={json.dumps(payload)}")

    headers = _lenco_headers(idempotency_key)

    try:
        resp = await _client.post("/collections/mobile-money", json=payload, headers=headers)
    except httpx.RequestError as e:
        logger.exception("[Lenco] request error initialize_mobile_money_collection")
        raise HTTPException(status_code=503, detail=f"Lenco request error: {str(e)}")

    body = _safe_json(resp)
    logger.info(f"[Lenco] response status={resp.status_code} body={body}")

    if resp.status_code >= 400:
        logger.error("[Lenco] initialize_mobile_money_collection error %s %s", resp.status_code, body)
        raise HTTPException(status_code=resp.status_code, detail=body)

    return body


# ----------------------
# FastAPI Router
# ----------------------
class CollectRequest(BaseModel):
    student_id: str
    university: str
    msisdn: str
    amount: float
    provider: Optional[str] = None
    poll_timeout_seconds: Optional[int] = 30
    poll_interval_seconds: Optional[float] = 2.0


class PayoutRequest(BaseModel):
    university: str
    union_id: str
    student_id: str
    msisdn: str
    referral_code: str
    amount: float = 20.0
    provider: Optional[str] = None
    poll_timeout_seconds: Optional[int] = 30
    poll_interval_seconds: Optional[float] = 2.0


class MobileMoneyRequest(BaseModel):
    student_id: str
    university: str
    operator: Optional[str] = "auto"
    bearer: Optional[str] = "merchant"
    phone: str
    amount: Optional[float] = None  # Ignored: authoritative price is computed server-side (K15 intro -> K30 renewal)
    country: str = "zm"
    poll_timeout_seconds: Optional[int] = 45
    poll_interval_seconds: Optional[float] = 3.0


# ----------------------
# Payout endpoint
# ----------------------
@router.post("/payout")
async def route_payout(req: PayoutRequest):
    """
    Initiate a payout (disbursement) via mobile money.
    Flow:
      1. Create transfer recipient (mobile money)
      2. Initialize transfer to that recipient
      3. Poll until final status
      4. Log payout + referral usage + notification atomically in Firestore
    """
    try:
        lenco_phone = _normalize_msisdn_for_lenco(req.msisdn)
        prov = req.provider.lower() if req.provider else (_detect_provider_from_msisdn(req.msisdn) or "airtel")
        if prov not in ALLOWED_PROVIDERS:
            raise HTTPException(status_code=400, detail=f"Unsupported provider '{prov}'")

        # Step 1: create recipient
        recipient_payload = {
            "operator": prov,
            "phone": lenco_phone,
            "country": "zm"
        }
        recipient_resp = await _client.post(
            "/transfer-recipients/mobile-money",
            json=recipient_payload,
            headers=_lenco_headers()
        )
        recipient_body = _safe_json(recipient_resp)
        if recipient_resp.status_code >= 400:
            raise HTTPException(status_code=recipient_resp.status_code, detail=recipient_body)

        recipient_id = recipient_body.get("data", {}).get("id")
        if not recipient_id:
            raise HTTPException(status_code=500, detail="Failed to create transfer recipient")

        # Step 2: initialize transfer
        reference = f"payout-{req.union_id}-{uuid.uuid4().hex[:12]}"
        transfer_payload = {
            "amount": str(req.amount),
            "currency": "ZMW",
            "recipient": recipient_id,
            "reference": reference,
            "narration": "KLENO referral payout"
        }
        transfer_resp = await _client.post(
            "/transfers",
            json=transfer_payload,
            headers=_lenco_headers()
        )
        transfer_body = _safe_json(transfer_resp)
        if transfer_resp.status_code >= 400:
            raise HTTPException(status_code=transfer_resp.status_code, detail=transfer_body)

        transfer_id = transfer_body.get("data", {}).get("id") or transfer_body.get("id")
        result = {"reference": reference, "initialize": transfer_body, "lenco_id": transfer_id}

        # Step 3: poll until final status
        elapsed = 0.0
        poll_timeout_seconds = req.poll_timeout_seconds or 30
        poll_interval_seconds = req.poll_interval_seconds or 2.0

        final_status = {}
        while elapsed < poll_timeout_seconds and transfer_id:
            try:
                status_resp = await get_transfer_status(transfer_id)
                st = status_resp.get("data") if isinstance(status_resp, dict) else status_resp
                final_status = st or {}
                state = final_status.get("status") or final_status.get("state") or final_status.get("transfer_status")
                if state and str(state).upper() in {"SUCCESSFUL", "COMPLETED", "SUCCESS", "FAILED", "DECLINED", "ERROR"}:
                    break
            except Exception as e:
                result["latest_status"] = {"error": str(e)}
            await asyncio.sleep(poll_interval_seconds)
            elapsed += poll_interval_seconds

        # Step 4: atomic Firestore logging
        payout_data = {
            "reference": reference,
            "initializeResponse": transfer_body,
            "finalStatus": final_status
        }
        log_payout_atomic(
            req.university,
            req.union_id,
            req.referral_code,
            req.student_id,
            transfer_id,
            final_status.get("status", "PENDING"),
            payout_data
        )

        return {
            "status": final_status.get("status") in {"SUCCESSFUL", "COMPLETED", "SUCCESS"},
            "message": f"Payout {final_status.get('status', 'PENDING')}",
            "data": result
        }

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"[Payout] Error: {str(e)}")
        raise HTTPException(status_code=500, detail=f"Payout failed: {str(e)}")


def _assert_student_payment_access(current_user: dict, student_id: str, university: str) -> None:
    if current_user.get("role") == "admin":
        return
    if current_user.get("user_id") != student_id or current_user.get("university") != university:
        raise HTTPException(status_code=403, detail="Not authorized for this student account")


def _extract_failure_reason(st: Any) -> Optional[str]:
    if not isinstance(st, dict):
        return None
    return st.get("reasonForFailure") or st.get("failureReason") or st.get("message")


# ----------------------
# Subscription quote endpoint (K15 intro vs K30 renewal)
# ----------------------
@router.get("/subscription/{university}/{student_id}")
async def get_student_subscription(
    university: str,
    student_id: str,
    current_user: dict = Depends(get_student_or_admin),
):
    """Return active subscription state, K15/K30 pricing quote, supported networks, and any pending payment."""
    _assert_student_payment_access(current_user, student_id, university)
    from CUZ.payment.payment_orchestrator import get_subscription_quote

    quote = get_subscription_quote(student_id, university)
    pending = get_latest_pending_payment_for_student(student_id, university)
    return {
        **quote,
        "supported_operators": ["airtel", "mtn", "zamtel"],
        "pending_payment": pending,
    }


# ----------------------
# Mobile money collection endpoint (Airtel, MTN, Zamtel + self-serve unlock)
# ----------------------
@router.post("/collect/mobile-money")
async def route_mobile_money(
    req: MobileMoneyRequest,
    current_user: dict = Depends(get_student_or_admin),
):
    """
    Initiate a Zambian Mobile Money collection (Airtel, MTN, or Zamtel),
    price authoritatively at K15 (first month) or K30 (renewal),
    poll for confirmation, and atomically unlock 30 days of Premium on success.
    """
    _assert_student_payment_access(current_user, req.student_id, req.university)
    from CUZ.payment.payment_orchestrator import SUBSCRIPTION_DAYS, get_subscription_quote

    try:
        try:
            lenco_phone = _normalize_msisdn_for_lenco(req.phone)
        except ValueError as ve:
            raise HTTPException(status_code=400, detail=str(ve))

        requested_op = (req.operator or "auto").strip().lower()
        if requested_op in {"", "auto"}:
            operator = _detect_provider_from_msisdn(req.phone)
            if not operator:
                raise HTTPException(
                    status_code=400,
                    detail="Could not detect mobile money network. Please select Airtel, MTN, or Zamtel.",
                )
        else:
            if requested_op not in ALLOWED_PROVIDERS:
                raise HTTPException(
                    status_code=400,
                    detail=f"Unsupported operator '{requested_op}'. Choose airtel, mtn, or zamtel.",
                )
            operator = requested_op

        quote = get_subscription_quote(req.student_id, req.university)
        charged_amount = float(quote["amount"])
        tier = quote["tier"]

        reference = f"mobile-{uuid.uuid4().hex[:12]}"
        payload = {
            "operator": operator,
            "bearer": (req.bearer or "merchant").lower(),
            "phone": lenco_phone,
            "amount": charged_amount,
            "currency": "ZMW",
            "country": (req.country or "zm").lower(),
            "reference": reference,
            "metadata": {
                "student_id": req.student_id,
                "university": req.university,
                "tier": tier,
                "reference": reference,
            },
        }

        init = await initialize_mobile_money_collection(payload)
        init_data = init.get("data") if isinstance(init, dict) and isinstance(init.get("data"), dict) else (init if isinstance(init, dict) else {})
        lenco_id = init_data.get("id") or (init.get("id") if isinstance(init, dict) else None)

        if not lenco_id:
            raise HTTPException(status_code=502, detail="Lenco did not return transaction id")

        logger.info(
            "[MobileMoney] Initialized collection ref=%s lenco_id=%s operator=%s amount=%s tier=%s",
            reference,
            lenco_id,
            operator,
            charged_amount,
            tier,
        )

        create_pending_payment(
            reference=reference,
            lenco_id=lenco_id,
            student_id=req.student_id,
            university=req.university,
            amount=charged_amount,
            tier=tier,
            operator=operator,
            phone=lenco_phone,
            duration_days=SUBSCRIPTION_DAYS,
        )

        # Check immediate init status first (sandbox or instant completion)
        st: Dict[str, Any] = init_data
        norm_state = _classify_lenco_status(
            st.get("status") or st.get("state") or st.get("payment_status")
        )

        raw_wait = 45 if req.poll_timeout_seconds is None else req.poll_timeout_seconds
        raw_interval = 3.0 if req.poll_interval_seconds is None else req.poll_interval_seconds
        max_wait = min(max(int(raw_wait), 0), 60)
        interval = min(max(float(raw_interval), 2.0), 5.0)
        elapsed = 0.0

        while norm_state == "PENDING" and elapsed < max_wait:
            await asyncio.sleep(interval)
            elapsed += interval
            try:
                status_resp = await get_collection_status(lenco_id)
                st = (
                    status_resp.get("data")
                    if isinstance(status_resp, dict) and isinstance(status_resp.get("data"), dict)
                    else (status_resp if isinstance(status_resp, dict) else {})
                )
                norm_state = _classify_lenco_status(
                    st.get("status") or st.get("state") or st.get("payment_status")
                )
                logger.info("[MobileMoney] Poll ref=%s elapsed=%.1fs state=%s", reference, elapsed, norm_state)
            except Exception as poll_err:
                logger.warning("[MobileMoney] Poll warning ref=%s: %s", reference, poll_err)

        if norm_state == "SUCCESS":
            unlock_res = finalize_payment_and_unlock_atomic(
                reference=reference,
                status="SUCCESS",
                lenco_id=lenco_id,
                raw_payload=st,
                fallback_student_id=req.student_id,
                fallback_university=req.university,
                fallback_amount=charged_amount,
                fallback_operator=operator,
                duration_days=SUBSCRIPTION_DAYS,
            )
            return {
                "status": True,
                "payment_status": "SUCCESS",
                "unlocked": bool(unlock_res.get("unlocked")),
                "message": "Payment successful! Your KLENO Premium access is now active.",
                "data": {
                    "reference": reference,
                    "lenco_id": lenco_id,
                    "amount": charged_amount,
                    "tier": tier,
                    "operator": operator,
                    "premium_expires_at": unlock_res.get("premium_expires_at"),
                },
            }

        if norm_state == "FAILED":
            finalize_payment_and_unlock_atomic(
                reference=reference,
                status="FAILED",
                lenco_id=lenco_id,
                raw_payload=st,
                fallback_student_id=req.student_id,
                fallback_university=req.university,
                fallback_amount=charged_amount,
                fallback_operator=operator,
                duration_days=SUBSCRIPTION_DAYS,
            )
            reason = _extract_failure_reason(st)
            return {
                "status": False,
                "payment_status": "FAILED",
                "unlocked": False,
                "message": f"Payment failed: {reason}" if reason else "Payment failed or was declined.",
                "data": {
                    "reference": reference,
                    "lenco_id": lenco_id,
                    "amount": charged_amount,
                    "tier": tier,
                    "operator": operator,
                },
            }

        # Still pending after poll window: keep PAYMENTS/{reference} PENDING so webhook or /payments/status unlocks it
        return {
            "status": False,
            "payment_status": "PENDING",
            "unlocked": False,
            "message": "Payment request sent. Approve the prompt on your phone — your access will unlock automatically once confirmed.",
            "data": {
                "reference": reference,
                "lenco_id": lenco_id,
                "amount": charged_amount,
                "tier": tier,
                "operator": operator,
            },
        }

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"[MobileMoney] Error: {str(e)}")
        raise HTTPException(
            status_code=500,
            detail=f"Mobile money collection failed: {str(e)}"
        )


# ----------------------
# Self-serve status check & reconcile endpoint
# ----------------------
@router.get("/status/{reference}")
async def check_and_reconcile_payment_status(
    reference: str,
    current_user: dict = Depends(get_student_or_admin),
):
    """
    Query Lenco for a pending payment and automatically unlock Premium if confirmed.
    Enables zero-manual-support recovery when a user approves late or closes the app mid-poll.
    """
    record = find_payment_record(reference=reference)
    if not record:
        raise HTTPException(status_code=404, detail="Payment record not found")

    student_id = record.get("student_id")
    university = record.get("university")
    _assert_student_payment_access(current_user, student_id, university)

    if record.get("unlocked") is True and str(record.get("status", "")).upper() == "SUCCESS":
        return {
            "status": True,
            "payment_status": "SUCCESS",
            "unlocked": True,
            "message": "Your KLENO Premium access is already active.",
            "data": {
                "reference": reference,
                "lenco_id": record.get("lenco_id"),
                "amount": record.get("amount"),
                "tier": record.get("tier"),
                "operator": record.get("operator"),
                "premium_expires_at": record.get("granted_expires_at"),
            },
        }

    lenco_id = record.get("lenco_id")
    status_resp = None
    if lenco_id:
        try:
            status_resp = await get_collection_status(lenco_id)
        except HTTPException:
            status_resp = None
    if status_resp is None:
        status_resp = await get_collection_status_by_reference(reference)

    st = (
        status_resp.get("data")
        if isinstance(status_resp, dict) and isinstance(status_resp.get("data"), dict)
        else (status_resp if isinstance(status_resp, dict) else {})
    )
    norm_state = _classify_lenco_status(
        st.get("status") or st.get("state") or st.get("payment_status")
    )

    if norm_state == "SUCCESS":
        unlock_res = finalize_payment_and_unlock_atomic(
            reference=reference,
            status="SUCCESS",
            lenco_id=lenco_id or st.get("id"),
            raw_payload=st,
            duration_days=int(record.get("duration_days") or 30),
        )
        return {
            "status": True,
            "payment_status": "SUCCESS",
            "unlocked": bool(unlock_res.get("unlocked")),
            "message": "Payment confirmed! Your KLENO Premium access is now active.",
            "data": {
                "reference": reference,
                "lenco_id": unlock_res.get("lenco_id"),
                "amount": unlock_res.get("amount"),
                "tier": unlock_res.get("tier"),
                "operator": record.get("operator"),
                "premium_expires_at": unlock_res.get("premium_expires_at"),
            },
        }

    if norm_state == "FAILED":
        finalize_payment_and_unlock_atomic(
            reference=reference,
            status="FAILED",
            lenco_id=lenco_id or st.get("id"),
            raw_payload=st,
        )
        reason = _extract_failure_reason(st)
        return {
            "status": False,
            "payment_status": "FAILED",
            "unlocked": False,
            "message": f"Payment failed: {reason}" if reason else "Payment failed or was declined.",
            "data": {
                "reference": reference,
                "lenco_id": lenco_id or st.get("id"),
                "amount": record.get("amount"),
                "tier": record.get("tier"),
                "operator": record.get("operator"),
            },
        }

    return {
        "status": False,
        "payment_status": "PENDING",
        "unlocked": False,
        "message": "Payment is still pending confirmation. Please approve the mobile money prompt and check again.",
        "data": {
            "reference": reference,
            "lenco_id": lenco_id,
            "amount": record.get("amount"),
            "tier": record.get("tier"),
            "operator": record.get("operator"),
        },
    }


@router.get("/{student_id}/phone")
async def get_student_phone(student_id: str, university: str):
    """
    Return the registered phone number for a student.
    Adds normalization, timestamp, and consistent schema.
    """
    logger.info(f"Fetching phone for student_id={student_id}, university={university}")
    student = get_student_record(student_id, university)

    phone = student.get("phone_number")
    if not phone:
        logger.error(f"Phone number not found for id={student_id}, university={university}")
        raise HTTPException(status_code=404, detail="Phone number not found")

    normalized_phone = _normalize_msisdn(phone)

    response = {
        "phone_number": normalized_phone,
        "source": "stored",
        "student_id": student_id,
        "university": university,
        "timestamp": datetime.now(timezone.utc).isoformat(),
    }

    logger.info(f"Returning phone_number={normalized_phone} for student_id={student_id}, university={university}")
    return response

@router.get("/debug")
async def payments_debug():
    return {"ok": True, "msg": "payments router is active"}

  
