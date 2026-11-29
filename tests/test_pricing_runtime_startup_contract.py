import unittest
from pathlib import Path
from unittest.mock import patch

from tools import ebay_runtime_preflight as preflight


class StartupContractTests(unittest.TestCase):
    def test_linux_requires_all_readiness_fields(self):
        complete = dict(ready=True, cdpReady=True, chromeWindowReady=True,
                        xvfbReady=True, x11NavigationRuntimeReady=True, preSubmitGuiReady=True)
        with patch.object(preflight, "resolved_ebay_browser_nav_mode", return_value="linux_x11"):
            with patch.object(preflight, "probe_pre_live_runtime", return_value=complete) as probe:
                self.assertTrue(preflight.readiness()["ready"])
                probe.assert_called_once_with(runtime_mode="COLD_START")
            for field in complete:
                with self.subTest(field=field), patch.object(preflight, "probe_pre_live_runtime",
                        return_value={**complete, field: False}):
                    self.assertFalse(preflight.readiness()["ready"])

    def test_native_does_not_require_xvfb(self):
        with patch.object(preflight, "resolved_ebay_browser_nav_mode", return_value="desktop_win32"), \
             patch.object(preflight, "probe_pre_live_runtime", return_value={
                 "ready":True,"cdpReady":True,"chromeWindowReady":True}):
            self.assertTrue(preflight.readiness()["ready"])

    def test_unknown_mode_and_exceptions_fail_closed(self):
        with patch.object(preflight, "resolved_ebay_browser_nav_mode", return_value="unknown"), \
             patch.object(preflight, "probe_pre_live_runtime") as probe:
            self.assertFalse(preflight.readiness()["ready"])
            probe.assert_not_called()
        with patch.object(preflight, "resolved_ebay_browser_nav_mode", return_value="linux_x11"), \
             patch.object(preflight, "probe_pre_live_runtime", side_effect=RuntimeError("private")):
            self.assertNotIn("private", str(preflight.readiness()))
            self.assertEqual(preflight.main(),1)

    def test_launcher_caps_and_gate_precede_start(self):
        path=Path(__file__).resolve().parents[1]/"scripts"/"ensure_live_ebay_pricing_runtime.ps1"
        source=path.read_text()
        worker=source.split("function Ensure-Worker {",1)[1].split("function Ensure-Scheduler {",1)[0]
        for key,value in {"MARKET_WORKER_ENFORCE_SAFETY_BUDGET":"true",
                          "MAX_LIVE_SUBMISSIONS_PER_HOUR":"60",
                          "MAX_LIVE_SUBMISSIONS_PER_DAY":"300",
                          "MAX_CONSECUTIVE_TRANSIENT_MARKETPLACE_FAILURES":"3",
                          "MAX_TRANSIENT_MARKETPLACE_FAILURES_PER_HOUR":"5"}.items():
            self.assertIn(f'$env:{key} = "{value}"',worker)
        self.assertLess(worker.index('if (-not $ready)'),worker.index('Start-Process'))
        self.assertIn('status = "local_browser_preflight_blocked"',worker)
        self.assertLess(worker.index('if ($existing.Count -gt 0)'),worker.index('$preflight ='))


if __name__ == "__main__":
    unittest.main()
