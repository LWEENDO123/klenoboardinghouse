import asyncio
import copy
import hashlib
import hmac
import importlib
import json
import os
import sys
import types
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import AsyncMock, patch

from fastapi import HTTPException
from google.cloud import firestore

# Ensure CUZ package root is importable
REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))


# ---------------------------------------------------------------------------
# In-memory FakeFirestore supporting collections, subcollections, queries,
# ArrayUnion, Increment, and @firestore.transactional calls
# ---------------------------------------------------------------------------
class FakeSnap:
    def __init__(self, doc_id: str, data: dict | None, reference):
        self.id = doc_id
        self._data = copy.deepcopy(data) if data is not None else None
        self.exists = data is not None
        self.reference = reference

    def to_dict(self):
        return copy.deepcopy(self._data) if self._data is not None else None


def _apply_sentinel(existing: dict, updates: dict) -> dict:
    out = copy.deepcopy(existing)
    for k, v in updates.items():
        if isinstance(v, firestore.ArrayUnion):
            cur = list(out.get(k) or [])
            for item in v.values:
                if item not in cur:
                    cur.append(copy.deepcopy(item))
            out[k] = cur
        elif isinstance(v, firestore.Increment):
            out[k] = (out.get(k) or 0) + v.value
        elif v is firestore.SERVER_TIMESTAMP:
            out[k] = datetime.now(timezone.utc).isoformat()
        else:
            out[k] = copy.deepcopy(v)
    return out


class FakeDocRef:
    def __init__(self, db: "FakeFirestore", path: str):
        self._db = db
        self.path = path
        self.id = path.split("/")[-1]

    def collection(self, name: str) -> "FakeCollRef":
        return FakeCollRef(self._db, f"{self.path}/{name}")

    def get(self, transaction=None) -> FakeSnap:
        return FakeSnap(self.id, self._db._docs.get(self.path), self)

    def set(self, data: dict, merge: bool = False) -> None:
        if merge and self.path in self._db._docs:
            self._db._docs[self.path] = _apply_sentinel(self._db._docs[self.path], data)
        else:
            self._db._docs[self.path] = _apply_sentinel({}, data)

    def update(self, updates: dict) -> None:
        if self.path not in self._db._docs:
            raise KeyError(f"Document not found: {self.path}")
        self._db._docs[self.path] = _apply_sentinel(self._db._docs[self.path], updates)

    def delete(self) -> None:
        self._db._docs.pop(self.path, None)


class FakeQuery:
    def __init__(self, coll: "FakeCollRef", filters=None, limit_n: int | None = None):
        self._coll = coll
        self._filters = list(filters or [])
        self._limit = limit_n

    def where(self, field: str, op: str, value) -> "FakeQuery":
        return FakeQuery(self._coll, self._filters + [(field, op, value)], self._limit)

    def limit(self, n: int) -> "FakeQuery":
        return FakeQuery(self._coll, self._filters, n)

    def stream(self):
        snaps = []
        for snap in self._coll.stream():
            data = snap.to_dict() or {}
            match = True
            for field, op, val in self._filters:
                if op == "==" and data.get(field) != val:
                    match = False
                    break
            if match:
                snaps.append(snap)
                if self._limit is not None and len(snaps) >= self._limit:
                    break
        return snaps

    def get(self):
        return self.stream()


class FakeCollRef:
    def __init__(self, db: "FakeFirestore", path: str):
        self._db = db
        self.path = path

    def document(self, doc_id: str | None = None) -> FakeDocRef:
        if doc_id is None:
            doc_id = f"auto_{len(self._db._docs) + 1}"
        return FakeDocRef(self._db, f"{self.path}/{doc_id}")

    def where(self, field: str, op: str, value) -> FakeQuery:
        return FakeQuery(self, [(field, op, value)])

    def add(self, data: dict):
        ref = self.document()
        ref.set(data)
        return None, ref

    def stream(self):
        prefix = self.path + "/"
        snaps = []
        seen_ids = set()
        for doc_path, data in list(self._db._docs.items()):
            if doc_path.startswith(prefix):
                rest = doc_path[len(prefix):]
                if "/" not in rest:
                    seen_ids.add(rest)
                    snaps.append(FakeSnap(rest, data, FakeDocRef(self._db, doc_path)))
        # Also include synthetic parent docs that only hold subcollections (e.g. USERS/CUZ)
        for doc_path in list(self._db._docs.keys()):
            if doc_path.startswith(prefix):
                rest = doc_path[len(prefix):]
                if "/" in rest:
                    parent_id = rest.split("/")[0]
                    if parent_id not in seen_ids:
                        seen_ids.add(parent_id)
                        parent_path = f"{self.path}/{parent_id}"
                        snaps.append(FakeSnap(parent_id, self._db._docs.get(parent_path, {}), FakeDocRef(self._db, parent_path)))
        return snaps


