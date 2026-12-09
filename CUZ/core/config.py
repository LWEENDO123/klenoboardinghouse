# file: CUZ/ADMIN/core/config.py
import os
import logging
from CUZ.core.firebase import db   # adjust import path if needed

# ==============================
# University Clusters
# ==============================
# Define clusters of universities that share the same region.
# This can later be loaded dynamically from Firestore if needed.
CLUSTERS = {
    "UNZAM": ["UNZAM", "CHRESO", "UNILUS"],
    "UNZA": ["UNZAM", "CHRESO", "UNILUS"],
    "CHRESO": ["UNZAM", "CHRESO", "UNILUS"],
    "UNILUS": ["UNZAM", "CHRESO", "UNILUS"],
    "CUZ": ["CUZ"],  # standalone
}

UNIVERSITY_ALIASES = {
    "CUZ": ["CUZ", "CUZM", "CUZMED"],
    "CUZM": ["CUZM", "CUZ", "CUZMED"],
    "CUZMED": ["CUZMED", "CUZM", "CUZ"],
    "UNZAM": ["UNZAM", "UNZM", "UNZA"],
    "UNZA": ["UNZAM", "UNZM", "UNZA"],
    "UNZM": ["UNZM", "UNZAM", "UNZA"],
    "UNILUS": ["UNILUS", "UNILUSM"],
    "UNILUSM": ["UNILUSM", "UNILUS"],
    "CHRESO": ["CHRESO"],
    "CBU": ["CBU"],
}

CANONICAL_UNIVERSITY = {
    "CUZ": "CUZ",
    "CUZM": "CUZ",
    "CUZMED": "CUZ",
    "UNZAM": "UNZAM",
    "UNZA": "UNZAM",
    "UNZM": "UNZAM",
    "UNILUS": "UNILUS",
    "UNILUSM": "UNILUS",
    "CHRESO": "CHRESO",
    "CBU": "CBU",
}


def canonical_university(code: str) -> str:
    """Normalize a stored university variant to the student-facing campus code."""
    clean = str(code or "").strip().upper()
    return CANONICAL_UNIVERSITY.get(clean, clean)


def resolve_notification_universities(universities, expand_cluster: bool = True) -> list[str]:
    """Resolve raw university codes into deduplicated canonical target campuses (optionally cluster-expanded)."""
    if isinstance(universities, str):
        raw_list = [universities]
    else:
        raw_list = list(universities or [])

    resolved: list[str] = []
    for raw in raw_list:
        canon = canonical_university(raw)
        if not canon:
            continue
        targets = CLUSTERS.get(canon, [canon]) if expand_cluster else [canon]
        for t in targets:
            ct = canonical_university(t)
            if ct and ct not in resolved:
                resolved.append(ct)
    return resolved


def expand_university_aliases(values) -> list[str]:
    """Expand campus codes to known Firestore variants while preserving order (max 10)."""
    seen: list[str] = []
    for raw in values or []:
        code = str(raw or "").strip().upper()
        if not code:
            continue
        for candidate in UNIVERSITY_ALIASES.get(code, [code]):
            if candidate not in seen:
                seen.append(candidate)
                if len(seen) >= 10:
                    return seen
    return seen

# ==============================
# Security Settings
# ==============================
logger = logging.getLogger("core.config")

# ✅ In production, load from environment variables
SECRET_KEY = os.getenv("SECRET_KEY")  # no fallback here, force Firestore if missing
ALGORITHM = os.getenv("JWT_ALGORITHM", "HS256")
ACCESS_TOKEN_EXPIRE_MINUTES = int(os.getenv("ACCESS_TOKEN_EXPIRE_MINUTES", "30"))
REFRESH_TOKEN_EXPIRE_DAYS = int(os.getenv("REFRESH_TOKEN_EXPIRE_DAYS", "7"))

def get_secret_key() -> str:
    """
    Lazy-load stable JWT secret key from Firestore CONFIG/jwt if not set in env.
    """
    global SECRET_KEY
    if not SECRET_KEY:
        cfg_ref = db.collection("CONFIG").document("jwt")
        snap = cfg_ref.get()
        if not snap.exists:
            raise RuntimeError("Missing CONFIG/jwt document in Firestore")

        data = snap.to_dict() or {}
        key = data.get("SECRET_KEY")
        if not key or len(key) < 32:
            raise RuntimeError("Invalid or missing SECRET_KEY in Firestore CONFIG/jwt")

        SECRET_KEY = key
        logger.info("Loaded SECRET_KEY from Firestore")
    return SECRET_KEY
