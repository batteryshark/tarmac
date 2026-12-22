"""Turn snapshots into an advisory runway: what to burn first, what to protect.

Urgency values: spare, tight, exhausted, ok, unknown, paid. Advice only; nothing
here blocks or reserves work.
"""
from datetime import datetime, timedelta

from .models import WINDOW_SECONDS, Credit, Snapshot, Window, parse_iso

TIGHT_PCT = 80.0
SPARE_UNUSED_PCT = 20.0
ORDER = ("spare", "exhausted", "tight", "paid", "ok", "unknown")


def classify_window(window: Window, now: datetime, horizon: timedelta) -> tuple[str, str]:
    if window.used_pct is None:
        return "unknown", "usage not reported"
    resets = parse_iso(window.resets_at) if window.resets_at else None
    if resets and resets <= now:
        return "unknown", "window has reset since it was observed"
    if window.used_pct >= 100:
        return "exhausted", "limit reached"
    if window.used_pct >= TIGHT_PCT:
        return "tight", f"{100 - window.used_pct:.0f}% left"
    if resets and resets - now <= horizon:
        unused = 100 - projected_use(window, resets, now)
        if unused >= SPARE_UNUSED_PCT:
            return "spare", f"about {unused:.0f}% will go unused at reset"
    return "ok", f"{100 - window.used_pct:.0f}% left"


def projected_use(window: Window, resets: datetime, now: datetime) -> float:
    """Usage at reset if the burn so far continues at the same rate."""
    length = WINDOW_SECONDS.get(window.kind)
    elapsed = length - (resets - now).total_seconds() if length else 0
    if elapsed <= 0:
        return window.used_pct
    return min(100.0, window.used_pct * length / elapsed)


def classify_credit(credit: Credit, now: datetime, horizon: timedelta) -> tuple[str, str]:
    detail = credit.display_detail
    suffix = f" · {detail}" if detail else ""
    if credit.balance is None:
        return "unknown", detail or "balance not readable"
    if credit.balance <= 0:
        return "exhausted", f"no balance left{suffix}"
    if not credit.expires_at:
        return "paid", f"spending this costs money{suffix}"
    expires = parse_iso(credit.expires_at)
    if expires <= now:
        return "exhausted", f"expired{suffix}"
    if expires - now <= horizon:
        return "spare", f"expires soon{suffix}"
    return "ok", f"expires later{suffix}"


def advise(snapshots: dict[str, Snapshot], prefs: list[dict], now: datetime, horizon_hours: float = 48) -> dict:
    horizon = timedelta(hours=horizon_hours)
    rows = []
    for snap in snapshots.values():
        if snap.status != "ok":
            rows.append(_row(snap.source, "source", snap.source, "unknown", snap.detail or "not read"))
            continue
        for window in snap.windows:
            urgency, reason = classify_window(window, now, horizon)
            rows.append(_row(snap.source, window.id, window.label, urgency, reason,
                             used_pct=window.used_pct, deadline=window.resets_at))
        for credit in snap.credits:
            urgency, reason = classify_credit(credit, now, horizon)
            rows.append(_row(snap.source, credit.id, credit.label, urgency, reason,
                             balance=credit.balance, unit=credit.unit, deadline=credit.expires_at))
        if snap.banked_resets:
            rows.append(_row(snap.source, "banked_resets", "Banked resets", "ok",
                             f"{snap.banked_resets} reset(s) held in reserve", count=snap.banked_resets))
    for row in rows:
        row["hours_left"] = _hours_left(row["deadline"], now)
        row["preferred"] = [p["id"] for p in prefs
                            if p["source"] == row["source"] and p["window"] in (None, row["id"])]
    rows.sort(key=lambda r: (ORDER.index(r["urgency"]), r["hours_left"] if r["hours_left"] is not None else 1e9))
    return {"generated_at": now.isoformat(timespec="seconds"), "horizon_hours": horizon_hours,
            "items": rows, "preferences": prefs}


def _row(source: str, item_id: str, label: str, urgency: str, reason: str, **extra) -> dict:
    return {"source": source, "id": item_id, "label": label, "urgency": urgency,
            "reason": reason, "deadline": None, **extra}


def _hours_left(deadline: str | None, now: datetime) -> float | None:
    if not deadline:
        return None
    return round((parse_iso(deadline) - now).total_seconds() / 3600, 1)
