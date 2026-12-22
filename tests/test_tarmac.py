"""Offline tests with synthetic usage values in provider response shapes."""
import io
import json
import os
import tempfile
import unittest
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path
from threading import Thread
from unittest import mock

from tarmac import __main__ as cli, models, providers, server, state
from tarmac.advise import advise
from tarmac.models import Credit, Snapshot, Window, iso, unknown
from tarmac.providers import antigravity, broker, claude, codex, spend

NOW = datetime(2026, 12, 21, 2, 45, tzinfo=timezone.utc)

CLAUDE_USAGE = {
    "five_hour": None,
    "seven_day": {"utilization": 26.0, "utilization_precise": 25.5, "resets_at": "2026-12-22T12:00:00+00:00"},
    "seven_day_opus": None,
    "promo_credits": None,
    "extra_usage": {"is_enabled": False, "monthly_limit": None, "used_credits": None},
    "limits": [
        {"kind": "weekly_all", "percent": 26, "resets_at": "2026-12-22T12:00:00+00:00", "scope": None,
         "percent_precise": 25.5},
        {"kind": "weekly_scoped", "percent": 11, "resets_at": "2026-12-22T12:00:00+00:00",
         "scope": {"model": {"id": None, "display_name": "Fable"}, "surface": None},
         "percent_precise": 10.25, "scope_key": "fable"},
    ],
}
CODEX_USAGE = {
    "plan_type": "pro",
    "rate_limit": {"allowed": True, "limit_reached": False, "secondary_window": None,
                   "primary_window": {"used_percent": 48, "limit_window_seconds": 604800,
                                      "reset_after_seconds": 465300, "reset_at": 1798286400}},
    "additional_rate_limits": None,
    "credits": {"has_credits": True, "unlimited": False, "balance": "12.3456780000"},
    "rate_limit_reset_credits": {"available_count": 1, "applicable_available_count": 0},
}
CODEX_TELEMETRY = {"timestamp": "2026-12-21T02:40:00.000Z", "type": "event_msg", "payload": {
    "type": "token_count", "rate_limits": {
        "limit_id": "codex", "plan_type": "pro", "secondary": None,
        "primary": {"used_percent": 48.0, "window_minutes": 10080, "resets_at": 1798286400},
        "credits": {"has_credits": True, "unlimited": False, "balance": "12.3456780000"}}}}
AGY_USAGE = {
    "status": "SUCCESS",
    "command": {
        "name": "usage",
        "data": {
            "groups": [
                {
                    "name": "Gemini Models",
                    "buckets": [
                        {
                            "id": "gemini-weekly",
                            "name": "Weekly Limit Remaining",
                            "window": "weekly",
                            "remaining_fraction": 0.375,
                            "reset_time": "2026-12-26T18:00:00Z",
                        },
                        {
                            "id": "gemini-5h",
                            "name": "Five Hour Limit Remaining",
                            "window": "5h",
                            "remaining_fraction": 0.0,
                            "reset_time": "2026-12-21T06:00:00Z",
                        },
                    ],
                },
                {
                    "name": "Claude and GPT models",
                    "buckets": [
                        {
                            "id": "3p-weekly",
                            "name": "Weekly Limit Remaining",
                            "window": "weekly",
                            "remaining_fraction": 1.0,
                        },
                    ],
                },
            ]
        },
    },
}


def http_error(code):
    return urllib.error.HTTPError("https://example.invalid", code, "denied", {}, io.BytesIO(b"{}"))


class StateCase(unittest.TestCase):
    """Points Tarmac's state at a scratch directory and credentials at fakes."""

    def setUp(self):
        self.tmp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(mock.patch.dict(os.environ, {"TARMAC_STATE_DIR": str(self.tmp / "state")}))
        (self.tmp / "claude.json").write_text(json.dumps({"claudeAiOauth": {"accessToken": "x"}}))
        (self.tmp / "auth.json").write_text(json.dumps({"tokens": {"access_token": "x", "account_id": "y"}}))
        self.enterContext(mock.patch.object(claude, "CREDENTIALS", self.tmp / "claude.json"))
        self.enterContext(mock.patch.object(codex, "CODEX_HOME", self.tmp))


