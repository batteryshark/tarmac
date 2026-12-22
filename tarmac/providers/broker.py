"""Read-only action calls to the configured broker."""
import json
import os
from pathlib import Path
import urllib.error
import urllib.request

from ..models import ProviderError
from ._io import NoRedirect

TOKEN_FILE = Path.home() / ".config" / "tarmac" / "broker.token"
TIMEOUT = 40.0


def _token_path() -> Path:
    override = os.environ.get("TARMAC_BROKER_TOKEN_FILE")
    return Path(override) if override else TOKEN_FILE


def call(action: str) -> dict:
    """Call one read-only broker action without proxies or redirects."""
    base_url = os.environ.get("TARMAC_BROKER_URL", "").strip().rstrip("/")
    if not base_url:
        raise ProviderError("broker not configured: set TARMAC_BROKER_URL")

    path = _token_path()
    try:
        token = path.read_text(encoding="utf-8").strip()
    except (OSError, UnicodeError):
        # A token pasted into the file setting would otherwise become a diagnostic.
        raise ProviderError("missing broker token") from None
    if not token or any(not ("!" <= c <= "~") for c in token):
        raise ProviderError("invalid broker token")

    url = f"{base_url}/v1/actions/{action}"
    req = urllib.request.Request(
        url,
        method="POST",
        data=b'{"arguments":{}}',
        headers={
            "Accept": "application/json",
            "Content-Type": "application/json",
            "Authorization": f"Bearer {token}",
            "User-Agent": "tarmac/2",
        },
    )
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), NoRedirect())
    try:
        with opener.open(req, timeout=TIMEOUT) as resp:
            body = json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        exc.close()
        raise ProviderError(f"broker HTTP {exc.code}") from None
    except OSError as exc:  # Includes URLError and TimeoutError; their text may contain secrets.
        raise ProviderError(f"broker unreachable: {type(exc).__name__}") from None
    except ValueError as exc:
        raise ProviderError("broker returned non-JSON") from exc

    result = body.get("result") if isinstance(body, dict) and "result" in body else body
    if not isinstance(result, dict):
        raise ProviderError("broker returned unexpected usage shape")
    return result
