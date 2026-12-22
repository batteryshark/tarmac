"""On-disk snapshots, advisory burn preferences, and grants."""
import fcntl
import json
import os
import tempfile
from contextlib import contextmanager, nullcontext
from dataclasses import asdict, dataclass, replace
from datetime import date, datetime, timezone
from pathlib import Path

from .models import Snapshot, iso, parse_iso, utcnow


def state_dir() -> Path:
    override = os.environ.get("TARMAC_STATE_DIR")
    if override:
        return Path(override)
    base = os.environ.get("XDG_STATE_HOME") or Path.home() / ".local" / "state"
    return Path(base) / "tarmac"


def _read(path: Path, default):
    try:
        return json.loads(path.read_text())
    except FileNotFoundError:
        return default


@contextmanager
def _read_for_update(path: Path, default):
    # Lock the directory: replacing the JSON file changes its inode. Each
    # thread opens its own descriptor so flock also serializes web requests.
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield _read(path, default)
    finally:
        os.close(fd)


def _write(path: Path, data) -> None:
    # Same-directory replacement keeps unlocked readers on a complete version.
    scratch = tempfile.NamedTemporaryFile("w", dir=path.parent, delete=False)
    try:
        with scratch:
            os.fchmod(scratch.fileno(), 0o600)
            json.dump(data, scratch, indent=1)
        os.replace(scratch.name, path)
    except BaseException:
        Path(scratch.name).unlink(missing_ok=True)
        raise


def _legacy(data: dict) -> dict:
    """Older readers unpack every key into fixed dataclasses, including nested keys."""
    # Omit null optional fields: the old writer always emits them, so even a
    # same-second refresh with identical numbers invalidates the rich record.
    fields = ("source", "status", "observed_at", "origin", "detail", "plan", "banked_resets")
    window = ("id", "label", "kind", "used_pct", "resets_at")
    credit = ("id", "label", "balance", "unit", "expires_at", "detail")
    result = {key: data[key] for key in fields if data[key] is not None}
    result["windows"] = [{key: w[key] for key in window} for w in data["windows"]]
    result["credits"] = [{key: c[key] for key in credit} for c in data["credits"]]
    return result


_INVALID_READING = (KeyError, TypeError, ValueError, OverflowError)


def _decode(source: str, data: dict) -> Snapshot:
    """Check the values used by status JSON and deadline arithmetic."""
    json.dumps(data, allow_nan=False)
    snap = Snapshot.from_dict(data)
    if snap.source != source:
        raise ValueError("snapshot source mismatch")
    observed = parse_iso(snap.observed_at)
    requested = parse_iso(snap.refreshed_at) if snap.refreshed_at is not None else None
    if source in ("openai-api", "anthropic-api") and snap.status == "unknown":
        if isinstance(snap.detail, str) and snap.detail.startswith("missing broker token ("):
            snap.detail = "missing broker token"
    if source == "codex" or source.startswith("codex:"):
        # Earlier versions admitted future telemetry. A legacy-only record
        # has no request timestamp, so the current clock is our upper bound.
        if observed > (requested or utcnow()):
            return Snapshot(source, "unknown", iso(utcnow()), origin="cache", detail="future cached reading")
    for window in snap.windows:
        if window.resets_at is not None:
            parse_iso(window.resets_at)
    for credit in snap.credits:
        if credit.expires_at is not None:
            parse_iso(credit.expires_at)
        if credit.period_start is not None:
            start = date.fromisoformat(credit.period_start)
            if start > observed.astimezone(timezone.utc).date():
                raise ValueError("period starts after observation")
    return snap


@dataclass
class _Reading:
    snapshot: Snapshot
    # A failed request hides, but cannot discard, the best measurement.
    last_good: Snapshot | None = None
    # A successful retry may have read older telemetry. Preserve the original
    # measurement's request time for ties and the retry time for late errors.
    latest_request: str | None = None

    def requested(self) -> str:
        return self.latest_request or self.snapshot.refreshed_at or self.snapshot.observed_at

    def current(self) -> Snapshot:
        if self.latest_request is not None:
            return replace(self.snapshot, refreshed_at=self.latest_request)
        return self.snapshot

    def rich(self) -> dict:
        data = asdict(self.snapshot)
        if self.last_good is not None:
            data["last_good"] = asdict(self.last_good)
        if self.latest_request is not None:
            data["latest_request"] = self.latest_request
        return data


