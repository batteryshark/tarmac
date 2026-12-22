"""Offline checks at the refresh boundary, with no server socket or real home directory."""
import json
import os
from contextlib import contextmanager
from datetime import timedelta
from unittest import mock

from tarmac import __main__ as cli, providers, server, state
from tarmac.providers import antigravity, claude, codex
from tests.test_tarmac import CLAUDE_USAGE, CODEX_TELEMETRY, CODEX_USAGE, NOW, StateCase


class ProviderTests(StateCase):
    @contextmanager
    def accounts(self, name=""):
        with mock.patch.dict("os.environ", HOME=str(self.tmp), TARMAC_CODEX_ACCOUNT=name):
            adapters = providers.registered_adapters()
            with mock.patch.multiple(providers, ADAPTERS=adapters, SOURCES=tuple(adapters)):
                yield

    def setUp(self):
        super().setUp()
        self.enterContext(self.accounts())

    @mock.patch.object(codex, "get_json", return_value=CODEX_USAGE)
    def test_separate_codex_telemetry_and_sign_in(self, endpoint):
        work = self.tmp / ".codex-work"
        day = work / "sessions/2026/12/21"
        day.mkdir(parents=True)
        (day / "run.jsonl").write_text(json.dumps(CODEX_TELEMETRY))
        auth = work / "auth.json"
        auth.write_text(json.dumps({"tokens": {"access_token": "work-token", "account_id": "second"}}))
        with self.accounts("work"):
            state.save_snapshots(providers.refresh(("codex", "codex:work"), NOW))
            endpoint.assert_called_once()
            self.assertEqual(endpoint.call_args.args[1]["Authorization"], "Bearer x")
            before = server.status_payload()["sources"]
            self.assertEqual(before["codex:work"]["origin"], "codex session telemetry")
            pref = state.add_pref("codex:work", None, None, None, NOW)
            self.assertEqual(server.status_payload()["preferences"], [pref])
            with mock.patch.object(cli, "utcnow", return_value=NOW + timedelta(hours=1)):
                after = cli.do_refresh(("codex:work",))
            self.assertEqual(after["codex"].to_dict(), before["codex"])
            self.assertEqual(after["codex:work"].banked_resets, 1)
            headers = endpoint.call_args.args[1]
            self.assertEqual((headers["Authorization"], headers["ChatGPT-Account-Id"]), ("Bearer work-token", "second"))
        self.assertEqual(server.status_payload(), {"sources": {"codex": before["codex"]}, "preferences": []})
        self.assertIn("codex:work", state.load_snapshots())

    @mock.patch.object(codex, "get_json")
    def test_unavailable_or_shared_home_never_uses_default_sign_in(self, endpoint):
        self.enterContext(self.accounts("work"))
        work = self.tmp / ".codex-work"
        self.assertEqual(providers.read_source("codex:work", NOW).status, "unknown")
        work.symlink_to(self.tmp)
        self.assertEqual(providers.read_source("codex:work", NOW).status, "unknown")
        work.unlink()
        work.mkdir()
        (work / "auth.json").hardlink_to(self.tmp / "auth.json")
        self.assertEqual(providers.read_source("codex:work", NOW).status, "unknown")
        endpoint.assert_not_called()

    @mock.patch.dict("os.environ", TARMAC_DEEPSEEK_KEY_FILE=" ")
    def test_cli_and_http_select_registered_sources_in_order(self):
        defaults = ("claude", "codex", "antigravity", "openai-api", "anthropic-api")
        names = (*defaults, "deepseek")
        self.assertEqual(tuple(providers.ADAPTERS), names)
        with mock.patch.object(providers, "refresh", return_value=[]) as refresh, mock.patch("builtins.print"):
            for name in (None, *names):
                cli.main(["refresh", name] if name else ["refresh"])
                handler = mock.Mock(path="/api/refresh" + (f"?source={name}" if name else ""))
                server.Handler.do_POST(handler)
                expected = (name,) if name else defaults
                self.assertEqual([call.args[0] for call in refresh.call_args_list], [expected, expected])
                refresh.reset_mock()

    def test_bad_data_cannot_erase_another_reading(self):
        for invalid in ("private response", False, float("nan"), []):
            payload = dict(CLAUDE_USAGE, five_hour={"utilization": invalid})
            with mock.patch.object(claude, "get_json", return_value=payload), \
                 mock.patch.object(codex, "get_json", return_value=CODEX_USAGE):
                saved = cli.do_refresh(("claude", "codex"))
            self.assertEqual((saved["claude"].status, saved["claude"].windows), ("unknown", []))
            self.assertNotIn("private response", saved["claude"].detail)
            self.assertEqual(saved["codex"].windows[0].used_pct, 48)

    def test_codex_without_windows_keeps_independent_readings(self):
        snap = codex.parse_usage({"rate_limit": {}, "credits": CODEX_USAGE["credits"]}, NOW)
        self.assertAlmostEqual(snap.credits[0].balance, 12.345678)
        for count in (0, 2):
            snap = codex.parse_usage({"rate_limit_reset_credits": {"available_count": count}}, NOW)
            self.assertEqual(snap.banked_resets, count)
        for credits in (None, {"has_credits": True, "balance": "unreadable"}):
            with mock.patch.object(codex, "get_json", return_value={"rate_limit": {}, "credits": credits}):
                self.assertEqual(providers.read_source("codex", NOW).status, "unknown")

    def test_newest_usable_telemetry_during_append(self):
        day = self.tmp / "sessions" / "2026" / "12" / "21"
        day.mkdir(parents=True)
        file = day / "rollout.jsonl"
        file.write_text(json.dumps(CODEX_TELEMETRY) + '\n{"payload":{"rate_limits":')
        with mock.patch.object(codex, "get_json", return_value=CODEX_USAGE) as endpoint:
            self.assertEqual(codex.fetch(NOW).origin, "codex session telemetry")
            limits = {"primary": None, "secondary": None, "credits": {"has_credits": True}}
            row = {"timestamp": "2026-12-21T02:44:00Z", "payload": {"rate_limits": limits}}
            for balance in (0, "12.5"):
                limits["credits"]["balance"] = balance
                file.write_text(json.dumps(CODEX_TELEMETRY) + "\n" + json.dumps(row) + '\n{"rate_limits":')
                snap = codex.fetch(NOW)
                self.assertEqual(snap.observed_at, "2026-12-21T02:44:00+00:00")
                self.assertEqual((snap.windows, snap.credits[0].balance), ([], float(balance)))
            limits["credits"]["balance"] = None
            file.write_text(json.dumps(CODEX_TELEMETRY) + "\n" + json.dumps(row))
            self.assertEqual(codex.fetch(NOW).windows[0].used_pct, 48)
            endpoint.assert_not_called()
            file.write_text(json.dumps(row))
            self.assertEqual(codex.fetch(NOW).banked_resets, 1)
            incomplete = {"rate_limits": {"primary": {"window_minutes": 300}}}
            file.write_text(json.dumps(dict(CODEX_TELEMETRY, payload=incomplete)))
            self.assertEqual(codex.fetch(NOW).banked_resets, 1)

    @mock.patch.object(codex, "get_json", side_effect=AssertionError("network used"))
    def test_rollout_event_time_beats_write_order(self, _endpoint):
        sessions = self.tmp / "sessions"
        earlier = sessions / "2026/12/17"
        today = sessions / "2026/12/21"
        earlier.mkdir(parents=True)
        today.mkdir(parents=True)
        latest = dict(CODEX_TELEMETRY, timestamp="2026-12-21T02:44:00Z")
        invalid = dict(latest, timestamp=NOW.isoformat(), payload={"rate_limits": {"primary": {"bad": 1}}})
        future = dict(latest, timestamp="2026-12-22T00:00:00Z")
        rows = [latest, CODEX_TELEMETRY, invalid, future]
        resumed = earlier / "resumed.jsonl"
        resumed.write_text("\n".join(map(json.dumps, rows)))
        os.utime(resumed, (1, 1))
        (today / "active.jsonl").write_text(json.dumps(CODEX_TELEMETRY) + '\n{"type":"other"}\n')
        decoy = today.parent / "22"
        decoy.mkdir()
        (decoy / "other.jsonl").write_text(json.dumps(dict(latest, timestamp=NOW.isoformat())))
        (today.parent / "20").symlink_to(decoy)
        (today / "linked.jsonl").hardlink_to(decoy / "other.jsonl")
        self.assertEqual(codex.fetch(NOW).observed_at, "2026-12-21T02:44:00+00:00")

    @mock.patch("urllib.request.HTTPSHandler.https_open")
    def test_signed_in_reads_reject_redirects(self, send):
        for name in ("claude", "codex"):
            redirect = mock.Mock(code=302, msg="Found")
            redirect.info.return_value = {"location": "https://elsewhere.invalid/"}
            send.side_effect = [redirect, AssertionError("followed redirect")]
            snap = providers.read_source(name, NOW)
            self.assertEqual((snap.status, snap.detail), ("unknown", "HTTP 302"))

    def test_misplaced_keys_never_become_diagnostics(self):
        sentinel = "misplaced-secret"
        path = str(self.tmp / sentinel)
        with mock.patch.dict("os.environ", TARMAC_BROKER_URL="https://broker.invalid",
                             TARMAC_BROKER_TOKEN_FILE=path, TARMAC_DEEPSEEK_KEY_FILE=path):
            snapshots = providers.refresh(("openai-api", "deepseek"), NOW)
        for snap in snapshots:
            self.assertEqual(snap.status, "unknown")
            self.assertNotIn(sentinel, snap.detail)

    def test_io_errors_do_not_echo_messages_or_process_output(self):
        failed = mock.Mock(returncode=1, stdout="", stderr="private response")
        with mock.patch.object(antigravity, "find_agy", return_value="agy"), \
             mock.patch.object(antigravity.subprocess, "run", return_value=failed), \
             mock.patch.object(claude, "get_json", side_effect=OSError("private response")):
            results = providers.refresh(("antigravity", "claude"), NOW)
        self.assertEqual([r.status for r in results], ["unknown", "unknown"])
        self.assertEqual([r.detail for r in results], ["agy usage exited 1", "offline: OSError"])
