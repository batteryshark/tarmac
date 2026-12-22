"""API credit estimates for OpenAI and Anthropic via a usage broker.

The broker holds the admin usage keys. Tarmac uses a read-only token to get
daily USD spend, then subtracts period spend from the user's configured grant.
"""
from datetime import date, datetime, time, timedelta, timezone
import math

from .. import state
from ..models import Credit, ProviderError, Snapshot, iso
from . import broker
from ._io import number


def period_spend(report: dict, start: date, today: date) -> float:
    """USD total for callers that only need the amount."""
    return _spend_with_provenance(report, start, today)[0]


def _spend_with_provenance(report: dict, start: date, today: date) -> tuple[float, bool]:
    """Sum the selected rows and track whether any were estimated, even at $0."""
    # A failed estimate leaves historical days at the top level in old
    # reports and under partial in new ones. Neither covers the period.
    # Only failures carry state; keep provider state and detail out of the cache.
    estimate = report.get("estimate", {})
    if not isinstance(estimate, dict):
        raise ProviderError("broker returned unexpected estimate shape")
    if "state" in estimate or "partial" in report:
        raise ProviderError("incomplete billing report: recent spend estimate unavailable")
    if "state" in report:
        raise ProviderError("billing report unavailable")
    if not isinstance(report.get("days"), list) or "since" not in report:
        raise ProviderError("broker returned unexpected usage shape")

    try:
        since = date.fromisoformat(report["since"])
    except (KeyError, TypeError, ValueError) as exc:
        raise ProviderError("broker report missing valid 'since' date") from exc
    if since > start:
        raise ProviderError(f"broker report starts {since}; grant starts {start}")

    # Claude's hourly list-price estimates are identified both on the daily
    # rows and by date in estimate.days. The pricing notes span the whole report.
    dates = estimate.get("days", [])
    if not isinstance(dates, list):
        raise ProviderError("broker returned unexpected estimate days")
    try:
        estimated_days = {date.fromisoformat(day) for day in dates}
    except (TypeError, ValueError) as exc:
        raise ProviderError("broker returned invalid estimate date") from exc

    total = 0.0
    estimated = False
    seen = set()
    for row in report["days"]:
        try:
            day = date.fromisoformat(row["date"])
            usd = row["usd"]
        except (KeyError, TypeError, ValueError) as exc:
            raise ProviderError("broker report has malformed day row") from exc
        if isinstance(usd, bool) or not isinstance(usd, (int, float)) or not math.isfinite(usd):
            raise ProviderError("broker report has non-numeric spend")
        if day in seen:
            raise ProviderError("broker report has duplicate day")
        seen.add(day)
        if start <= day <= today:
            flag = row.get("estimated", False)
            if not isinstance(flag, bool):
                raise ProviderError("broker returned invalid estimate flag")
            if flag or day in estimated_days:
                estimated = True
            total += float(usd)
    if any(start <= day <= today for day in estimated_days - seen):
        raise ProviderError("incomplete billing report: estimated day missing")
    # Finite daily amounts can still overflow when added.
    return round(number(total), 4), estimated


def _grant_date(grant: dict, field: str) -> date | None:
    value = grant.get(field)
    if value is None:
        return None
    try:
        day = date.fromisoformat(value)
        # fromisoformat also accepts compact dates and ISO week dates.
        if day.isoformat() == value:
            return day
    except (TypeError, ValueError):
        pass
    raise ProviderError(f"grant --{field} must be a YYYY-MM-DD date")


def validate_grant(source: str, grant: dict) -> tuple[float, date | None, date | None]:
    """Check both new CLI input and previously saved grants before using them."""
    if not isinstance(grant, dict) or not isinstance(grant.get("monthly", False), bool):
        raise ProviderError("invalid grant; replace it with `tarmac grant set`")
    try:
        amount = number(grant.get("amount"))
        if amount < 0:
            raise ValueError
    except (TypeError, ValueError, OverflowError):
        raise ProviderError("grant --amount must be a finite non-negative number") from None
    unit = grant.get("unit", "USD")
    if not isinstance(unit, str) or not unit.strip():
        raise ProviderError("grant --unit must not be empty")
    if source in (openai_api.source, anthropic_api.source) and unit.lower() != "usd":
        raise ProviderError("API spend is in USD; use --unit USD for this grant")
    start = _grant_date(grant, "start")
    expires = _grant_date(grant, "expires")
    if start and grant.get("monthly"):
        raise ProviderError("use either --monthly or --start, not both")
    if start and expires and expires < start:
        raise ProviderError("grant --expires must be on or after --start")
    return amount, start, expires


def active_grant(source: str, grant: dict, now: datetime) -> tuple[float, date, str | None]:
    """Resolve the current UTC period before reporting money or manual credits."""
    amount, start, expires = validate_grant(source, grant)
    today = now.astimezone(timezone.utc).date()
    if start and start > today:
        raise ProviderError(f"grant starts {start} UTC")
    start = start or today.replace(day=1)
    deadline = datetime.combine(expires, time(23, 59, 59), timezone.utc) if expires else None
    if deadline and now >= deadline:
        raise ProviderError(f"grant expired {expires} UTC")
    if grant.get("monthly"):
        next_month = (start + timedelta(days=32)).replace(day=1)
        reset = datetime.combine(next_month, time.min, timezone.utc)
        deadline = min(deadline, reset) if deadline else reset
    return amount, start, iso(deadline) if deadline else None


def build_snapshot(source: str, report: dict, grant: dict | None, now: datetime) -> Snapshot:
    today = now.astimezone(timezone.utc).date()
    if grant is not None:
        amount, start, expires_at = active_grant(source, grant, now)
    else:
        start = today.replace(day=1)
        amount = expires_at = None

    spent, spent_estimated = _spend_with_provenance(report, start, today)
    basis = "includes estimates" if spent_estimated else "reported spend"
    if grant is not None:
        remaining = round(max(0.0, number(amount - spent)), 2)
        note = f" · {grant['note']}" if grant.get("note") else ""
        detail = f"${spent:.2f} spent of ${amount:g} since {start} · {basis}{note}"
    else:
        remaining = None
        detail = f"${spent:.2f} spent since {start} · {basis}; set grant with `tarmac grant set {source}`"

    credit = Credit(
        id="api_credits",
        label="API credits (est.)" if grant else "API credits",
        balance=remaining,
        unit="USD",
        expires_at=expires_at,
        detail=detail,
        period_start=start.isoformat(),
        spent_usd=spent,
        spent_estimated=spent_estimated,
        grant_amount=amount,
        grant_note=grant.get("note") if grant else None,
        estimated=True if grant else None,
    )
    return Snapshot(
        source=source,
        status="ok",
        observed_at=iso(now),
        origin="broker",
        credits=[credit],
    )


def fetch_source(source: str, action: str, now: datetime) -> Snapshot:
    report = broker.call(action)
    grant = state.load_grants().get(source)
    return build_snapshot(source, report, grant, now)


class _Adapter:
    def __init__(self, source: str, action: str):
        self.source = source
        self.action = action

    def fetch(self, now: datetime) -> Snapshot:
        return fetch_source(self.source, self.action, now)


openai_api = _Adapter("openai-api", "codex.usage")
anthropic_api = _Adapter("anthropic-api", "claude.usage")
