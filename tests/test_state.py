import json
import multiprocessing
import os
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import timedelta
from io import StringIO
from itertools import permutations
from unittest import mock

from tarmac import __main__ as cli, providers, server, state
from tarmac.models import Credit, ProviderError, Snapshot, Window, iso, utcnow


def _update(source, gate, now):
    gate.wait()
    state.save_snapshots([Snapshot(source, "ok", iso(now))])
    gate.wait()
    if source == "old":
        state.clear_grant(source)
    else:
        state.set_grant(source, 5)
    gate.wait()
    if source == "old":
        state.active_prefs(now)
    else:
        state.add_pref(source, None, None, None, now)


class StateTests(unittest.TestCase):
    def setUp(self):
        tmp = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(mock.patch.dict(os.environ, {"TARMAC_STATE_DIR": tmp}))
        self.path = state.state_dir() / "snapshots.json"

    def test_old_writer_replaces_only_its_own_rich_reading(self):
        credit = Credit("api", "Promo", 5, spent_usd=1)
        state.save_snapshots([Snapshot(s, "ok", iso(utcnow()), credits=[credit]) for s in ("a", "b")])
        stored = json.loads(self.path.read_text())
        self.assertNotIn("spent_usd", stored["a"]["credits"][0])
        stored["a"].update(plan=None, detail=None, banked_resets=None)  # old asdict, same second
        self.path.write_text(json.dumps(stored))
        a, b = state.load_snapshots().values()
        self.assertIsNone(a.credits[0].spent_usd)
        self.assertEqual(b.credits[0], credit)

    def test_late_batch_and_telemetry_retry(self):
        now = utcnow().replace(microsecond=0)
        telemetry = Snapshot("codex", "ok", iso(now - timedelta(minutes=1)))
        endpoint = Snapshot("codex", "ok", iso(now))
        outcomes = [endpoint, ProviderError("offline"), telemetry]
        with mock.patch.object(providers.codex, "fetch", side_effect=outcomes):
            first, error, retry = [providers.refresh(("codex",), now + timedelta(microseconds=i)) for i in range(3)]
        state.save_snapshots(error)
        state.save_snapshots(first + [Snapshot("claude", "ok", iso(now))])
        self.assertEqual({s: r.status for s, r in state.load_snapshots().items()}, {"codex": "unknown", "claude": "ok"})
        state.save_snapshots(retry)
        state.save_snapshots(error)
        self.assertEqual(state.load_snapshots()["codex"], endpoint)
        self.assertNotIn("refreshed_at", server.status_payload()["sources"]["codex"])
        for order in permutations("ABC"):
            folder = self.path.parent / "".join(order)
            with self.subTest(order=order), mock.patch.dict(os.environ, TARMAC_STATE_DIR=str(folder)):
                for name in order:
                    state.save_snapshots({"A": first, "B": error, "C": retry}[name])
                actual = state.load_snapshots()["codex"]
                self.assertEqual(actual, endpoint)
                self.assertEqual(actual.refreshed_at, retry[0].refreshed_at)
        with mock.patch.dict(os.environ, TARMAC_STATE_DIR=str(self.path.parent / "retry")):
            for batch in error, retry, error:
                state.save_snapshots(batch)
            self.assertEqual(state.load_snapshots()["codex"], telemetry)

    def test_equal_observations_use_original_request_then_incoming_write(self):
        now = utcnow().replace(microsecond=0)
        for offset, age, plan in [(0, 0, "first"), (2, 1, "older telemetry"), (1, 0, "second"), (1, 0, "corrected")]:
            snap = Snapshot("codex", "ok", iso(now - timedelta(seconds=age)), plan=plan,
                            refreshed_at=(now + timedelta(microseconds=offset)).isoformat())
            state.save_snapshots([snap])
        self.assertEqual(state.load_snapshots()["codex"].plan, "corrected")

    def test_exact_ties_replace_idle_and_legacy_spend_in_cli(self):
        now = iso(utcnow())
        for idle, basis in ((True, None), (False, False)):
            window = Window("weekly", "Weekly", "weekly", 0, idle=idle)
            credit = Credit("api_credits", "API", 0, detail="$1 spent", spent_estimated=basis)
            state.save_snapshots([Snapshot("claude", "ok", now, windows=[window]),
                                  Snapshot("openai-api", "ok", now, credits=[credit])])
            with mock.patch("sys.stdout", new_callable=StringIO) as out:
                cli.main(["status", "--passive"])
            self.assertEqual("0% used" in out.getvalue(), not idle)
            self.assertEqual("Spend basis unknown" in out.getvalue(), basis is None)

    def test_legacy_future_and_token_diagnostic(self):
        now = utcnow()
        future = Snapshot("codex", "ok", iso(now + timedelta(days=1)))
        error = Snapshot("openai-api", "unknown", iso(now), detail="missing broker token (private)")
        self.path.write_text(json.dumps({s.source: s.to_dict() for s in (future, error)}))
        self.assertEqual(server.status_payload()["sources"]["openai-api"]["detail"], "missing broker token")
        valid = Snapshot("codex", "ok", iso(now), banked_resets=2)
        state.save_snapshots([valid])
        self.assertEqual(state.load_snapshots()["codex"], valid)
        for path in self.path.parent.glob("snapshots*.json"):
            self.assertNotIn("private", path.read_text())

    def test_invalid_preferences_leave_facts_and_file_intact(self):
        path = self.path.with_name("prefs.json")
        snap = Snapshot("claude", "ok", iso(utcnow()))
        for bad in ("{", '[{"source": "private"}]', "null"):
            path.write_text(bad)
            handler = mock.Mock(path="/api/refresh?source=claude")
            with mock.patch.object(providers, "refresh", return_value=[snap]):
                server.Handler.do_POST(handler)
            code, payload = handler.reply_json.call_args.args
            self.assertEqual((code, payload["sources"]["claude"]), (200, snap.to_dict()))
            self.assertNotIn("private", json.dumps(payload))
            with self.assertRaises(state.PreferenceError):
                state.clear_prefs("all")
            self.assertEqual(path.read_text(), bad)

    def test_pending_reset_and_hidden_preference(self):
        self.enterContext(mock.patch.dict(providers.ADAPTERS, {"codex": providers.codex}, clear=True))
        now = utcnow()
        hidden = state.add_pref("codex:work", None, None, "private", now)
        state.add_pref("codex", "weekly", None, None, now)
        self.assertEqual(providers.active_prefs(now), [])
        for days in (1, 8):
            window = Window("weekly", "Weekly", "weekly", 20, iso(now + timedelta(days=days)))
            state.save_snapshots([Snapshot("codex", "ok", iso(now), windows=[window])])
        self.assertEqual(len(providers.active_prefs(now)), 1)
        self.assertEqual(providers.active_prefs(now + timedelta(days=2)), [])
        with mock.patch("builtins.print"):
            for target in (str(hidden["id"]), "all"):
                cli.main(["prefer", "clear", target])
        self.assertEqual(state.active_prefs(now), [hidden])

    def test_unrepresentable_horizons(self):
        for value in ("nan", "inf", "1e100"):
            handler = mock.Mock(path=f"/api/advise?horizon={value}")
            server.Handler.do_GET(handler)
            self.assertEqual(handler.reply_json.call_args.args[0], 400)
            with mock.patch("sys.stderr"), self.assertRaises(SystemExit) as error:
                cli.main(["advise", "--horizon", value])
            self.assertEqual(error.exception.code, 2)

    def test_legacy_damage_is_local_before_and_after_partial_refresh(self):
        now = iso(utcnow())
        bad = [Window("w", "W", "weekly", v) for v in (float("nan"), float("inf"))]
        bad.append(Window("w", "W", "weekly", 12, "invalid"))
        damaged = {s: Snapshot(s, "ok", now, windows=[w]).to_dict() for s, w in zip("abc", bad)}
        self.path.write_text(json.dumps(damaged))
        json.dumps(server.status_payload(), allow_nan=False)
        state.save_snapshots([Snapshot("codex", "ok", now)])
        json.dumps(json.loads(self.path.read_text()), allow_nan=False)
        self.assertEqual([s.status for s in state.load_snapshots().values()], ["unknown"] * 3 + ["ok"])

    def test_overlapping_process_and_threads(self):
        now = utcnow()
        state.set_grant("old", 1)
        state.add_pref("old", None, iso(now), None, now)
        sources = {"claude", "codex", "antigravity"}
        ctx = multiprocessing.get_context("spawn")
        gate = ctx.Barrier(len(sources) + 1, timeout=10)
        child = ctx.Process(target=_update, args=("old", gate, now))
        child.start()
        self.addCleanup(child.join, 5)
        self.addCleanup(child.terminate)
        with ThreadPoolExecutor(len(sources)) as pool:
            writes = [pool.submit(_update, s, gate, now) for s in sources]
            for task in as_completed(writes):
                task.result()
        child.join(10)
        self.assertEqual(child.exitcode, 0)
        self.assertEqual(set(state.load_snapshots()), sources | {"old"})
        self.assertEqual(set(state.load_grants()), sources)
        prefs = json.loads((state.state_dir() / "prefs.json").read_text())
        self.assertCountEqual([p["source"] for p in prefs], sources)
        self.assertEqual(len({p["id"] for p in prefs}), len(sources))
