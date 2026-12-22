"""Codex / ChatGPT usage.

Fresh telemetry written by the local `codex` CLI wins, because reading it costs
nothing. Otherwise the ChatGPT usage endpoint is read with the existing sign-in;
only that endpoint reports banked resets.
"""
import json
import os
import re
import stat
import sys
from datetime import date, datetime, timedelta
from io import BytesIO
from itertools import islice
from pathlib import Path

from ..models import Credit, ProviderError, Snapshot, Window, from_epoch, iso, parse_iso, utcnow
from ._io import MALFORMED_DATA, get_json, number, percent, read_json_file, shape_error, text

source = "codex"
CODEX_HOME = Path.home() / ".codex"
URL = "https://chatgpt.com/backend-api/wham/usage"
TELEMETRY_MAX_AGE = timedelta(minutes=10)
ROLLOUT_TAIL_BYTES = 1024 * 1024
KNOWN_WINDOWS = {18000: ("five_hour", "5-hour session", "session"), 604800: ("weekly", "Weekly", "weekly")}


class NamedAccount:
    def __init__(self, name: str):
        self.source = f"codex:{name}"
        self.home = Path.home() / f".codex-{name}"

    def fetch(self, now: datetime) -> Snapshot:
        # Check at refresh, not registration: a missing home may come back, or
        # a directory may have been replaced while the server was running.
        if not self.home.is_dir():
            raise ProviderError("named Codex home unavailable; check TARMAC_CODEX_ACCOUNT")
        for part in (".", "sessions", "auth.json"):
            path = self.home / part
            if path.is_symlink():
                raise ProviderError("named Codex home, sessions and sign-in must not be symlinks")
            try:
                if path.samefile(CODEX_HOME / part):
                    raise ProviderError("use a separate Codex home, sessions and sign-in")
            except FileNotFoundError:
                pass  # Missing inputs aren't aliases; telemetry and auth are alternatives.
        return _fetch(self.home, self.source, now)


def extra_account() -> NamedAccount | None:
    name = os.environ.get("TARMAC_CODEX_ACCOUNT")
    if not name:
        return None
    if not re.fullmatch(r"[a-z][a-z0-9-]{0,15}", name):
        print("Ignoring invalid TARMAC_CODEX_ACCOUNT; use a short name like work.", file=sys.stderr)
        return None
    return NamedAccount(name)


def fetch(now: datetime) -> Snapshot:
    return _fetch(CODEX_HOME, source, now)


def _fetch(home: Path, key: str, now: datetime) -> Snapshot:
    try:
        local = read_telemetry(home / "sessions", isolated=key != source, now=now)
        if local:
            observed_at, rate_limits = local
            return parse_telemetry(rate_limits, observed_at, key)
    except (OSError, ProviderError, *MALFORMED_DATA):
        # Local telemetry is optional. A partial session must not block the endpoint.
        pass
    auth = home / "auth.json"
    if key != source and not auth.is_file():
        raise ProviderError("no Codex sign-in found")
    tokens = read_json_file(auth).get("tokens")
    if not isinstance(tokens, dict) or not tokens.get("access_token"):
        raise ProviderError("no Codex sign-in found")
    payload = get_json(URL, {
        "Authorization": f"Bearer {text(tokens['access_token'])}",
        "ChatGPT-Account-Id": text(tokens.get("account_id", "")),
        "User-Agent": "codex-cli",
    })
    return parse_usage(payload, now, key)


def _session_days(sessions: Path, today: date):
    """Newest first, without descending through links or assuming consecutive days."""
    def directories(parent: Path, digits: int):
        for path in sorted(parent.glob("[0-9]" * digits), reverse=True):
            if not path.is_symlink() and path.is_dir():
                yield path

    for year in directories(sessions, 4):
        for month in directories(year, 2):
            for day in directories(month, 2):
                try:
                    started = date(int(year.name), int(month.name), int(day.name))
                except ValueError:
                    continue
                if started <= today:
                    yield day


def _rollout_tail(path: Path) -> bytes:
    """Read at most one MiB of complete rows per rollout, not its whole history."""
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            return b""
        # Include the preceding byte so a row exactly on the boundary survives.
        size = min(info.st_size, ROLLOUT_TAIL_BYTES + 1)
        tail = os.pread(fd, size, info.st_size - size)
        if info.st_size > ROLLOUT_TAIL_BYTES:
            return tail.partition(b"\n")[2]
        return tail
    finally:
        os.close(fd)


