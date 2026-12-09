#utilis/token_utilis
from datetime import datetime, timedelta
import secrets
import threading
import time
from typing import Dict, Optional
import jwt
from CUZ.core.config import SECRET_KEY

_REDIRECT_TOKENS: Dict[str, dict] = {}
_REDIRECT_LOCK = threading.Lock()


def create_yango_redirect_token(target_url: str, ttl_seconds: int = 300, max_uses: int = 5) -> str:
    """Store a short-lived opaque token mapping to the real Yango route URL."""
    now = time.time()
    token = secrets.token_urlsafe(24)
    with _REDIRECT_LOCK:
        expired = [k for k, v in _REDIRECT_TOKENS.items() if v["exp"] <= now]
        for k in expired:
            _REDIRECT_TOKENS.pop(k, None)
        _REDIRECT_TOKENS[token] = {
            "url": target_url,
            "exp": now + ttl_seconds,
            "uses": 0,
            "max_uses": max_uses,
        }
    return token


def resolve_yango_redirect_token(token: str) -> Optional[str]:
    """Resolve and consume an opaque redirect token if valid and unexpired."""
    if not token:
        return None
    now = time.time()
    with _REDIRECT_LOCK:
        entry = _REDIRECT_TOKENS.get(token)
        if not entry:
            return None
        if entry["exp"] <= now or entry["uses"] >= entry["max_uses"]:
            _REDIRECT_TOKENS.pop(token, None)
            return None
        entry["uses"] += 1
        target_url = entry["url"]
        if entry["uses"] >= entry["max_uses"]:
            _REDIRECT_TOKENS.pop(token, None)
        return target_url


def build_opaque_yango_response(links: dict, ttl_seconds: int = 300, max_uses: int = 5) -> dict:
    """Wrap raw Yango URLs behind opaque server-side redirect paths."""
    app_token = create_yango_redirect_token(links["app_link"], ttl_seconds=ttl_seconds, max_uses=max_uses)
    lite_token = create_yango_redirect_token(links["lite_link"], ttl_seconds=ttl_seconds, max_uses=max_uses)
    return {
        "link": f"/r/{app_token}",
        "app_link": f"/r/{app_token}",
        "lite_link": f"/r/{lite_token}",
        "browser_link": f"/r/{app_token}",
        "service": "yango",
        "secure": True,
    }


def generate_location_token(data: dict, expires_in_minutes: int = 10):
    payload = data.copy()
    payload["exp"] = datetime.utcnow() + timedelta(minutes=expires_in_minutes)
    return jwt.encode(payload, SECRET_KEY, algorithm="HS256")


def decode_location_token(token: str):
    try:
        return jwt.decode(token, SECRET_KEY, algorithms=["HS256"])
    except jwt.ExpiredSignatureError:
        return None
    except jwt.InvalidTokenError:
        return None
