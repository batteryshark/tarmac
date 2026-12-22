"""Antigravity / Gemini usage via `agy usage --json`.

Runs `agy usage --json` directly (no PTY scraping). On headless Linux hosts
where no desktop D-Bus secret service is running, setting `SSH_CONNECTION=1`
instructs `agy` to read its file-backed unified OAuth token cleanly.
"""
from datetime import datetime
import json
import os
from pathlib import Path
import shutil
import subprocess

from .. import state
from ..models import Credit, ProviderError, Snapshot, Window, iso, parse_iso
from ._io import number, shape_error, shape_keys, text
from .spend import active_grant

source = "antigravity"
TIMEOUT = 20.0
# agy uses the 3p bucket family for the shared Claude + GPT allowance.
QUOTA_GROUPS = {
    "gemini-weekly": "gemini",
    "gemini-5h": "gemini",
    "3p-weekly": "claude_gpt",
    "3p-5h": "claude_gpt",
}


def find_agy() -> str:
    found = shutil.which("agy")
    if found:
        return found
    local = Path.home() / ".local" / "bin" / "agy"
    if local.is_file():
        return str(local)
    raise ProviderError("agy CLI not found")


def fetch(now: datetime) -> Snapshot:
    binary = find_agy()
    env = dict(os.environ)
    env.setdefault("SSH_CONNECTION", "1")
    env["BROWSER"] = "true"
    try:
        res = subprocess.run(
            [binary, "usage", "--json"],
            capture_output=True, text=True, env=env, timeout=TIMEOUT, check=False,
        )
    except subprocess.TimeoutExpired as exc:
        raise ProviderError("agy usage timed out") from exc
    except OSError as exc:
        raise ProviderError(f"could not run agy: {type(exc).__name__}") from None

    combined = (res.stdout or "") + "\n" + (res.stderr or "")
    if "Please sign in" in combined:
        raise ProviderError("agy is not signed in")
    if res.returncode != 0:
        raise ProviderError(f"agy usage exited {res.returncode}")

    try:
        payload = json.loads(res.stdout)
    except ValueError as exc:
        raise ProviderError("agy usage returned non-JSON output") from exc
    return parse(payload, now)


def parse(payload: dict, now: datetime) -> Snapshot:
    if not isinstance(payload, dict) or payload.get("status") != "SUCCESS":
        raise shape_error(payload)
    data = (payload.get("command") or {}).get("data") or {}
    groups = data.get("groups")
    if not isinstance(groups, list) or not groups:
        raise shape_error(payload)

    windows = []
    for group in groups:
        gname = (group.get("name") or "").strip()
        for bucket in group.get("buckets") or []:
            rem = bucket.get("remaining_fraction")
            if type(rem) not in (int, float) or not 0 <= rem <= 1:
                raise shape_error(bucket)
            used = (1.0 - rem) * 100.0
            span = text(bucket.get("window") or "window")
            bid = text(bucket.get("id") or f"{gname}_{span}")
            bname = (bucket.get("name") or bucket.get("window") or bid).replace(" Remaining", "")
            label = text(f"{gname} {bname}".strip())
            win_kind = "session" if span == "5h" else "weekly" if span == "weekly" else "model"
            reset_raw = bucket.get("reset_time")
            resets_at = iso(parse_iso(reset_raw)) if reset_raw else None
            quota_group = QUOTA_GROUPS.get(bid)
            windows.append(Window(bid, label, win_kind, round(used, 2), resets_at, group=quota_group))

    if not windows:
        raise shape_error(payload)
    credits = _parse_credits(data)
    if not credits:
        grant = state.load_grants().get(source)
        if grant is not None:
            try:
                amount, _, exp = active_grant(source, grant, now)
            except ProviderError as err:
                # The manual balance is independent of the observed quota windows.
                credits.append(Credit("ai_credits", "AI credits", None, detail=str(err)))
            else:
                note = f"manual grant · {grant['note']}" if grant.get("note") else "manual grant"
                credits.append(Credit("ai_credits", "AI credits", amount,
                                      unit=grant.get("unit", "credits"), expires_at=exp, detail=note))
    return Snapshot(source, "ok", iso(now), origin="agy usage --json", windows=windows, credits=credits)


def _parse_credits(data: dict) -> list[Credit]:
    """Parse AI credits if `agy usage --json` exposes them in future releases."""
    out = []
    for key in ("credits", "ai_credits", "g1_credits"):
        block = data.get(key)
        if block is None:
            continue
        if type(block) in (int, float):
            out.append(Credit("ai_credits", "AI credits", number(block), unit="credits"))
        elif isinstance(block, dict):
            val = block.get("remaining", block.get("balance", block.get("available")))
            bal = number(val) if type(val) in (int, float) else None
            exp_raw = block.get("expires_at") or block.get("reset_time")
            exp = iso(parse_iso(exp_raw)) if exp_raw else None
            detail = None if bal is not None else f"unparsed keys: {shape_keys(block)}"
            out.append(Credit("ai_credits", "AI credits", bal, unit=text(block.get("unit") or "credits"),
                              expires_at=exp, detail=detail))
        else:
            out.append(Credit("ai_credits", "AI credits", None, detail="unparsed credits"))
    return out