class ClaudeTests(StateCase):
    def test_parses_real_shape(self):
        snap = claude.parse(CLAUDE_USAGE, NOW)
        got = {w.id: (w.used_pct, w.resets_at) for w in snap.windows}
        self.assertEqual(got, {
            "five_hour": (None, None),
            "seven_day": (25.5, "2026-12-22T12:00:00+00:00"),
            "weekly_fable": (10.25, "2026-12-22T12:00:00+00:00"),
        })
        self.assertEqual(snap.credits, [])

    def test_extra_usage_and_unseen_promo_credits(self):
        payload = dict(CLAUDE_USAGE, promo_credits={"mystery": 1},
                       extra_usage={"is_enabled": True, "monthly_limit": 5000, "used_credits": 1400})
        extra, promo = claude.parse(payload, NOW).credits
        self.assertEqual((extra.balance, extra.unit), (36.0, "USD"))
        self.assertIsNone(promo.balance)
        self.assertIn("mystery", promo.detail)

    def test_failures_are_unknown_never_zero(self):
        failures = {
            "HTTP 401": http_error(401),
            "offline: URLError": urllib.error.URLError("no route"),
        }
        for detail, error in failures.items():
            with mock.patch.object(urllib.request.OpenerDirector, "open", side_effect=error):
                for name in ("claude", "codex"):
                    snap = providers.read_source(name, NOW)
                    self.assertEqual((snap.status, snap.detail, snap.windows), ("unknown", detail, []))

    def test_unexpected_shape_reports_keys_only(self):
        body = mock.MagicMock()
        body.__enter__.return_value.read.return_value = b'{"error": "secret text", "type": "x"}'
        with mock.patch.object(urllib.request.OpenerDirector, "open", return_value=body):
            snap = providers.read_source("claude", NOW)
        self.assertEqual((snap.status, snap.detail), ("unknown", "unexpected shape: keys error, type"))


class CodexTests(StateCase):
    def test_usage_endpoint_shape(self):
        snap = codex.parse_usage(CODEX_USAGE, NOW)
        self.assertEqual(snap.windows, [Window("weekly", "Weekly", "weekly", 48.0, "2026-12-26T12:00:00+00:00")])
        self.assertEqual((snap.banked_resets, snap.plan), (1, "pro"))
        self.assertAlmostEqual(snap.credits[0].balance, 12.345678)

    def test_fresh_telemetry_is_used_without_network(self):
        day = self.tmp / "sessions" / "2026" / "12" / "20"
        day.mkdir(parents=True)
        (day / "rollout-a.jsonl").write_text('{"type": "other"}\n' + json.dumps(CODEX_TELEMETRY) + "\n")
        with mock.patch.object(urllib.request.OpenerDirector, "open", side_effect=AssertionError("network used")):
            snap = codex.fetch(NOW)
        self.assertEqual(snap.origin, "codex session telemetry")
        self.assertEqual(snap.observed_at, "2026-12-21T02:40:00+00:00")
        self.assertEqual(snap.windows[0].used_pct, 48.0)
        self.assertIsNone(snap.banked_resets)

    def test_stale_telemetry_falls_back_to_endpoint(self):
        day = self.tmp / "sessions" / "2026" / "12" / "20"
        day.mkdir(parents=True)
        (day / "rollout-a.jsonl").write_text(json.dumps(CODEX_TELEMETRY) + "\n")
        with mock.patch.object(codex, "get_json", return_value=CODEX_USAGE):
            snap = codex.fetch(NOW + timedelta(hours=1))
        self.assertEqual((snap.origin, snap.banked_resets), ("chatgpt usage endpoint", 1))


class AntigravityTests(unittest.TestCase):
    def test_parses_real_json_shape(self):
        snap = antigravity.parse(AGY_USAGE, NOW)
        by_id = {w.id: w for w in snap.windows}
        self.assertAlmostEqual(by_id["gemini-weekly"].used_pct, 62.5)
        self.assertEqual(by_id["gemini-weekly"].kind, "weekly")
        self.assertEqual(by_id["gemini-weekly"].resets_at, "2026-12-26T18:00:00+00:00")
        self.assertAlmostEqual(by_id["gemini-5h"].used_pct, 100.0)
        self.assertEqual(by_id["gemini-5h"].kind, "session")
        self.assertAlmostEqual(by_id["3p-weekly"].used_pct, 0.0)
        self.assertIsNone(by_id["3p-weekly"].resets_at)

    def test_signed_out_is_unknown(self):
        fake = mock.Mock(returncode=1, stdout="", stderr="Error: Please sign in to view account usage.")
        with mock.patch("tarmac.providers.antigravity.find_agy", return_value="/bin/agy"), \
             mock.patch("tarmac.providers.antigravity.subprocess.run", return_value=fake):
            snap = providers.read_source("antigravity", NOW)
        self.assertEqual((snap.status, snap.detail, snap.windows), ("unknown", "agy is not signed in", []))

    def test_bad_shape_is_unknown_never_zero(self):
        with self.assertRaises(models.ProviderError):
            antigravity.parse({"status": "ERROR"}, NOW)

    def test_parses_optional_credits_field(self):
        with_credits = json.loads(json.dumps(AGY_USAGE))
        with_credits["command"]["data"]["ai_credits"] = {"remaining": 1250, "unit": "credits"}
        snap = antigravity.parse(with_credits, NOW)
        self.assertEqual(len(snap.credits), 1)
        self.assertEqual((snap.credits[0].balance, snap.credits[0].unit), (1250.0, "credits"))


