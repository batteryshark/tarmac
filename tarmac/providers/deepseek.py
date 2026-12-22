"""Prepaid API balance: https://api-docs.deepseek.com/api/get-user-balance/"""
from contextlib import closing
from datetime import datetime
from http.client import HTTPSConnection
import json
import os
from pathlib import Path

from ..models import Credit, ProviderError, Snapshot, iso
from ._io import number

source = "deepseek"
KEY_FILE = "TARMAC_DEEPSEEK_KEY_FILE"
MAX_KEY_FILE = 4096
MAX_RESPONSE = 64 * 1024


def key_file() -> str:
    return os.environ.get(KEY_FILE, "").strip()


def _read_key() -> str:
    path = key_file()
    if not path:
        raise ProviderError(f"DeepSeek not configured: set {KEY_FILE}")
    try:
        with Path(path).open("rb") as file:
            contents = file.read(MAX_KEY_FILE + 1)
        key = contents.decode("ascii").strip()
    except (OSError, UnicodeError):
        raise ProviderError("cannot read DeepSeek key file") from None
    if len(contents) > MAX_KEY_FILE or not key or any(not ("!" <= c <= "~") for c in key):
        raise ProviderError("invalid DeepSeek key")
    return key


def fetch(now: datetime) -> Snapshot:
    key = _read_key()
    # Direct HTTPS: no environment proxies, redirect handling or alternate hosts.
    with closing(HTTPSConnection("api.deepseek.com", timeout=20)) as conn:
        conn.request("GET", "/user/balance", headers={"Authorization": f"Bearer {key}"})
        with conn.getresponse() as response:
            if response.status != 200:
                raise ProviderError(f"DeepSeek HTTP {response.status}")
            body = response.read(MAX_RESPONSE + 1)
    if len(body) > MAX_RESPONSE:
        raise ProviderError("unexpected DeepSeek response size")
    try:
        return parse(json.loads(body), now)
    except json.JSONDecodeError:
        raise ProviderError("invalid JSON from DeepSeek") from None


def parse(payload: dict, now: datetime) -> Snapshot:
    infos = payload.get("balance_infos")
    if not isinstance(infos, list) or not infos:
        raise ProviderError("missing DeepSeek balances")
    # As in the original adapter, prefer USD; never sum different currencies.
    info = next((row for row in infos if row.get("currency") == "USD"), infos[0])
    currency = info.get("currency")
    if currency not in ("USD", "CNY"):
        raise ProviderError("unexpected DeepSeek currency")
    credit = Credit(
        id="prepaid",
        label="Prepaid balance",
        balance=number(info["total_balance"]),
        unit=currency,
    )
    return Snapshot(source, "ok", iso(now), origin="DeepSeek API", credits=[credit])
