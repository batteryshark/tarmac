"""Command line for Tarmac."""
import argparse
import json
import sys

from . import providers, server, state
from .advise import advise
from .models import ProviderError, Snapshot, parse_iso, utcnow
from .providers import spend


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="tarmac", description=__import__("tarmac").__doc__)
    sub = parser.add_subparsers(dest="command", required=True)

    p = sub.add_parser("status", help="show usage for every source")
    p.add_argument("--passive", action="store_true", help="show the last saved reading; contact nothing")
    p.add_argument("--json", action="store_true")
    p.set_defaults(run=cmd_status)

    p = sub.add_parser("refresh", help="read providers now and save the result")
    p.add_argument("source", nargs="?", choices=providers.SOURCES)
    p.set_defaults(run=cmd_refresh)

    p = sub.add_parser("advise", help="rank what to burn first")
    p.add_argument("--horizon", type=server.parse_horizon, default=48, metavar="HOURS")
    p.add_argument("--json", action="store_true")
    p.set_defaults(run=cmd_advise)

    p = sub.add_parser("prefer", help="advisory burn preferences")
    prefer = p.add_subparsers(dest="action", required=True)
    a = prefer.add_parser("add")
    a.add_argument("source", choices=providers.SOURCES)
    a.add_argument("--window", metavar="ID", help="ends when this window resets")
    a.add_argument("--until", metavar="ISO", help="ends at this time")
    a.add_argument("--note", metavar="TEXT")
    a.set_defaults(run=cmd_prefer_add)
    prefer.add_parser("list").set_defaults(run=cmd_prefer_list)
    c = prefer.add_parser("clear")
    c.add_argument("target", metavar="ID|all", help="clear preferences for visible accounts only")
    c.set_defaults(run=cmd_prefer_clear)

    p = sub.add_parser("grant", help="configure API credit grants (for spend subtraction or manual balance)")
    grant = p.add_subparsers(dest="action", required=True)
    gs = grant.add_parser("set")
    gs.add_argument("source", choices=providers.SOURCES)
    gs.add_argument("--amount", type=float, required=True, help="grant total (e.g. 200)")
    gs.add_argument("--unit", default="USD", help="unit label (default: USD; API grants accept only USD)")
    gs.add_argument("--monthly", action="store_true", help="resets on the 1st of each UTC month")
    gs.add_argument("--start", metavar="YYYY-MM-DD", help="first UTC day (date only, without --monthly)")
    gs.add_argument("--expires", metavar="YYYY-MM-DD", help="last UTC day (date only, expires at 23:59:59)")
    gs.add_argument("--note", metavar="TEXT")
    gs.set_defaults(run=cmd_grant_set)
    grant.add_parser("list").set_defaults(run=cmd_grant_list)
    gc = grant.add_parser("clear")
    gc.add_argument("source", choices=providers.SOURCES)
    gc.set_defaults(run=cmd_grant_clear)

    p = sub.add_parser("serve", help="run the loopback dashboard")
    p.add_argument("--host", default="127.0.0.1")
    p.add_argument("--port", type=int, default=8767)
    p.set_defaults(run=lambda args: server.serve(args.host, args.port))

    args = parser.parse_args(argv)
    try:
        return args.run(args) or 0
    except state.PreferenceError as err:
        print(err, file=sys.stderr)
        return 2


def do_refresh(sources: tuple[str, ...]) -> dict[str, Snapshot]:
    state.save_snapshots(providers.refresh(sources, utcnow()))
    return providers.saved_snapshots()


def cmd_status(args) -> None:
    snapshots = providers.saved_snapshots() if args.passive else do_refresh(providers.default_sources())
    if args.json:
        print(json.dumps({name: snap.to_dict() for name, snap in snapshots.items()}, indent=1))
    else:
        print_status(snapshots)


def cmd_refresh(args) -> None:
    print_status(do_refresh((args.source,) if args.source else providers.default_sources()))