class FakeTransaction:
    def __init__(self, db: "FakeFirestore"):
        self._db = db
        self._ops = []
        self._read_only = False
        self._max_attempts = 1
        self._id = b"fake-txn"

    @property
    def in_progress(self):
        return True

    def _begin(self, retry_id=None):
        pass

    def _clean_up(self):
        self._ops.clear()

    def _commit(self):
        for fn in self._ops:
            fn()
        self._ops.clear()

    def _rollback(self):
        self._ops.clear()

    def set(self, ref: FakeDocRef, data: dict, merge: bool = False):
        self._ops.append(lambda: ref.set(data, merge=merge))

    def update(self, ref: FakeDocRef, updates: dict):
        self._ops.append(lambda: ref.update(updates))

    def delete(self, ref: FakeDocRef):
        self._ops.append(lambda: ref.delete())


class FakeFirestore:
    def __init__(self):
        self.project = "kleno-test"
        self._docs: dict[str, dict] = {}

    def collection(self, name: str) -> FakeCollRef:
        return FakeCollRef(self, name)

    def transaction(self) -> FakeTransaction:
        return FakeTransaction(self)


class FakeStorage:
    pass


# Install stub CUZ.core.firebase before importing application modules
_FAKE_DB = FakeFirestore()
_firebase_stub = types.ModuleType("CUZ.core.firebase")
_firebase_stub.db = _FAKE_DB
_firebase_stub.s3_client = FakeStorage()
_firebase_stub.RAILWAY_BUCKET = "test-bucket"
sys.modules["CUZ.core.firebase"] = _firebase_stub

# Stub firebase_admin.messaging and storage imports if main.py / add_boardinghouse.py are imported
os.environ.setdefault("SECRET_KEY", "kleno-test-secret-key-at-least-32-bytes-long")
os.environ.setdefault("LENCO_API_KEY", "test-lenco-secret-key-123456")

_storage_stub = types.ModuleType("CUZ.yearbook.profile.storage")
_storage_stub.s3_client = FakeStorage()
_storage_stub.RAILWAY_BUCKET = "test-bucket"
_storage_stub.BASE_URL = "http://localhost:8000"
_storage_stub.upload_file_bytes = lambda *args, **kwargs: ""
sys.modules["CUZ.yearbook.profile.storage"] = _storage_stub

from starlette.requests import Request
from CUZ.core import security
from CUZ.payment import firestore_adapter, payment_orchestrator, lenco_gateway
from CUZ.routers import region_router
from CUZ.HOME.models import BoardingHouse
from CUZ.HOME import user_routes as home_user_routes