def _reading(source: str, data: dict, rich: dict | None = None) -> _Reading:
    # snapshots.json is authoritative. An interrupted write or an old process
    # can leave the companion missing or stale, including for just one source.
    if rich is not None:
        try:
            if _legacy(rich) == data:
                rich = rich.copy()
                previous = rich.pop("last_good", None)
                latest = rich.pop("latest_request", None)
                snap = _decode(source, rich)
                if latest is not None and parse_iso(latest) < parse_iso(snap.refreshed_at or snap.observed_at):
                    raise ValueError("invalid request order")
                good = _decode(source, previous) if previous is not None else None
                if good is not None and good.status != "ok":
                    good = None
                return _Reading(snap, good, latest)
        except _INVALID_READING:
            pass  # A damaged companion must not hide a valid standalone reading.
    try:
        return _Reading(_decode(source, data))
    except _INVALID_READING:
        return _Reading(Snapshot(source, "unknown", iso(utcnow()), origin="cache", detail="invalid cached reading"))


def _snapshots(stored: dict) -> dict[str, _Reading]:
    try:
        rich = _read(state_dir() / "snapshots.rich.json", {})
    except (OSError, ValueError):
        rich = {}
    if not isinstance(rich, dict):
        rich = {}
    return {key: _reading(key, data, rich.get(key)) for key, data in stored.items()}


def load_snapshots() -> dict[str, Snapshot]:
    readings = _snapshots(_read(state_dir() / "snapshots.json", {}))
    return {key: reading.current() for key, reading in readings.items()}


def _measurement_time(snap: Snapshot) -> tuple[datetime, datetime]:
    return parse_iso(snap.observed_at), parse_iso(snap.refreshed_at or snap.observed_at)


def _merge(saved: _Reading | None, incoming: _Reading) -> _Reading:
    if saved is None or (saved.snapshot.status == "unknown" and saved.snapshot.origin == "cache"):
        return incoming  # A cache diagnostic has no provider request time.
    if incoming.snapshot.status == "unknown" and incoming.snapshot.origin == "cache":
        return saved

    # Request order decides whether to show an error. Observation order
    # independently decides which measurement to show after any recovery.
    # Only exact timestamp ties fall back to the incoming write.
    latest = incoming if parse_iso(incoming.requested()) >= parse_iso(saved.requested()) else saved
    best = saved.snapshot if saved.snapshot.status == "ok" else saved.last_good
    new = incoming.snapshot
    if new.status == "ok" and (best is None or _measurement_time(new) >= _measurement_time(best)):
        best = new
    if latest.snapshot.status != "ok":
        return _Reading(latest.snapshot, last_good=best)
    result = _Reading(best)
    if latest.requested() != result.requested():
        result.latest_request = latest.requested()
    return result


def save_snapshots(fresh: list[Snapshot]) -> None:
    path = state_dir() / "snapshots.json"
    with _read_for_update(path, {}) as stored:
        readings = _snapshots(stored)
        for snap in fresh:
            incoming = _reading(snap.source, asdict(snap))
            readings[snap.source] = _merge(readings.get(snap.source), incoming)
        rich = {name: reading.rich() for name, reading in readings.items()}
        _write(path.with_name("snapshots.rich.json"), rich)
        _write(path, {name: _legacy(data) for name, data in rich.items()})
        _bind_resets([readings[s.source].snapshot for s in fresh])


class PreferenceError(Exception):
    """A preference failure safe to show without file contents or paths."""


