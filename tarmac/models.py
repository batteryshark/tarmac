"""Shared data shapes. Every timestamp is an ISO-8601 UTC string."""
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from typing import TypedDict

# Nominal window lengths, used to project burn to the end of a window.
WINDOW_SECONDS = {"session": 5 * 3600, "weekly": 7 * 86400}


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def iso(moment: datetime) -> str:
    return moment.astimezone(timezone.utc).isoformat(timespec="seconds")


def parse_iso(text: str) -> datetime:
    moment = datetime.fromisoformat(text)
    return moment if moment.tzinfo else moment.replace(tzinfo=timezone.utc)


def from_epoch(seconds: float) -> str:
    return iso(datetime.fromtimestamp(seconds, timezone.utc))


@dataclass
class Window:
    id: str
    label: str
    kind: str  # "session" | "weekly" | "model"
    used_pct: float | None  # None means unknown, never 0
    resets_at: str | None = None
    group: str | None = None  # Antigravity: gemini or claude_gpt
    idle: bool = False  # No running window, distinct from a measured 0% used.

    def __post_init__(self) -> None:
        # Older caches paired the idle flag with a synthetic zero.
        if self.idle:
            self.used_pct = None


@dataclass
class Credit:
    id: str
    label: str
    balance: float | None  # None means unknown, never 0
    unit: str = "credits"
    expires_at: str | None = None
    detail: str | None = None
    # API promo grants. Older snapshots have only balance and free-text detail.
    period_start: str | None = None  # UTC date, inclusive
    spent_usd: float | None = None
    grant_amount: float | None = None
    grant_note: str | None = None
    estimated: bool | None = None  # whether balance is an estimate
    spent_estimated: bool | None = None  # any estimated days in spent_usd; None for older readings

    @property
    def display_detail(self) -> str | None:
        # Old detail can say "$10 spent" even for list-priced estimates.
        # Qualify it for display without changing the saved text.
        if self.id == "api_credits" and self.spent_estimated is None and self.detail:
            return f"Spend basis unknown · {self.detail}"
        return self.detail


class ResetCounts(TypedDict):
    """Claude grants, when observed independently of usage window reset times."""
    account: int | None
    fable: int | None


@dataclass
class Snapshot:
    source: str
    status: str  # "ok" | "unknown"
    observed_at: str
    origin: str = ""  # where the numbers came from
    detail: str | None = None  # why it is unknown
    plan: str | None = None
    windows: list[Window] = field(default_factory=list)
    credits: list[Credit] = field(default_factory=list)
    banked_resets: int | None = None
    reset_counts: ResetCounts | None = None
    # Cache ordering only. A refresh can read telemetry older than the request.
    refreshed_at: str | None = field(default=None, compare=False, repr=False)

    def to_dict(self) -> dict:
        data = asdict(self)
        del data["refreshed_at"]
        if self.reset_counts is None:
            del data["reset_counts"]
        for window in data["windows"]:
            if window["group"] is None:
                del window["group"]
            if not window["idle"]:
                del window["idle"]
        return data

    @classmethod
    def from_dict(cls, data: dict) -> "Snapshot":
        data = dict(data)
        windows = []
        for w in data["windows"]:
            # Before the idle flag, Claude's null buckets had only this label.
            if (data["source"] == "claude" and w["id"] in ("five_hour", "seven_day")
                    and w["label"] in ("5-hour session (idle)", "Weekly (idle)")):
                w = dict(w, idle=True)
            windows.append(Window(**w))
        data["windows"] = windows
        data["credits"] = [Credit(**c) for c in data["credits"]]
        return cls(**data)


class ProviderError(Exception):
    """A provider could not be read. The message is safe to show and store."""


def unknown(source: str, detail: str, now: datetime) -> Snapshot:
    return Snapshot(source=source, status="unknown", observed_at=iso(now), detail=detail)