class Phase1UpgradeTests(unittest.TestCase):
    def setUp(self):
        _FAKE_DB._docs.clear()
        firestore_adapter.db = _FAKE_DB
        payment_orchestrator.db = _FAKE_DB
        lenco_gateway.db = _FAKE_DB
        region_router.db = _FAKE_DB
        security.db = _FAKE_DB
        region_router.invalidate_region_cache()

        # Seed a clean student record
        _FAKE_DB.collection("USERS").document("CUZ").collection("students").document("stu_1").set({
            "user_id": "stu_1",
            "university": "CUZ",
            "email": "student@example.com",
            "phone_number": "0961234567",
            "premium": False,
            "intro_price_used": False,
        })

    # ------------------------------------------------------------------
    # 1. Subscription pricing & atomic unlock lifecycle
    # ------------------------------------------------------------------
    def test_k15_intro_to_k30_renewal_and_idempotent_unlock(self):
        q1 = payment_orchestrator.get_subscription_quote("stu_1", "CUZ")
        self.assertEqual(q1["amount"], 15.0)
        self.assertEqual(q1["tier"], "intro")
        self.assertFalse(q1["premium"])
        self.assertFalse(q1["intro_price_used"])
        self.assertEqual(q1["free_contacts_used"], 0)
        self.assertEqual(q1["free_contacts_limit"], 3)
        self.assertEqual(q1["free_contacts_remaining"], 3)
        self.assertFalse(q1["free_cooldown_active"])

        firestore_adapter.create_pending_payment(
            reference="mobile-ref-1",
            lenco_id="lenco-1",
            student_id="stu_1",
            university="CUZ",
            amount=15.0,
            tier="intro",
            operator="mtn",
            phone="260961234567",
            duration_days=30,
        )

        res1 = firestore_adapter.finalize_payment_and_unlock_atomic(
            reference="mobile-ref-1",
            status="SUCCESS",
            lenco_id="lenco-1",
            raw_payload={"id": "lenco-1", "status": "successful"},
        )
        self.assertTrue(res1["ok"])
        self.assertTrue(res1["unlocked"])
        self.assertFalse(res1["already_unlocked"])

        first_exp = firestore_adapter.parse_iso_datetime(res1["premium_expires_at"])
        self.assertIsNotNone(first_exp)
        delta_days = (first_exp - datetime.now(timezone.utc)).total_seconds() / 86400
        self.assertGreater(delta_days, 29.9)
        self.assertLess(delta_days, 30.1)

        # Replay with same reference must NOT add another 30 days
        replay = firestore_adapter.finalize_payment_and_unlock_atomic(
            reference="mobile-ref-1",
            status="SUCCESS",
            lenco_id="lenco-1",
        )
        self.assertTrue(replay["already_unlocked"])
        self.assertEqual(replay["premium_expires_at"], res1["premium_expires_at"])

        # Next quote should now be K30 renewal
        q2 = payment_orchestrator.get_subscription_quote("stu_1", "CUZ")
        self.assertEqual(q2["amount"], 30.0)
        self.assertEqual(q2["tier"], "renewal")
        self.assertTrue(q2["premium"])
        self.assertTrue(q2["intro_price_used"])

        # Early renewal extends +30 days from existing expiry (~60 days total)
        firestore_adapter.create_pending_payment(
            reference="mobile-ref-2",
            lenco_id="lenco-2",
            student_id="stu_1",
            university="CUZ",
            amount=30.0,
            tier="renewal",
            operator="zamtel",
            phone="260951234567",
            duration_days=30,
        )
        res2 = firestore_adapter.finalize_payment_and_unlock_atomic(
            reference="mobile-ref-2",
            status="SUCCESS",
            lenco_id="lenco-2",
        )
        second_exp = firestore_adapter.parse_iso_datetime(res2["premium_expires_at"])
        self.assertAlmostEqual((second_exp - first_exp).total_seconds(), 30 * 86400, delta=5)

    # ------------------------------------------------------------------
    # 2. Real-time expiry enforcement & daily sweep
    # ------------------------------------------------------------------
    def test_expiry_enforcement_and_sweep(self):
        now = datetime.now(timezone.utc)
        future_iso = (now + timedelta(days=5)).isoformat()
        past_iso = (now - timedelta(hours=2)).isoformat()

        active, exp = security.is_student_premium_active({"premium": True, "premiumExpiresAt": future_iso}, now=now)
        self.assertTrue(active)
        self.assertIsNotNone(exp)

        active_past, exp_past = security.is_student_premium_active({"premium": True, "premiumExpiresAt": past_iso}, now=now)
        self.assertFalse(active_past)
        self.assertIsNotNone(exp_past)

        # Legacy manually-activated account without expiry still honors boolean
        legacy_active, legacy_exp = security.is_student_premium_active({"premium": True}, now=now)
        self.assertTrue(legacy_active)
        self.assertIsNone(legacy_exp)

        # Dependency raises 403 with renewal message when expired
        with self.assertRaises(HTTPException) as ctx:
            asyncio.run(security.get_premium_student_or_admin({
                "role": "student",
                "user_id": "stu_1",
                "university": "CUZ",
                "premium": False,
                "premium_expires_at": past_iso,
            }))
        self.assertEqual(ctx.exception.status_code, 403)
        self.assertIn("expired", ctx.exception.detail.lower())

        # Sweep updates expired student doc in Firestore without touching active one
        _FAKE_DB.collection("USERS").document("CUZ").collection("students").document("stu_1").set({
            "premium": True,
            "premiumExpiresAt": past_iso,
        }, merge=True)
        _FAKE_DB.collection("USERS").document("CUZ").collection("students").document("stu_2").set({
            "premium": True,
            "premiumExpiresAt": future_iso,
        })

        deactivated = payment_orchestrator.check_and_update_premium_expiry()
        self.assertEqual(deactivated, 1)
        stu1 = firestore_adapter.get_student_record("stu_1", "CUZ")
        stu2 = firestore_adapter.get_student_record("stu_2", "CUZ")
        self.assertFalse(stu1["premium"])
        self.assertTrue(stu2["premium"])

    # ------------------------------------------------------------------
    # 3. Multi-network Zambian phone normalization, detection & collect/status
    # ------------------------------------------------------------------
    def test_zambian_operator_detection_and_normalization(self):
        cases = [
            ("0971234567", "airtel", "260971234567", "+260971234567"),
            ("+260771234567", "airtel", "260771234567", "+260771234567"),
            ("0961234567", "mtn", "260961234567", "+260961234567"),
            ("260761234567", "mtn", "260761234567", "+260761234567"),
            ("0951234567", "zamtel", "260951234567", "+260951234567"),
            ("+260751234567", "zamtel", "260751234567", "+260751234567"),
        ]
        for raw, expected_op, expected_lenco, expected_disp in cases:
            self.assertEqual(lenco_gateway._detect_provider_from_msisdn(raw), expected_op)
            self.assertEqual(lenco_gateway._normalize_msisdn_for_lenco(raw), expected_lenco)
            self.assertEqual(lenco_gateway._normalize_msisdn(raw), expected_disp)

        with self.assertRaises(ValueError):
            lenco_gateway._extract_zm_local9("12345")

    def test_mobile_money_mtn_collect_and_pending_reconcile(self):
        user_ctx = {"role": "student", "user_id": "stu_1", "university": "CUZ", "premium": False}

        # Case A: immediate/poll pending -> self-serve reconcile unlocks
        init_mock = AsyncMock(return_value={
            "status": True,
            "data": {"id": "lenco-mtn-1", "status": "pay-offline"},
        })
        status_mock_pending = AsyncMock(return_value={
            "status": True,
            "data": {"id": "lenco-mtn-1", "status": "pay-offline"},
        })

        req = lenco_gateway.MobileMoneyRequest(
            student_id="stu_1",
            university="CUZ",
            operator="auto",
            phone="0961234567",
            amount=75,  # legacy client amount must be ignored in favor of K15
            poll_timeout_seconds=0,
        )

        with patch.object(lenco_gateway, "initialize_mobile_money_collection", init_mock), \
             patch.object(lenco_gateway, "get_collection_status", status_mock_pending):
            resp = asyncio.run(lenco_gateway.route_mobile_money(req, current_user=user_ctx))

        self.assertEqual(resp["payment_status"], "PENDING")
        self.assertFalse(resp["unlocked"])
        self.assertEqual(resp["data"]["amount"], 15.0)
        self.assertEqual(resp["data"]["operator"], "mtn")
        sent_payload = init_mock.call_args[0][0]
        self.assertEqual(sent_payload["operator"], "mtn")
        self.assertEqual(sent_payload["phone"], "260961234567")
        self.assertEqual(sent_payload["amount"], 15.0)
        self.assertEqual(sent_payload["currency"], "ZMW")

        ref = resp["data"]["reference"]

        # Now user approves PIN on phone and hits GET /payments/status/{reference}
        status_mock_success = AsyncMock(return_value={
            "status": True,
            "data": {"id": "lenco-mtn-1", "status": "successful"},
        })
        with patch.object(lenco_gateway, "get_collection_status", status_mock_success):
            reconcile_resp = asyncio.run(
                lenco_gateway.check_and_reconcile_payment_status(ref, current_user=user_ctx)
            )

        self.assertTrue(reconcile_resp["status"])
        self.assertTrue(reconcile_resp["unlocked"])
        self.assertEqual(reconcile_resp["payment_status"], "SUCCESS")

        stu = firestore_adapter.get_student_record("stu_1", "CUZ")
        self.assertTrue(stu["premium"])
        self.assertTrue(stu["intro_price_used"])

    # ------------------------------------------------------------------
    # 4. Lenco v2 Webhook signature verification & idempotent unlock
    # ------------------------------------------------------------------
    def test_lenco_v2_webhook_signature_and_unlock_without_metadata(self):
        api_key = "test-lenco-secret-key-123456"
        lenco_gateway.LENCO_API_KEY = api_key

        firestore_adapter.create_pending_payment(
            reference="mobile-wh-1",
            lenco_id="lenco-wh-1",
            student_id="stu_1",
            university="CUZ",
            amount=15.0,
            tier="intro",
            operator="zamtel",
            phone="260951234567",
        )

        event_body = json.dumps({
            "event": "collection.successful",
            "data": {
                "id": "lenco-wh-1",
                "reference": "mobile-wh-1",
                "status": "successful",
                "amount": "15.00",
                "currency": "ZMW",
                # Intentionally omit metadata to prove PAYMENTS/{reference} lookup works
            },
        }).encode("utf-8")

        webhook_hash_key = hashlib.sha256(api_key.encode("utf-8")).hexdigest()
        sig = hmac.new(webhook_hash_key.encode("utf-8"), event_body, hashlib.sha512).hexdigest()

        self.assertTrue(lenco_gateway.verify_lenco_signature(sig, event_body))
        self.assertFalse(lenco_gateway.verify_lenco_signature(sig, event_body + b"tamper"))

        # Simulate webhook processing pipeline
        payload = json.loads(event_body.decode("utf-8"))
        tx = payload["data"]
        record = firestore_adapter.find_payment_record(reference=tx["reference"], lenco_id=tx["id"])
        self.assertIsNotNone(record)
        unlock_res = firestore_adapter.finalize_payment_and_unlock_atomic(
            reference=record["reference"],
            status="SUCCESS",
            lenco_id=tx["id"],
            raw_payload=tx,
        )
        self.assertTrue(unlock_res["unlocked"])
        self.assertTrue(firestore_adapter.get_student_record("stu_1", "CUZ")["premium"])

    # ------------------------------------------------------------------
    # 5. Dynamic Firestore Regions & Boarding House Coordinates
    # ------------------------------------------------------------------
    def test_firestore_regions_and_boardinghouse_coords(self):
        # Default regions exist before Firestore entries
        defaults = region_router.load_regions(force_refresh=True)
        self.assertIn("kalingalinga", defaults)
        self.assertIn("cuz", defaults)

        # Admin upserts a new region (Emmasdale) into Firestore REGIONS
        admin_user = {"role": "admin", "user_id": "ADMIN001", "university": "ALL"}
        region_router.upsert_region(
            region_router.RegionUpsertRequest(
                slug="emmasdale",
                name="Emmasdale",
                center=[-15.3945, 28.2681],
                radius_km=4.0,
                correction_m=6.0,
                active=True,
                discovery_active=True,
            ),
            current_user=admin_user,
        )

        regions = region_router.load_regions()
        self.assertIn("emmasdale", regions)
        self.assertEqual(regions["emmasdale"]["center"], [-15.3945, 28.2681])

        adj_lat, adj_lon = region_router.resolve_region_offset("emmasdale", -15.3900, 28.2700)
        self.assertNotEqual((adj_lat, adj_lon), (-15.3900, 28.2700))

        # Firestore boarding house coordinates take priority over legacy fallback
        _FAKE_DB.collection("BOARDINGHOUSES").document("bh_new_1").set({
            "name": "Sunrise Villa",
            "region": "emmasdale",
            "GPS_coordinates": [-15.3951, 28.2692],
            "yango_coordinates": [-15.3952, 28.2693],
        })
        coords = region_router.get_boardinghouse_coords("emmasdale", "bh_new_1", university="CUZ")
        self.assertEqual(coords, (-15.3952, 28.2693))

        # Legacy unmigrated slug still resolves gracefully
        legacy_coords = region_router.get_boardinghouse_coords("kalingalinga", "beza_accommodation")
        self.assertEqual(legacy_coords, (-15.405442, 28.336161))

        # BoardingHouse model accepts region field cleanly
        bh = BoardingHouse(
            name="Test House",
            location="Emmasdale",
            region="emmasdale",
            universities=["CUZ"],
            landlord_id="ll_1",
        )
        self.assertEqual(bh.region, "emmasdale")

    # ------------------------------------------------------------------
    # 6. Landlord Contact Quota (1/day 24h Cooldown + 3 Free Lifetime + Scouts + Premium Cap)
    # ------------------------------------------------------------------
    def test_landlord_phone_quota_and_summary_redaction(self):
        from CUZ.HOME import add_boardinghouse as home_add_boardinghouse

        home_user_routes.db = _FAKE_DB
        home_add_boardinghouse.db = _FAKE_DB
        _FAKE_DB.collection("USERS").document("CUZ").collection("students").document("stu_free_1").set({
            "user_id": "stu_free_1",
            "university": "CUZ",
            "role": "student",
            "premium": False,
        })
        _FAKE_DB.collection("USERS").document("CUZ").collection("students").document("stu_free_2").set({
            "user_id": "stu_free_2",
            "university": "CUZ",
            "role": "student",
            "premium": False,
        })
        _FAKE_DB.collection("BOARDINGHOUSES").document("bh_full").set({
            "name": "Full House",
            "location": "Kalingalinga, Lusaka",
            "singleroom": "unavailable",
            "phone_number": "0971111111",
        })
        _FAKE_DB.collection("BOARDINGHOUSES").document("bh_a").set({
            "name": "House A",
            "location": "Kalingalinga, Lusaka",
            "singleroom": "available",
            "phone_number": "0972222222",
            "universities": ["CUZ"],
        })
        _FAKE_DB.collection("BOARDINGHOUSES").document("bh_b").set({
            "name": "House B",
            "location": "Kalingalinga, Lusaka",
            "singleroom": "available",
            "phone_number": "0973333333",
            "universities": ["CUZ"],
        })
        _FAKE_DB.collection("BOARDINGHOUSES").document("bh_c").set({
            "name": "House C",
            "location": "Kalingalinga, Lusaka",
            "singleroom": "available",
            "phone_number": "0974444444",
            "universities": ["CUZ"],
        })
        _FAKE_DB.collection("BOARDINGHOUSES").document("bh_d").set({
            "name": "House D",
            "location": "Kalingalinga, Lusaka",
            "singleroom": "available",
            "phone_number": "0975555555",
            "universities": ["CUZ"],
        })

        def make_req(device_token: str | None = None) -> Request:
            headers = []
            if device_token:
                headers.append((b"x-device-token", device_token.encode("utf-8")))
            return Request({"type": "http", "method": "GET", "path": "/home/boardinghouse/x/landlord-phone", "headers": headers})

        def rewind_cooldown(student_id: str, dev_token: str, hours_ago: int = 25) -> None:
            past_iso = (datetime.now(timezone.utc) - timedelta(hours=hours_ago)).isoformat()
            _FAKE_DB.collection("USERS").document("CUZ").collection("students").document(student_id).set(
                {"last_contact_unlocked_at": past_iso},
                merge=True,
            )
            dev_key = firestore_adapter._contact_device_doc_id(dev_token)
            if dev_key:
                _FAKE_DB.collection("CONTACT_TRIAL_DEVICES").document(dev_key).set(
                    {"last_unlocked_at": past_iso},
                    merge=True,
                )

        user_1 = {"role": "student", "user_id": "stu_free_1", "university": "CUZ", "premium": False}
        user_2 = {"role": "student", "user_id": "stu_free_2", "university": "CUZ", "premium": False}

        # Summary must NEVER leak landlord phone_number before tapping Call
        summary = asyncio.run(
            home_user_routes.get_boardinghouse_summary(
                id="bh_a",
                university="CUZ",
                student_id="stu_free_1",
                current_user=user_1,
            )
        )
        self.assertIsNone(summary.phone_number)

        # Full house does NOT burn free trial unlock
        res_full = asyncio.run(
            home_user_routes.get_landlord_phone(
                id="bh_full",
                university="CUZ",
                student_id="stu_free_1",
                request=make_req("dev-token-alpha"),
                current_user=user_1,
            )
        )
        self.assertEqual(res_full["message"], "This boarding house is currently full.")

        # 1st available house unlocks free trial (1/3 used, 2 left, 24h cooldown starts)
        res_a1 = asyncio.run(
            home_user_routes.get_landlord_phone(
                id="bh_a",
                university="CUZ",
                student_id="stu_free_1",
                request=make_req("dev-token-alpha"),
                current_user=user_1,
            )
        )
        self.assertEqual(res_a1["phone_number"], "0972222222")
        self.assertEqual(res_a1["free_contacts_used"], 1)
        self.assertEqual(res_a1["free_contacts_limit"], 3)
        self.assertEqual(res_a1["free_contacts_remaining"], 2)
        self.assertTrue(res_a1["free_cooldown_active"])
        self.assertFalse(res_a1["already_unlocked"])

        # Re-tapping House A anytime is idempotent (still allowed, no extra count)
        res_a2 = asyncio.run(
            home_user_routes.get_landlord_phone(
                id="bh_a",
                university="CUZ",
                student_id="stu_free_1",
                request=make_req("dev-token-alpha"),
                current_user=user_1,
            )
        )
        self.assertEqual(res_a2["phone_number"], "0972222222")
        self.assertTrue(res_a2["already_unlocked"])

        # 2nd distinct house within 24h triggers 403 daily_cooldown + upgrade_required
        res_b_cd = asyncio.run(
            home_user_routes.get_landlord_phone(
                id="bh_b",
                university="CUZ",
                student_id="stu_free_1",
                request=make_req("dev-token-alpha"),
                current_user=user_1,
            )
        )
        self.assertEqual(res_b_cd.status_code, 403)
        cd_body = json.loads(res_b_cd.body.decode("utf-8"))
        self.assertTrue(cd_body["upgrade_required"])
        self.assertEqual(cd_body["reason"], "daily_cooldown")
        self.assertTrue(cd_body["free_cooldown_active"])
        self.assertGreater(cd_body["retry_after_seconds"], 0)

        # Second account sharing the same device within 24h is also blocked by device cooldown
        res_dup_cd = asyncio.run(
            home_user_routes.get_landlord_phone(
                id="bh_b",
                university="CUZ",
                student_id="stu_free_2",
                request=make_req("dev-token-alpha"),
                current_user=user_2,
            )
        )
        self.assertEqual(res_dup_cd.status_code, 403)
        self.assertEqual(json.loads(res_dup_cd.body.decode("utf-8"))["reason"], "device_daily_cooldown")

        # After 24h expires, stu_free_1 unlocks House B (2/3) and then 24h later House C (3/3)
        rewind_cooldown("stu_free_1", "dev-token-alpha", hours_ago=25)
        res_b_free = asyncio.run(
            home_user_routes.get_landlord_phone(
                id="bh_b",
                university="CUZ",
                student_id="stu_free_1",
                request=make_req("dev-token-alpha"),
                current_user=user_1,
            )
        )
        self.assertEqual(res_b_free["phone_number"], "0973333333")
        self.assertEqual(res_b_free["free_contacts_used"], 2)
        self.assertEqual(res_b_free["free_contacts_remaining"], 1)

        rewind_cooldown("stu_free_1", "dev-token-alpha", hours_ago=25)
        res_c_free = asyncio.run(
            home_user_routes.get_landlord_phone(
                id="bh_c",
                university="CUZ",
                student_id="stu_free_1",
                request=make_req("dev-token-alpha"),
                current_user=user_1,
            )
        )
        self.assertEqual(res_c_free["phone_number"], "0974444444")
        self.assertEqual(res_c_free["free_contacts_used"], 3)
        self.assertEqual(res_c_free["free_contacts_remaining"], 0)
        self.assertFalse(res_c_free["free_cooldown_active"])

        # Even after 24h, 4th unique house is cut off permanently for Free tier (3/3 limit)
        rewind_cooldown("stu_free_1", "dev-token-alpha", hours_ago=25)
        res_d = asyncio.run(
            home_user_routes.get_landlord_phone(
                id="bh_d",
                university="CUZ",
                student_id="stu_free_1",
                request=make_req("dev-token-alpha"),
                current_user=user_1,
            )
        )
        self.assertEqual(res_d.status_code, 403)
        d_body = json.loads(res_d.body.decode("utf-8"))
        self.assertTrue(d_body["upgrade_required"])
        self.assertEqual(d_body["reason"], "free_limit_reached")

        # Second account sharing the same device token is blocked by 3-house device cap
        res_dup_dev = asyncio.run(
            home_user_routes.get_landlord_phone(
                id="bh_d",
                university="CUZ",
                student_id="stu_free_2",
                request=make_req("dev-token-alpha"),
                current_user=user_2,
            )
        )
        self.assertEqual(res_dup_dev.status_code, 403)
        dup_body = json.loads(res_dup_dev.body.decode("utf-8"))
        self.assertTrue(dup_body["upgrade_required"])
        self.assertEqual(dup_body["reason"], "device_free_limit_reached")

        # Live Availability Scouts: unlocked student can report 'full'; un-unlocked student gets 403
        with self.assertRaises(HTTPException) as ctx_unauth_scout:
            asyncio.run(
                home_user_routes.submit_availability_report(
                    id="bh_a",
                    payload=home_user_routes.AvailabilityReportPayload(
                        university="CUZ",
                        student_id="stu_free_2",
                        status="full",
                    ),
                    current_user=user_2,
                )
            )
        self.assertEqual(ctx_unauth_scout.exception.status_code, 403)

        # Grant stu_free_2 an unlock on its own device so 2 distinct callers report bh_a full
        res_s2_a = asyncio.run(
            home_user_routes.get_landlord_phone(
                id="bh_a",
                university="CUZ",
                student_id="stu_free_2",
                request=make_req("dev-token-beta"),
                current_user=user_2,
            )
        )
        self.assertEqual(res_s2_a["phone_number"], "0972222222")

        r1 = asyncio.run(
            home_user_routes.submit_availability_report(
                id="bh_a",
                payload=home_user_routes.AvailabilityReportPayload(
                    university="CUZ",
                    student_id="stu_free_1",
                    status="full",
                ),
                current_user=user_1,
            )
        )
        r2 = asyncio.run(
            home_user_routes.submit_availability_report(
                id="bh_a",
                payload=home_user_routes.AvailabilityReportPayload(
                    university="CUZ",
                    student_id="stu_free_2",
                    status="full",
                ),
                current_user=user_2,
            )
        )
        self.assertTrue(r1["ok"])
        self.assertTrue(r2["ok"])

        # House stays available in DB until Admin confirms!
        self.assertEqual(_FAKE_DB.collection("BOARDINGHOUSES").document("bh_a").get().to_dict()["singleroom"], "available")

        # Admin queue shows bh_a as priority (2 full reports) with landlord phone
        admin_user = {"role": "admin", "user_id": "adminL-id", "university": "ALL"}
        admin_queue = asyncio.run(
            home_add_boardinghouse.admin_list_availability_reports(include_resolved=False, current_user=admin_user)
        )
        self.assertEqual(admin_queue["priority_count"], 1)
        self.assertEqual(admin_queue["data"][0]["house_id"], "bh_a")
        self.assertEqual(admin_queue["data"][0]["full_count"], 2)
        self.assertEqual(admin_queue["data"][0]["landlord_phone"], "0972222222")

        # Admin calls landlord, confirms full & resolves
        with patch.object(home_add_boardinghouse, "broadcast_boardinghouse_notification", return_value={"notified_universities": ["CUZ"]}):
            res_resolve = asyncio.run(
                home_add_boardinghouse.admin_resolve_availability_report(
                    house_id="bh_a",
                    payload={"action": "confirmed_full", "mark_open_rooms_full": True},
                    current_user=admin_user,
                )
            )
        self.assertTrue(res_resolve["ok"])
        self.assertEqual(res_resolve["resolved_reports"], 2)
        self.assertEqual(res_resolve["rooms_marked_full"], ["singleroom"])
        self.assertEqual(_FAKE_DB.collection("BOARDINGHOUSES").document("bh_a").get().to_dict()["singleroom"], "Unavailable")

        admin_queue_after = asyncio.run(
            home_add_boardinghouse.admin_list_availability_reports(include_resolved=False, current_user=admin_user)
        )
        self.assertEqual(admin_queue_after["total"], 0)

        # Upgrading user_1 to active Premium unlocks House D immediately (up to 15/mo)
        user_1_prem = {"role": "student", "user_id": "stu_free_1", "university": "CUZ", "premium": True}
        res_d_prem = asyncio.run(
            home_user_routes.get_landlord_phone(
                id="bh_d",
                university="CUZ",
                student_id="stu_free_1",
                request=make_req("dev-token-alpha"),
                current_user=user_1_prem,
            )
        )
        self.assertEqual(res_d_prem["phone_number"], "0975555555")
        self.assertEqual(res_d_prem["premium_contacts_used"], 1)
        self.assertEqual(res_d_prem["premium_contacts_limit"], 15)

        # Premium monthly anti-scraping cap (blocks after 15 distinct houses)
        for idx in range(2, 16):
            hid = f"bh_p_{idx}"
            _FAKE_DB.collection("BOARDINGHOUSES").document(hid).set({
                "name": f"House {idx}",
                "location": "Kalingalinga",
                "singleroom": "available",
                "phone_number": f"0970000{idx:03d}",
            })
            res_p = asyncio.run(
                home_user_routes.get_landlord_phone(
                    id=hid,
                    university="CUZ",
                    student_id="stu_free_1",
                    request=make_req("dev-token-alpha"),
                    current_user=user_1_prem,
                )
            )
            self.assertEqual(res_p["premium_contacts_used"], idx)

        _FAKE_DB.collection("BOARDINGHOUSES").document("bh_p_16").set({
            "name": "House 16",
            "location": "Kalingalinga",
            "singleroom": "available",
            "phone_number": "0970000016",
        })
        res_cap = asyncio.run(
            home_user_routes.get_landlord_phone(
                id="bh_p_16",
                university="CUZ",
                student_id="stu_free_1",
                request=make_req("dev-token-alpha"),
                current_user=user_1_prem,
            )
        )
        self.assertEqual(res_cap.status_code, 429)
        self.assertEqual(json.loads(res_cap.body.decode("utf-8"))["reason"], "premium_limit_reached")

        # Quote endpoint includes live contact quota counters
        q_cap = payment_orchestrator.get_subscription_quote("stu_free_1", "CUZ")
        self.assertEqual(q_cap["free_contacts_used"], 3)
        self.assertEqual(q_cap["free_contacts_limit"], 3)
        self.assertEqual(q_cap["free_contacts_remaining"], 0)
        self.assertEqual(q_cap["premium_contacts_used"], 15)
        self.assertEqual(q_cap["premium_contacts_remaining"], 0)
        self.assertIn("bh_a", q_cap["free_contact_houses"])


if __name__ == "__main__":
    unittest.main()