@contextmanager
def _preferences(*, update: bool):
    """Validate the whole file before any edit, including clear-all."""
    path = state_dir() / "prefs.json"
    try:
        with (_read_for_update(path, []) if update else nullcontext(_read(path, []))) as prefs:
            if not isinstance(prefs, list):
                raise ValueError
            json.dumps(prefs, allow_nan=False, ensure_ascii=False).encode()
            ids = set()
            for p in prefs:
                if type(p["id"]) is not int or p["id"] <= 0 or p["id"] in ids:
                    raise ValueError
                ids.add(p["id"])
                if not isinstance(p["source"], str) or not p["source"]:
                    raise ValueError
                for key in ("window", "note"):
                    if p[key] is not None and not isinstance(p[key], str):
                        raise ValueError
                if p["window"] == "":
                    raise ValueError
                parse_iso(p["created_at"])
                for key in ("until", "window_resets_at"):
                    if p[key] is not None:
                        parse_iso(p[key])
            yield prefs
    except (OSError, KeyError, TypeError, ValueError, OverflowError, RecursionError):
        raise PreferenceError("Preferences unavailable; check prefs.json.") from None


def _bind_resets(snapshots: list[Snapshot]) -> None:
    """Freeze the first observed reset under the snapshot writer's directory lock."""
    resets = {(s.source, w.id): w.resets_at for s in snapshots if s.status == "ok"
              for w in s.windows if w.resets_at and isinstance(w.id, str)}
    if not resets:
        return
    try:
        with _preferences(update=False) as prefs:
            changed = False
            for p in prefs:
                reset = resets.get((p["source"], p["window"]))
                if reset and not p["window_resets_at"] and parse_iso(reset) > parse_iso(p["created_at"]):
                    p["window_resets_at"] = reset
                    changed = True
            if changed:
                _write(state_dir() / "prefs.json", prefs)
    except PreferenceError:
        pass  # Optional preferences must not block an observation.


def add_pref(source: str, window: str | None, until: str | None, note: str | None, now: datetime) -> dict:
    """Record a burn preference. It ends at `until`, or when the named window resets."""
    path = state_dir() / "prefs.json"
    with _preferences(update=True) as prefs:
        window_resets_at = None
        if window:
            snap = load_snapshots().get(source)
            match = [w for w in (snap.windows if snap else []) if w.id == window]
            if match and match[0].resets_at and parse_iso(match[0].resets_at) > now:
                window_resets_at = match[0].resets_at
        pref = {
            "id": max((p["id"] for p in prefs), default=0) + 1,
            "source": source,
            "window": window,
            "until": iso(parse_iso(until)) if until else None,
            "window_resets_at": window_resets_at,
            "note": note,
            "created_at": iso(now),
        }
        _write(path, prefs + [pref])
        return pref


def active_prefs(now: datetime, *, prune: bool = True, include_pending: bool = False) -> list[dict]:
    """An unbounded window preference waits for a known reset before taking effect."""
    with _preferences(update=prune) as prefs:
        live = [
            p for p in prefs
            if all(parse_iso(p[key]) > now for key in ("until", "window_resets_at") if p[key])
        ]
        if prune and len(live) != len(prefs):
            _write(state_dir() / "prefs.json", live)
        return [p for p in live if include_pending or not p["window"] or p["until"] or p["window_resets_at"]]


def clear_prefs(target: str, *, visible=lambda source: True) -> int:
    with _preferences(update=True) as prefs:
        keep = [p for p in prefs if not visible(p["source"]) or target not in ("all", str(p["id"]))]
        if len(keep) != len(prefs):
            _write(state_dir() / "prefs.json", keep)
        return len(prefs) - len(keep)


def load_grants() -> dict[str, dict]:
    return _read(state_dir() / "grants.json", {})


def set_grant(
    source: str,
    amount: float,
    *,
    monthly: bool = False,
    start: str | None = None,
    expires: str | None = None,
    unit: str = "USD",
    note: str | None = None,
) -> dict:
    """Save a credit grant or manual balance for a source."""
    path = state_dir() / "grants.json"
    with _read_for_update(path, {}) as grants:
        grant = {
            "amount": float(amount),
            "unit": unit,
            "monthly": bool(monthly),
            "start": None if monthly else start,
            "expires": expires,
            "note": note,
        }
        grants[source] = grant
        _write(path, grants)
        return grant


def clear_grant(source: str) -> bool:
    path = state_dir() / "grants.json"
    if not path.exists():
        return False
    with _read_for_update(path, {}) as grants:
        existed = source in grants
        if existed:
            del grants[source]
            _write(path, grants)
        return existed
