from copy import deepcopy

from tarmac import server, state
from tarmac.advise import advise
from tarmac.models import Snapshot
from tarmac.providers import antigravity, claude
from tests.test_tarmac import AGY_USAGE, CLAUDE_USAGE, NOW, StateCase


class AllowanceTests(StateCase):
    def test_idle_cache_is_not_measured_zero(self):
        data = claude.parse({"five_hour": {"utilization": 0}, "seven_day": None}, NOW).to_dict()
        weekly = data["windows"][1]
        weekly["used_pct"] = 0
        for legacy in (False, True):
            if legacy:
                del weekly["idle"]
            snap = Snapshot.from_dict(data)
            measured, idle = advise({"claude": snap}, [], NOW)["items"]
            self.assertEqual((measured["id"], measured["used_pct"], measured["urgency"]), ("five_hour", 0, "ok"))
            self.assertEqual((idle["id"], idle["used_pct"], idle["urgency"]), ("seven_day", None, "unknown"))

    def test_saved_allowances(self):
        usage = claude.parse(CLAUDE_USAGE, NOW)
        self.assertNotIn("reset_counts", usage.to_dict())
        usage.reset_counts = {"account": 0, "fable": None}
        payload = deepcopy(AGY_USAGE)
        data = payload["command"]["data"]
        data["ai_credits"] = 0
        data["groups"][1]["buckets"].append({"id": "3p-5h", "window": "5h", "remaining_fraction": 0.5})
        state.save_snapshots([usage, antigravity.parse(payload, NOW)])
        readings = server.status_payload()["sources"]
        self.assertTrue(readings["claude"]["windows"][0]["idle"])
        self.assertEqual(readings["claude"]["reset_counts"], usage.reset_counts)
        agy = readings["antigravity"]
        self.assertEqual(agy["credits"][0]["balance"], 0)
        self.assertEqual([(w["group"], w["kind"]) for w in agy["windows"]], [
            ("gemini", "weekly"), ("gemini", "session"), ("claude_gpt", "weekly"), ("claude_gpt", "session")])