class SpendTests(StateCase):
    REPORT = {
        "since": "2026-11-01",
        "days": [
            {"date": "2026-11-30", "usd": 50.0},
            {"date": "2026-12-01", "usd": 4.0},
            {"date": "2026-12-20", "usd": 0.3237},
        ],
    }

    def test_monthly_grant_subtracts_current_month_only(self):
        grant = state.set_grant("openai-api", 200.0, monthly=True)
        snap = spend.build_snapshot("openai-api", self.REPORT, grant, NOW)
        self.assertEqual(snap.status, "ok")
        self.assertEqual(snap.origin, "broker")
        self.assertAlmostEqual(snap.credits[0].balance, 195.68)
        self.assertEqual(snap.credits[0].expires_at, "2027-01-01T00:00:00+00:00")
        self.assertIn("$4.32 spent", snap.credits[0].detail)
        state.save_snapshots([snap])
        credit = server.status_payload()["sources"]["openai-api"]["credits"][0]
        self.assertEqual((credit["period_start"], credit["spent_usd"]), ("2026-12-01", 4.3237))
        self.assertEqual((credit["grant_amount"], credit["estimated"], credit["balance"]), (200, True, 195.68))
        self.assertIs(credit["spent_estimated"], False)

    def test_estimates_follow_period_spend_not_grant_balance(self):
        day = "2026-12-21"
        report = dict(self.REPORT, estimate={"days": [day], "basis": "hourly usage at list prices"},
                      days=[*self.REPORT["days"], {"date": day, "usd": 6, "estimated": True}])
        snap = spend.build_snapshot("anthropic-api", report, None, NOW)
        state.save_snapshots([snap])
        credit = server.status_payload()["sources"]["anthropic-api"]["credits"][0]
        self.assertEqual((credit["spent_usd"], credit["spent_estimated"], credit["estimated"]), (10.3237, True, None))
        self.assertIn("estimate", credit["detail"])
        earlier = spend.build_snapshot("anthropic-api", report, None, NOW - timedelta(days=1))
        self.assertIs(earlier.credits[0].spent_estimated, False)

    def test_monthly_grant_respects_earlier_expiry(self):
        grant = state.set_grant("anthropic-api", 200.0, monthly=True, expires="2026-12-25")
        snap = spend.build_snapshot("anthropic-api", self.REPORT, grant, NOW)
        self.assertEqual(snap.credits[0].expires_at, "2026-12-25T23:59:59+00:00")

    @mock.patch("builtins.print")
    def test_grant_cli_rejects_bad_dates_and_api_units_before_saving(self, _print):
        for flag, value in (("--start", "20261221"), ("--expires", "2026-12-20T12:00:00Z"), ("--unit", "EUR")):
            self.assertEqual(cli.main(["grant", "set", "openai-api", "--amount", "100", flag, value]), 2)
        self.assertEqual(state.load_grants(), {})
        self.assertEqual(cli.main(["grant", "set", "antigravity", "--amount", "5", "--unit", "points"]), 0)
        self.assertEqual(antigravity.parse(AGY_USAGE, NOW).credits[0].unit, "points")

    @mock.patch.object(broker, "call", return_value=REPORT)
    def test_unusable_saved_grants_do_not_report_period_spend(self, _broker):
        for fields in ({"start": "2026-12-25"}, {"monthly": True, "expires": "2026-11-30"},
                       {"expires": "2026-12-20T12:00:00Z"}, {"start": "2026-12-01", "unit": "EUR"}):
            state.set_grant("anthropic-api", 100, **fields)
            snap = providers.read_source("anthropic-api", NOW)
            self.assertEqual((snap.status, snap.credits), ("unknown", []), fields)
        state.set_grant("antigravity", 5, expires="2026-12-20T12:00:00Z")
        snap = antigravity.parse(AGY_USAGE, NOW)
        self.assertTrue(snap.windows)
        self.assertIsNone(snap.credits[0].balance)

    def test_one_day_grant_includes_only_that_utc_day(self):
        grant = {"amount": 100, "start": "2026-12-20", "expires": "2026-12-20"}
        deadline = NOW.replace(day=20, hour=23, minute=59, second=59)
        for now in (deadline.replace(hour=0, minute=0, second=0), deadline - timedelta(seconds=1)):
            snap = spend.build_snapshot("openai-api", self.REPORT, grant, now)
            self.assertEqual((snap.credits[0].spent_usd, snap.credits[0].balance), (0.3237, 99.68))
        with self.assertRaisesRegex(models.ProviderError, "expired"):
            spend.build_snapshot("openai-api", self.REPORT, grant, deadline)

    def test_missing_grant_reports_spend_without_faking_zero(self):
        snap = spend.build_snapshot("openai-api", self.REPORT, None, NOW)
        credit = snap.credits[0]
        self.assertEqual((credit.period_start, credit.spent_usd), ("2026-12-01", 4.3237))
        self.assertEqual((credit.grant_amount, credit.balance, credit.expires_at), (None, None, None))
        self.assertIn("$4.32 spent", credit.detail)

    def test_old_snapshot_survives_refresh_of_another_source(self):
        old = {"source": "openai-api", "status": "ok", "observed_at": iso(NOW), "windows": [],
               "credits": [{"id": "api_credits", "label": "API credits (est.)", "balance": 9,
                            "unit": "USD", "expires_at": None, "detail": "old estimate"}]}
        state.state_dir().mkdir()
        (state.state_dir() / "snapshots.json").write_text(json.dumps({"openai-api": old}))
        grant = state.set_grant("anthropic-api", 0.25, start="2026-12-10", note="trial")
        state.save_snapshots([spend.build_snapshot("anthropic-api", self.REPORT, grant, NOW)])
        sources = server.status_payload()["sources"]
        prior = sources["openai-api"]["credits"][0]
        self.assertEqual((prior["balance"], prior["detail"], prior["spent_usd"]), (9, "old estimate", None))
        self.assertIsNone(prior["spent_estimated"])
        fresh = sources["anthropic-api"]["credits"][0]
        self.assertEqual((fresh["period_start"], fresh["spent_usd"]), ("2026-12-10", 0.3237))
        self.assertEqual((fresh["grant_amount"], fresh["grant_note"], fresh["balance"]), (0.25, "trial", 0))

    @mock.patch.object(urllib.request.OpenerDirector, "open", autospec=True)
    def test_bare_and_wrapped_billing_reports(self, send):
        token = self.tmp / "broker.token"
        token.write_text("fixture")
        self.enterContext(mock.patch.dict(os.environ, TARMAC_BROKER_URL="https://broker.example.invalid/",
                                          TARMAC_BROKER_TOKEN_FILE=str(token)))
        state.set_grant("anthropic-api", 100, monthly=True)
        failure = {"state": "failed", "detail": "private response"}
        zero = {"since": "2026-12-01", "days": [{"date": "2026-12-21", "usd": 0, "estimated": True}],
                "estimate": {"days": ["2026-12-21"]}}
        for report, expected in (
            (self.REPORT, ("ok", [(4.3237, 95.68, False)])),
            (zero, ("ok", [(0, 100, True)])),
            (dict(zero, estimate={}), ("ok", [(0, 100, True)])),
            (dict(zero, days=[{"date": "2026-12-21", "usd": 0}]), ("ok", [(0, 100, True)])),
            (dict(zero, days=[]), ("unknown", [])),
            ({"since": "2026-12-10", "days": []}, ("unknown", [])),
            (dict(self.REPORT, estimate=failure), ("unknown", [])),
            (dict(failure, partial=self.REPORT), ("unknown", [])),
        ):
            for body in (report, {"result": report}):
                send.return_value = io.BytesIO(json.dumps(body).encode())
                snap = providers.read_source("anthropic-api", NOW)
                self.assertEqual((snap.status, [(c.spent_usd, c.balance, c.spent_estimated) for c in snap.credits]), expected)
                self.assertNotIn("private response", json.dumps(snap.to_dict()))
        request = send.call_args.args[1]
        self.assertEqual(request.full_url, "https://broker.example.invalid/v1/actions/claude.usage")
        self.assertEqual((request.method, request.data), ("POST", b'{"arguments":{}}'))

    def test_nonfinite_billing_cannot_break_status_json(self):
        for amount, charges in [(float("nan"), []), (float("inf"), []), (20, [1e308, 1e308]), (1e308, [-1e308])]:
            days = [{"date": f"2026-12-0{i}", "usd": value} for i, value in enumerate(charges, 1)]
            with mock.patch.object(broker, "call", return_value={"since": "2026-12-01", "days": days}):
                state.set_grant("openai-api", amount)
                snap = providers.read_source("openai-api", NOW)
            state.save_snapshots([snap])
            self.assertEqual(snap.status, "unknown", (amount, charges))
            json.dumps(server.status_payload(), allow_nan=False)

    def test_unconfigured_broker_skips_token_and_network(self):
        with mock.patch.object(broker, "_token_path") as path, mock.patch.object(urllib.request, "build_opener") as opener:
            path.return_value.read_text.return_value = "fixture"
            for url in (None, "", " \t "):
                env = {} if url is None else {"TARMAC_BROKER_URL": url}
                with mock.patch.dict(os.environ, env, clear=True):
                    for source in ("openai-api", "anthropic-api"):
                        snap = providers.read_source(source, NOW)
                        self.assertEqual(snap.status, "unknown")
                        self.assertEqual(snap.detail, "broker not configured: set TARMAC_BROKER_URL")
            path.assert_not_called()
            opener.assert_not_called()

    @mock.patch.dict(os.environ, TARMAC_BROKER_URL="https://broker.example.invalid/")
    def test_broker_errors_store_only_status_or_exception_type(self):
        errors = [(self.enterContext(http_error(403)), "HTTP 403"),
                  (urllib.error.URLError("private"), "unreachable: URLError"),
                  (TimeoutError("private"), "unreachable: TimeoutError"), (OSError("private"), "unreachable: OSError")]
        token = self.tmp / "custom.token"
        token.write_text("fixture")
        with mock.patch.dict(os.environ, TARMAC_BROKER_TOKEN_FILE=str(token)), \
             mock.patch.object(urllib.request, "build_opener") as opener:
            for error, detail in errors:
                opener.return_value.open.side_effect = error
                state.save_snapshots([providers.read_source("openai-api", NOW)])
                stored = server.status_payload()["sources"]["openai-api"]
                self.assertEqual((stored["status"], stored["detail"]), ("unknown", f"broker {detail}"))
            request = opener.return_value.open.call_args.args[0]
            self.assertEqual(request.full_url, "https://broker.example.invalid/v1/actions/codex.usage")
            self.assertEqual(request.get_header("Authorization"), "Bearer fixture")

    @mock.patch.dict(os.environ, TARMAC_BROKER_URL="https://broker.example.invalid")
    def test_missing_token_returns_unknown(self):
        with mock.patch.dict(os.environ, {"TARMAC_BROKER_TOKEN_FILE": str(self.tmp / "missing.token")}):
            snap = providers.read_source("openai-api", NOW)
        self.assertEqual(snap.status, "unknown")
        self.assertIn("missing broker token", snap.detail)


