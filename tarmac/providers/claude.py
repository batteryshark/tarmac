"""Claude usage from Anthropic's OAuth usage endpoint, with Claude Code's own token."""
from datetime import datetime
from pathlib import Path

from ..models import Credit, ProviderError, Snapshot, Window, iso, parse_iso
from ._io import get_json, number, percent, read_json_file, shape_error, shape_keys, text

source = "claude"
CREDENTIALS = Path.home() / ".claude" / ".credentials.json"
URL = "https://api.anthropic.com/api/oauth/usage"
TOP_WINDOWS = (("five_hour", "5-hour session", "session"), ("seven_day", "Weekly", "weekly"))
UNPARSED_CREDIT_KEYS = ("promo_credits",)


def fetch(now: datetime) -> Snapshot:
    oauth = read_json_file(CREDENTIALS).get("claudeAiOauth")
    if not isinstance(oauth, dict) or not oauth.get("accessToken"):
        raise ProviderError("no Claude Code sign-in found")
    payload = get_json(URL, {
        "Authorization": f"Bearer {text(oauth['accessToken'])}",
        "anthropic-beta": "oauth-2025-04-20",
    })
    snapshot = parse(payload, now)
    if oauth.get("subscriptionType") is not None:
        snapshot.plan = text(oauth["subscriptionType"])
    return snapshot


def parse(payload: dict, now: datetime) -> Snapshot:
    if not all(key in payload for key, _, _ in TOP_WINDOWS):
        raise shape_error(payload)
    windows = []
    for key, label, kind in TOP_WINDOWS:
        block = payload[key]
        if block is None:
            # Null doesn't establish the plan or a live bucket with full capacity.
            windows.append(Window(key, f"{label} (idle)", kind, None, idle=True))
        else:
            used = block.get("utilization_precise", block.get("utilization"))
            windows.append(Window(key, label, kind, percent(used), _reset(block)))
    for limit in payload.get("limits") or []:
        if limit.get("scope"):
            name = text(limit["scope_key"])
            used = limit.get("percent_precise", limit.get("percent"))
            label = (limit["scope"].get("model") or {}).get("display_name") or name
            windows.append(Window(f"weekly_{name}", f"Weekly {text(label)}", "model", percent(used), _reset(limit)))
    # The observed OAuth response gives rollover times. The panel's reset grants
    # are a separate observation; we have no grant counts from this endpoint.
    return Snapshot(source, "ok", iso(now), origin="oauth usage endpoint",
                    windows=windows, credits=_credits(payload))


def _reset(block: dict) -> str | None:
    return iso(parse_iso(block["resets_at"])) if block.get("resets_at") else None


def _credits(payload: dict) -> list[Credit]:
    credits = []
    extra = payload.get("extra_usage") or {}
    if extra.get("is_enabled") and extra.get("monthly_limit") is not None:
        places = extra.get("decimal_places", 2)
        if type(places) is not int or places < 0:
            raise shape_error(extra)
        left = None
        if extra.get("used_credits") is not None:
            remaining = number(extra["monthly_limit"]) - number(extra["used_credits"])
            left = number(remaining / 10.0 ** places)
        credits.append(Credit("extra_usage", "Extra usage", left, text(extra.get("currency") or "USD")))
    for key in UNPARSED_CREDIT_KEYS:
        block = payload.get(key)
        if block:
            # Reported, but this shape has not been seen yet: surface it as unknown.
            keys = shape_keys(block) if isinstance(block, dict) else type(block).__name__
            credits.append(Credit(key, key.replace("_", " ").capitalize(), None, detail=f"unparsed keys: {keys}"))
    return credits
