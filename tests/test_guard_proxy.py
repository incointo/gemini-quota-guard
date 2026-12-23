import datetime as dt
import json
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
import guard_proxy as g  # noqa: E402


class GuardProxyTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp_dir = Path(self._tmp.name)
        self._orig_ledger = g.LEDGER_PATH
        g.LEDGER_PATH = self.tmp_dir / "ledger.json"

    def tearDown(self):
        g.LEDGER_PATH = self._orig_ledger
        self._tmp.cleanup()

    def _base_cfg(self, **overrides):
        cfg = {
            "balance_dir": str(self.tmp_dir / "balance"),
            "stop_threshold_jpy": 150.0,
            "alert_threshold_jpy": 300.0,
            "daily_cap_jpy": None,
            "heartbeat_max_age_sec": 90,
            "fail_closed_when_edge_offline": True,
            "snapshot_stale_sec": 300,
            "refresh_cooldown_sec": 75,
            "billing_lag_window_sec": 1800,
            "usd_to_jpy": 160.0,
            "pricing_usd_per_1m": {
                "gemini-4-helium": {"input": 1.50, "cached_input": 0.075, "output": 7.50},
                "default": {"input": 1.50, "cached_input": 0.075, "output": 7.50},
            },
        }
        cfg.update(overrides)
        return cfg

    def _write_state(self, promo: float, heartbeat_age_sec: int = 5, checked_age_sec: int = 10):
        bal_dir = self.tmp_dir / "balance"
        bal_dir.mkdir(parents=True, exist_ok=True)
        now = dt.datetime.now(dt.timezone.utc)
        hb = (now - dt.timedelta(seconds=heartbeat_age_sec)).isoformat().replace("+00:00", "Z")
        ck = (now - dt.timedelta(seconds=checked_age_sec)).isoformat().replace("+00:00", "Z")
        (bal_dir / "state.json").write_text(
            json.dumps(
                {
                    "snapshot": {"promo": promo, "prepaid": 800.0, "checkedAt": ck},
                    "heartbeat": hb,
                }
            ),
            encoding="utf-8",
        )
        return bal_dir

    def test_strip_jsonc_preserves_urls_and_handles_trailing_commas(self):
        raw = """\ufeff{
            // line comment
            "url": "https://generativelanguage.googleapis.com/v1beta/openai",
            /* block comment */
            "note": "contains /* not a comment */ and // too",
            "nested": { "a": 1, },
        }"""
        parsed = json.loads(g.strip_jsonc_comments(raw))
        self.assertEqual(parsed["url"], "https://generativelanguage.googleapis.com/v1beta/openai")
        self.assertEqual(parsed["note"], "contains /* not a comment */ and // too")
        self.assertEqual(parsed["nested"]["a"], 1)

    def test_compute_cost_catches_hidden_reasoning_tokens(self):
        cfg = self._base_cfg()
        calc = g.compute_cost_jpy(
            cfg,
            "gemini-4-helium",
            {"prompt_tokens": 41, "completion_tokens": 0, "total_tokens": 105},
        )
        self.assertEqual(calc["output_tokens"], 64)
        self.assertEqual(calc["reasoning_tokens"], 64)
        # (41*1.5 + 64*7.5)/1e6 * 160 = 0.08664
        self.assertAlmostEqual(calc["cost_jpy"], 0.08664, places=6)

    def test_fail_closed_when_edge_offline(self):
        cfg = self._base_cfg()
        bal_dir = self._write_state(promo=600.0, heartbeat_age_sec=300)
        res = g.evaluate_gate(cfg, balance_dir_override=bal_dir, allow_refresh=False)
        self.assertFalse(res["allowed"])
        self.assertFalse(res["edge_online"])
        self.assertIn("离线", res["block_reason"])

    def test_blocks_when_effective_promo_hits_stop_threshold_due_to_lag(self):
        cfg = self._base_cfg(stop_threshold_jpy=150.0)
        bal_dir = self._write_state(promo=155.0, heartbeat_age_sec=5, checked_age_sec=1)
        now_iso = dt.datetime.now(dt.timezone.utc).isoformat().replace("+00:00", "Z")
        g.LEDGER_PATH.write_text(
            json.dumps(
                {
                    "daily": {},
                    "entries": [
                        {
                            "ts_iso": now_iso,
                            "model": "gemini-4-helium",
                            "input_tokens": 1000,
                            "cached_tokens": 0,
                            "output_tokens": 500,
                            "reasoning_tokens": 0,
                            "cost_jpy": 6.0,
                        }
                    ],
                    "snapshot_history": [],
                }
            ),
            encoding="utf-8",
        )
        res = g.evaluate_gate(cfg, balance_dir_override=bal_dir, allow_refresh=False)
        self.assertFalse(res["allowed"])
        self.assertAlmostEqual(res["effective_promo_jpy"], 149.0, places=3)

    def test_daily_cap_null_allows_and_cap_blocks(self):
        bal_dir = self._write_state(promo=600.0, heartbeat_age_sec=5)
        today_key = dt.datetime.now().strftime("%Y-%m-%d")
        g.LEDGER_PATH.write_text(
            json.dumps(
                {
                    "daily": {today_key: {"spend_jpy": 50.0, "requests": 10}},
                    "entries": [],
                    "snapshot_history": [],
                }
            ),
            encoding="utf-8",
        )
        res_null = g.evaluate_gate(
            self._base_cfg(daily_cap_jpy=None),
            balance_dir_override=bal_dir,
            allow_refresh=False,
        )
        self.assertTrue(res_null["allowed"])
        self.assertIsNone(res_null["daily_cap_jpy"])

        res_cap = g.evaluate_gate(
            self._base_cfg(daily_cap_jpy=30.0),
            balance_dir_override=bal_dir,
            allow_refresh=False,
        )
        self.assertFalse(res_cap["allowed"])
        self.assertIn("上限", res_cap["block_reason"])


if __name__ == "__main__":
    unittest.main()
