"""A disposable proxy hop for Flask tests. No networking or real credentials."""
import secrets
import socket
from pathlib import Path
from types import SimpleNamespace

HOST = "manager.example.test"
MANAGER = "https://" + HOST
APP_ORIGIN = MANAGER + ":9441"
PROXY_KEY = secrets.token_urlsafe(32)


def protected_env(temp_path: Path) -> dict[str, str]:
    directory = Path(temp_path) / "test-secrets"
    directory.mkdir(mode=0o700, exist_ok=True)
    result = {
        "EDSCANNER_ACCESS_MODE": "usermgr",
        "USERMGR_ORIGIN": MANAGER,
        "EDSCANNER_ORIGIN": APP_ORIGIN,
        "EDSCANNER_DISABLE_WORKER": "1",
    }
    for name, value in (("PROXY", PROXY_KEY), ("RECHECK", secrets.token_urlsafe(32))):
        path = directory / name
        path.write_text(value, encoding="ascii")
        path.chmod(0o600)
        result[f"EDSCANNER_{name}_KEY_FILE"] = str(path)
    return result


def request_options(actor) -> dict:
    return {
        "base_url": APP_ORIGIN + "/edscanner/",
        "headers": {
            "X-EdScanner-Proxy": PROXY_KEY,
            "X-UserMgr-Id": actor.user_id,
            "X-UserMgr-Session": actor.session_id,
            "X-UserMgr-App": actor.app_id,
            "X-UserMgr-Role": actor.role,
            "X-Forwarded-Proto": "https",
            "X-Forwarded-Prefix": "/edscanner",
            "Origin": APP_ORIGIN,
        },
        "environ_overrides": {"gunicorn.socket": SimpleNamespace(family=socket.AF_UNIX)},
    }