def cmd_advise(args) -> None:
    now = utcnow()
    report = advise(providers.saved_snapshots(), providers.active_prefs(now), now, args.horizon)
    if args.json:
        print(json.dumps(report, indent=1))
        return
    for item in report["items"]:
        left = f"{item['hours_left']}h" if item["hours_left"] is not None else "-"
        mark = " *preferred" if item["preferred"] else ""
        print(f"{item['urgency']:<10}{item['source']:<12} {item['label']:<26}{left:>8}  {item['reason']}{mark}")
    if not report["items"]:
        print("No saved readings. Run `tarmac refresh` first.")


def cmd_prefer_add(args) -> int | None:
    if args.window == "":
        print("--window needs a window ID.", file=sys.stderr)
        return 2
    if args.until is not None:
        try:
            parse_iso(args.until)
        except (ValueError, OverflowError):
            print("--until needs an ISO time.", file=sys.stderr)
            return 2
    pref = state.add_pref(args.source, args.window, args.until, args.note, utcnow())
    print(f"Added preference {pref['id']} for {pref['source']}.")
    if pref["window"] and not (pref["until"] or pref["window_resets_at"]):
        print("Pending until a refresh reports this window's reset time.")


def cmd_prefer_list(_args) -> None:
    prefs = providers.active_prefs(utcnow(), include_pending=True)
    for p in prefs:
        deadlines = [p[key] for key in ("until", "window_resets_at") if p[key]]
        ends = min(deadlines, key=parse_iso) if deadlines else ("pending reset time" if p["window"] else "until cleared")
        print(f"{p['id']:<4}{p['source']:<12} {p['window'] or 'any':<18}{ends:<27}{p['note'] or ''}")
    if not prefs:
        print("No active preferences.")


def cmd_prefer_clear(args) -> None:
    print(f"Cleared {state.clear_prefs(args.target, visible=providers.visible)} preference(s).")


def cmd_grant_set(args) -> int | None:
    grant = dict(amount=args.amount, monthly=args.monthly, start=args.start,
                 expires=args.expires, unit=args.unit, note=args.note)
    try:
        spend.validate_grant(args.source, grant)
    except ProviderError as err:
        print(err, file=sys.stderr)
        return 2
    g = state.set_grant(args.source, **grant)
    kind = "monthly" if g["monthly"] else f"from {g['start'] or 'month-start'}"
    print(f"Set grant for {args.source}: {g['amount']:g} {g['unit']} ({kind}, expires {g['expires'] or '-'}).")


def cmd_grant_list(_args) -> None:
    grants = {key: grant for key, grant in state.load_grants().items() if providers.visible(key)}
    for src, g in grants.items():
        kind = "monthly" if g.get("monthly") else f"start={g.get('start') or '-'}"
        print(f"{src:<14} {g['amount']:g} {g.get('unit','USD'):<10}{kind:<18}expires={g.get('expires') or '-'}")
    if not grants:
        print("No grants configured.")


def cmd_grant_clear(args) -> None:
    print(f"Cleared grant for {args.source}." if state.clear_grant(args.source) else f"No grant set for {args.source}.")


def print_status(snapshots: dict[str, Snapshot]) -> None:
    for name, snap in snapshots.items():
        if snap.status != "ok":
            print(f"{name}: unknown ({snap.detail})")
            continue
        plan = f", {snap.plan}" if snap.plan else ""
        print(f"{name}: read {snap.observed_at} from {snap.origin}{plan}")
        for w in snap.windows:
            used = "unknown" if w.used_pct is None or w.idle else f"{w.used_pct:.0f}% used"
            print(f"  {w.label:<36} {used:<14} resets {w.resets_at or '-'}")
        for c in snap.credits:
            amount = "unknown" if c.balance is None else f"{c.balance:g} {c.unit}"
            detail = c.display_detail
            extra = f"  ({detail})" if detail else ""
            print(f"  {c.label:<36} {amount:<18} expires {c.expires_at or '-'}{extra}")
        if snap.banked_resets is not None:
            print(f"  {'Banked resets':<36} {snap.banked_resets}")
    if not snapshots:
        print("No saved readings. Run `tarmac refresh` first.")


if __name__ == "__main__":
    sys.exit(main())
