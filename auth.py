import hashlib, hmac, json
from datetime import datetime, timezone
from urllib.parse import parse_qsl
from config import BOT_TOKEN

def validate_init_data(init_data: str) -> dict | None:
    if not init_data:
        return None
    try:
        parsed = dict(parse_qsl(init_data, strict_parsing=True))
    except ValueError:
        return None
    received_hash = parsed.pop("hash", None)
    if not received_hash:
        return None
    data_check_string = "\n".join(f"{k}={v}" for k, v in sorted(parsed.items()))
    secret_key = hmac.new(b"WebAppData", BOT_TOKEN.encode(), hashlib.sha256).digest()
    computed = hmac.new(secret_key, data_check_string.encode(), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(computed, received_hash):
        return None
    auth_date = int(parsed.get("auth_date", "0") or 0)
    if auth_date and datetime.now(timezone.utc).timestamp() - auth_date > 86400 * 2:
        return None
    return parsed

def get_user_from_init_data(init_data: str) -> dict | None:
    parsed = validate_init_data(init_data)
    if not parsed or "user" not in parsed:
        return None
    try:
        return json.loads(parsed["user"])
    except Exception:
        return None