class AdviseTests(unittest.TestCase):
    def urgency(self, *, windows=(), credits=()):
        snap = Snapshot("claude", "ok", iso(NOW), windows=list(windows), credits=list(credits))
        return [item["urgency"] for item in advise({"claude": snap}, [], NOW)["items"]]

    def weekly(self, used, hours):
        return Window("w", "Weekly", "weekly", used, iso(NOW + timedelta(hours=hours)) if hours else None)

    def test_window_urgency(self):
        cases = [
            (self.weekly(18.0, 44), "spare"),       # resets soon, most of it unused
            (self.weekly(18.0, 120), "ok"),         # reset is outside the horizon
            (self.weekly(70.0, 44), "ok"),          # on pace to use it: 70% in 5.2 of 7 days
            (self.weekly(85.0, 44), "tight"),
            (self.weekly(100.0, 44), "exhausted"),
            (self.weekly(None, 44), "unknown"),
            (self.weekly(18.0, -1), "unknown"),     # window reset after the reading
        ]
        for window, expected in cases:
            self.assertEqual(self.urgency(windows=[window]), [expected], window)

    def test_credit_urgency(self):
        soon, later = iso(NOW + timedelta(hours=24)), iso(NOW + timedelta(days=30))
        cases = [(36.0, soon, "spare"), (36.0, later, "ok"), (36.0, None, "paid"),
                 (0.0, soon, "exhausted"), (None, None, "unknown")]
        for balance, expires, expected in cases:
            credit = Credit("c", "Credit", balance, "USD", expires)
            self.assertEqual(self.urgency(credits=[credit]), [expected], credit)

    def test_unknown_source_and_ordering(self):
        snaps = {"antigravity": unknown("antigravity", "agy is not signed in", NOW),
                 "claude": Snapshot("claude", "ok", iso(NOW), windows=[self.weekly(18.0, 44)])}
        prefs = [{"id": 7, "source": "claude", "window": None}]
        spare, lost = advise(snaps, prefs, NOW)["items"]
        self.assertEqual((spare["urgency"], spare["preferred"], spare["hours_left"]), ("spare", [7], 44.0))
        self.assertEqual((lost["urgency"], lost["reason"]), ("unknown", "agy is not signed in"))


