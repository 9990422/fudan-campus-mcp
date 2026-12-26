from pathlib import Path
import runpy
import unittest
from unittest.mock import Mock, patch


class ReleaseCheck(unittest.TestCase):
    def setUp(self):
        self.check = runpy.run_path(str(Path(__file__).resolve().parents[1] / "deploy" / "wait-tunnel-ready.py"))
        self.metric = 'commands_poll_last_successful_timestamp_seconds{channel="mock"} '

    def test_ignore_unrelated_stale_or_invalid_metrics(self):
        recent = self.check["recent_poll"]
        for value in ("0", "939", "1001", "nan", "inf", "bad"):
            self.assertFalse(recent(self.metric + value, 1000))
        self.assertFalse(recent("other_" + self.metric + "1000", 1000))
        self.assertTrue(recent(self.metric + "9.995e2", 1000))

    def test_ready_alone_is_not_enough(self):
        get = Mock(side_effect=["", "ok", self.metric+"0", "ok", self.metric+"998"])
        main = self.check["main"]
        with patch.dict(main.__globals__, {"read":get}), patch("time.time",return_value=1000), \
                patch("time.sleep"), patch("builtins.print"):
            main()
        self.assertEqual(get.call_count,5)