def read_telemetry(
    sessions: Path, *, isolated: bool = False, now: datetime | None = None
) -> tuple[datetime, dict] | None:
    """Choose by event time: unrelated appends change mtime, even on old runs."""
    if sessions.is_symlink() or (isolated and sessions.parent.is_symlink()):
        return None
    now = now or utcnow()
    oldest = now - TELEMETRY_MAX_AGE
    latest = None
    days = islice(_session_days(sessions, now.date()), 2)
    files = (path for day in days for path in sorted(day.glob("*.jsonl")))
    for path in files:
        try:
            tail = _rollout_tail(path)
        except OSError:
            continue  # A vanished or linked file must not hide other rollouts.
        for line in BytesIO(tail):
            if b'"rate_limits"' not in line:
                continue
            try:
                row = json.loads(line)
                observed = parse_iso(row["timestamp"])
                if not oldest <= observed <= now or (latest and observed < latest[0]):
                    continue
                payload = row["payload"]
                if row.get("type", "event_msg") != "event_msg":
                    continue
                if payload.get("type", "token_count") != "token_count":
                    continue
                limits = payload["rate_limits"]
                parse_telemetry(limits, observed)  # Validate before displacing a usable reading.
                latest = observed, limits
            except (OSError, ProviderError, *MALFORMED_DATA):
                continue  # Bad reading or a partial append.
    return latest


def parse_telemetry(rate_limits: dict, observed_at: datetime, key: str = source) -> Snapshot:
    windows = []
    for block in (rate_limits.get("primary"), rate_limits.get("secondary")):
        if block is None:
            continue
        minutes = block["window_minutes"]
        if type(minutes) is not int:
            raise shape_error(block)
        windows.append(_window(minutes * 60, block["used_percent"], block.get("resets_at")))
    credits = _credits(rate_limits.get("credits"))
    if not windows and not _has_balance(credits):
        raise shape_error(rate_limits)
    return Snapshot(key, "ok", iso(observed_at), origin="codex session telemetry",
                    plan=_plan(rate_limits), windows=windows, credits=credits)


def parse_usage(payload: dict, now: datetime, key: str = source) -> Snapshot:
    rate_limit = payload.get("rate_limit")
    if rate_limit is not None and not isinstance(rate_limit, dict):
        raise shape_error(payload)
    windows = _usage_windows(rate_limit or {}, "")
    for extra in payload.get("additional_rate_limits") or []:
        windows += _usage_windows(extra.get("rate_limit") or {}, text(extra.get("limit_name") or "extra"))
    banked = (payload.get("rate_limit_reset_credits") or {}).get("available_count")
    if banked is not None and (type(banked) is not int or banked < 0):
        raise shape_error(payload)
    credits = _credits(payload.get("credits"))
    if not windows and banked is None and not _has_balance(credits):
        raise shape_error(payload)
    return Snapshot(key, "ok", iso(now), origin="chatgpt usage endpoint",
                    plan=_plan(payload), windows=windows,
                    credits=credits, banked_resets=banked)


def _plan(payload: dict) -> str | None:
    return text(payload["plan_type"]) if payload.get("plan_type") is not None else None


def _usage_windows(rate_limit: dict, bucket: str) -> list[Window]:
    windows = []
    for block in (rate_limit.get("primary_window"), rate_limit.get("secondary_window")):
        if block:
            window = _window(block["limit_window_seconds"], block["used_percent"], block.get("reset_at"))
            if bucket:
                window = Window(f"{bucket}_{window.id}", f"{bucket} {window.label}", "model",
                                window.used_pct, window.resets_at)
            windows.append(window)
    return windows


def _window(seconds: int, used: float, reset_epoch: float | None) -> Window:
    if type(seconds) is not int or seconds <= 0:
        raise ProviderError("unexpected shape: invalid window duration")
    hours = seconds // 3600
    key, label, kind = KNOWN_WINDOWS.get(seconds, (f"window_{hours}h", f"{hours}-hour window", "model"))
    return Window(key, label, kind, percent(used), from_epoch(number(reset_epoch)) if reset_epoch else None)


def _has_balance(credits: list[Credit]) -> bool:
    return any(c.balance is not None for c in credits)


def _credits(block: dict | None) -> list[Credit]:
    """Purchased credits: kept apart from subscription headroom."""
    if not block or not block.get("has_credits") or block.get("unlimited"):
        return []
    try:
        balance = number(block["balance"])
    except (KeyError, TypeError, ValueError, OverflowError):
        return [Credit("credits", "Credits", None, detail="balance not numeric")]
    return [Credit("credits", "Credits", balance)]