class PreferTests(StateCase):
    def test_expires_at_until_or_window_reset(self):
        resets = iso(NOW + timedelta(hours=10))
        state.save_snapshots([Snapshot("codex", "ok", iso(NOW), windows=[Window("weekly", "W", "weekly", 5.0, resets)])])
        state.add_pref("claude", None, "2026-12-25T00:00:00+00:00", "credit expires", NOW)
        by_window = state.add_pref("codex", "weekly", None, None, NOW)
        state.add_pref("antigravity", None, None, "no end", NOW)
        self.assertEqual(by_window["window_resets_at"], resets)
        active = lambda hours: [p["source"] for p in state.active_prefs(NOW + timedelta(hours=hours))]
        self.assertEqual(active(1), ["claude", "codex", "antigravity"])
        self.assertEqual(active(11), ["claude", "antigravity"])
        self.assertEqual(active(24 * 5), ["antigravity"])
        self.assertEqual(state.clear_prefs("all"), 1)


class ServerTests(StateCase):
    def setUp(self):
        super().setUp()
        self.httpd = server.Server(("127.0.0.1", 0), server.Handler)
        self.addCleanup(self.httpd.server_close)
        self.addCleanup(self.httpd.shutdown)
        Thread(target=self.httpd.serve_forever, daemon=True).start()

    def call(self, path, method="GET"):
        request = urllib.request.Request(f"http://127.0.0.1:{self.httpd.server_address[1]}{path}", method=method)
        try:
            with urllib.request.urlopen(request, timeout=5) as response:
                return response.status, response.read()
        except urllib.error.HTTPError as err:
            with err:
                return err.code, err.read()

    def test_api(self):
        self.assertTrue(server.Server.allow_reuse_address)
        self.assertEqual(json.loads(self.call("/api/status")[1]), {"sources": {}, "preferences": []})
        fresh = [codex.parse_usage(CODEX_USAGE, NOW), unknown("antigravity", "agy is not signed in", NOW)]
        with mock.patch.object(providers, "refresh", return_value=fresh) as refresh:
            code, body = self.call("/api/refresh?source=codex", "POST")
        self.assertEqual((code, refresh.call_args.args[0]), (200, ("codex",)))
        sources = json.loads(body)["sources"]
        self.assertEqual(json.loads(self.call("/api/status")[1]), json.loads(body))
        self.assertEqual(sources["codex"]["banked_resets"], 1)
        self.assertEqual((sources["antigravity"]["status"], sources["antigravity"]["windows"]), ("unknown", []))
        code, body = self.call("/api/advise?horizon=200")
        items = {(i["source"], i["id"]): i["urgency"] for i in json.loads(body)["items"]}
        self.assertEqual(items[("codex", "credits")], "paid")
        self.assertEqual(items[("antigravity", "source")], "unknown")
        code, page = self.call("/")
        self.assertEqual(code, 200)
        self.assertIn(b"api/status", page)
        self.assertIn(b"api/refresh", page)
        self.assertNotIn(b"api/advise", page)
        self.assertEqual([self.call(p, m)[0] for p, m in
                          (("/nope", "GET"), ("/api/refresh?source=x", "POST"), ("/api/advise?horizon=x", "GET"))],
                         [404, 400, 400])


if __name__ == "__main__":
    unittest.main()
