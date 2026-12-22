"""Small read helpers shared by the adapters."""
import json
import math
import urllib.error
import urllib.request
from pathlib import Path

from ..models import ProviderError

# Missing fields, wrong JSON types, invalid numbers/dates and deeply nested JSON.
MALFORMED_DATA = (KeyError, AttributeError, TypeError, ValueError, OverflowError, RecursionError)


class NoRedirect(urllib.request.HTTPRedirectHandler):
    """Neither forward credentials nor trust usage from a second request."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def read_json_file(path: Path) -> dict:
    try:
        data = json.loads(path.read_text())
    except (OSError, ValueError) as err:
        raise ProviderError(f"cannot read sign-in: {type(err).__name__}") from None
    if not isinstance(data, dict):
        raise ProviderError("cannot read sign-in: expected JSON object")
    return data


def get_json(url: str, headers: dict[str, str]) -> dict:
    """GET a JSON object. Error text carries the HTTP status only, never the body."""
    request = urllib.request.Request(url, headers=headers)
    opener = urllib.request.build_opener(NoRedirect())
    try:
        with opener.open(request, timeout=20) as response:
            body = response.read()
    except urllib.error.HTTPError as err:
        err.close()
        raise ProviderError(f"HTTP {err.code}") from None
    except (urllib.error.URLError, TimeoutError, OSError) as err:
        raise ProviderError(f"offline: {type(err).__name__}") from None
    try:
        payload = json.loads(body)
    except ValueError:
        raise ProviderError("HTTP 200 with a non-JSON body") from None
    if not isinstance(payload, dict):
        raise shape_error(payload)
    return payload


def number(value) -> float:
    """Allow decimal strings, but not booleans or non-finite JSON numbers."""
    if isinstance(value, bool):
        raise ValueError("boolean in numeric field")
    result = float(value)
    if not math.isfinite(result):
        raise ValueError("non-finite number")
    return result


def percent(value) -> float:
    used = number(value)
    if not 0 <= used <= 100:
        raise ProviderError("unexpected shape: invalid usage percentage")
    return used


def text(value: str) -> str:
    if not isinstance(value, str) or not value.isprintable():
        raise ProviderError("unexpected shape: invalid text field")
    return value


def shape_keys(payload: dict) -> str:
    # Keep diagnostics to short field names; provider values may contain secrets.
    keys = [k for k in payload if k.isascii() and k.isidentifier() and len(k) <= 40]
    return ", ".join(sorted(keys)[:12])


def shape_error(payload) -> ProviderError:
    if not isinstance(payload, dict):
        return ProviderError(f"unexpected shape: top level is {type(payload).__name__}")
    return ProviderError("unexpected shape: keys " + shape_keys(payload))
