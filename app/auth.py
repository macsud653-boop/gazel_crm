import base64
import hashlib
import hmac
import secrets
from typing import Optional

SECRET_KEY = "gazel-crm-local-secret-key-change-if-needed"


def hash_password(password: str) -> str:
    salt = secrets.token_hex(16)
    dk = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt.encode("utf-8"), 100_000)
    return f"{salt}${dk.hex()}"


def verify_password(password: str, stored_hash: str) -> bool:
    try:
        salt, hex_hash = stored_hash.split("$", 1)
        dk = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt.encode("utf-8"), 100_000)
        return hmac.compare_digest(dk.hex(), hex_hash)
    except Exception:
        return False


def create_session_token(user_id: int) -> str:
    payload = str(user_id).encode("utf-8")
    sig = hmac.new(SECRET_KEY.encode("utf-8"), payload, hashlib.sha256).hexdigest()
    raw = f"{user_id}:{sig}".encode("utf-8")
    return base64.urlsafe_b64encode(raw).decode("utf-8")


def verify_session_token(token: Optional[str]) -> Optional[int]:
    if not token:
        return None
    try:
        raw = base64.urlsafe_b64decode(token.encode("utf-8")).decode("utf-8")
        user_id_str, sig = raw.split(":", 1)
        expected_sig = hmac.new(SECRET_KEY.encode("utf-8"), user_id_str.encode("utf-8"), hashlib.sha256).hexdigest()
        if hmac.compare_digest(sig, expected_sig):
            return int(user_id_str)
    except Exception:
        return None
    return None
