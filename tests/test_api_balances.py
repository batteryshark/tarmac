"""Offline provider fixtures; no inherited keys, profiles or network."""
import json
from unittest import mock

from tarmac import providers
from tests.test_tarmac import NOW, StateCase

CNY = {"currency": "CNY", "total_balance": "72.00", "granted_balance": "0.00", "topped_up_balance": "72.00"}
USD = {"currency": "USD", "total_balance": "10.50", "granted_balance": "0.50", "topped_up_balance": "10.00"}


class ApiBalanceTests(StateCase):
    @mock.patch("tarmac.providers.deepseek.HTTPSConnection")
    def test_deepseek_prepaid(self, connect):
        with mock.patch.dict("os.environ", TARMAC_DEEPSEEK_KEY_FILE=""):
            self.assertIn("not configured", providers.read_source("deepseek", NOW).detail)
            connect.assert_not_called()
        key = self.tmp / "key"
        key.write_text("fake-secret\n")
        self.enterContext(mock.patch.dict("os.environ", TARMAC_DEEPSEEK_KEY_FILE=str(key)))
        self.assertEqual(providers.default_sources(), providers.SOURCES)
        response = connect.return_value.getresponse.return_value.__enter__.return_value
        response.status = 302
        self.assertEqual(providers.read_source("deepseek", NOW).detail, "DeepSeek HTTP 302")
        connect.return_value.request.assert_called_once_with(
            "GET", "/user/balance", headers={"Authorization": "Bearer fake-secret"})
        response.status = 200
        for rows, expected in [([CNY, USD], (10.5, "USD")), ([CNY], (72, "CNY")),
                               ([{"currency": "USD", "total_balance": "0.00"}], (0, "USD"))]:
            response.read.return_value = json.dumps({"is_available": bool(expected[0]), "balance_infos": rows})
            snap = providers.read_source("deepseek", NOW)
            credit, = snap.credits
            self.assertEqual((credit.balance, credit.unit, credit.expires_at, snap.windows), (*expected, None, []))
        for rows in ([], [{}], [dict(USD, total_balance="NaN")], [{"total_balance": 10}]):
            response.read.return_value = json.dumps({"balance_infos": rows})
            snap = providers.read_source("deepseek", NOW)
            self.assertEqual((snap.status, snap.credits), ("unknown", []))
