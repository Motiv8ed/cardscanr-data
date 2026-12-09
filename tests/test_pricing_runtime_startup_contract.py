import unittest
import json
import os
import subprocess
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
                 "ready":True,"cdpReady":True,"chromeWindowReady":True,"pricingTabVisible":True,"pricingTabVisibility":"visible"}):
            self.assertTrue(preflight.readiness()["ready"])

    def test_native_missing_visibility_blocks_start(self):
        for receipt in (
            dict(ready=True, cdpReady=True, chromeWindowReady=True),
            dict(ready=False, cdpReady=True, chromeWindowReady=True,
                 pricingTabVisible=False, reasonCodes=["NATIVE_PRICING_TAB_STATE_UNKNOWN"]),
        ):
            with patch.object(preflight, "resolved_ebay_browser_nav_mode", return_value="desktop_win32"), \
                 patch.object(preflight, "probe_pre_live_runtime", return_value=receipt):
                result = preflight.readiness()
                self.assertFalse(result["ready"])
                if "reasonCodes" in receipt:
                    self.assertEqual(result["reason"], "native_pricing_tab_state_unknown")

    def test_native_known_background_tab_can_pass_local_readiness(self):
        with patch.object(preflight, "resolved_ebay_browser_nav_mode", return_value="desktop_win32"), patch.object(preflight, "probe_pre_live_runtime", return_value=dict(ready=True, cdpReady=True, chromeWindowReady=True, pricingTabVisible=False, pricingTabVisibility="hidden")):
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

    @unittest.skipUnless(os.name == "nt", "native PowerShell configuration test")
    def test_scheduled_native_scope_overrides_stale_process_configuration(self):
        helper = Path(__file__).resolve().parents[1] / "scripts/live_ebay_worker_config.ps1"
        shell = Path(os.environ["SystemRoot"]) / "System32/WindowsPowerShell/v1.0/powershell.exe"
        script = (
            ". '" + str(helper).replace("'", "''") + "'; "
            "Set-NativeWindowsPricingRuntimeScope; "
            "@{mode=$env:EBAY_BROWSER_NAV_MODE;worker=$env:MARKET_WORKER_ALLOWED_MARKETS;"
            "scheduler=$env:MARKET_SCHEDULER_ALLOWED_MARKETS;"
            "fallback=[string]$env:MARKET_EBAY_FALLBACK_MARKETPLACES;"
            "hold=$env:OWNED_DAILY_FULL_ENABLE;cap=$env:MAX_LIVE_SUBMISSIONS_PER_DAY} "
            "| ConvertTo-Json -Compress"
        )
        env = {**os.environ, "EBAY_BROWSER_NAV_MODE": "linux_x11",
               "MARKET_WORKER_ALLOWED_MARKETS": "AU,US,GB,CA",
               "MARKET_SCHEDULER_ALLOWED_MARKETS": "AU,US,GB,CA",
               "MARKET_EBAY_FALLBACK_MARKETPLACES": "US",
               "OWNED_DAILY_FULL_ENABLE": "false", "MAX_LIVE_SUBMISSIONS_PER_DAY": "300"}
        result = subprocess.run([str(shell), "-NoProfile", "-NonInteractive", "-Command", script],
                                env=env, capture_output=True, text=True, check=True, timeout=15)
        self.assertEqual(json.loads(result.stdout), {
            "mode": "desktop_win32", "worker": "AU", "scheduler": "AU",
            "fallback": "", "hold": "false", "cap": "300"})

    def test_hidden_launcher_resolves_script_relative_to_itself(self):
        source = (Path(__file__).resolve().parents[1] / "scripts" / "ensure_live_ebay_pricing_runtime_hidden.vbs").read_text(encoding="utf-8-sig")
        self.assertIn('fso.GetParentFolderName(WScript.ScriptFullName)', source)
        self.assertIn('If Not fso.FileExists(ps1) Then WScript.Quit 2', source)
        self.assertNotIn('D:\\cardscanr-data', source)
        self.assertIn('sh.Run cmd, 0, True', source)

    def test_launcher_caps_and_gate_precede_start(self):
        path=Path(__file__).resolve().parents[1]/"scripts"/"ensure_live_ebay_pricing_runtime.ps1"
        source=path.read_text()
        worker=source.split("function Ensure-Worker {",1)[1].split("function Ensure-Scheduler {",1)[0]
        for key,value in {"MARKET_WORKER_ENFORCE_SAFETY_BUDGET":"true",
                          "MAX_LIVE_SUBMISSIONS_PER_HOUR":"60",
                          "MAX_CONSECUTIVE_TRANSIENT_MARKETPLACE_FAILURES":"3",
                          "MAX_TRANSIENT_MARKETPLACE_FAILURES_PER_HOUR":"5"}.items():
            self.assertIn(f'$env:{key} = "{value}"',worker)
        policy_path = path.parents[1] / "config/native_au_pricing_budget.json"
        policy = json.loads(policy_path.read_text(encoding="utf8"))
        self.assertEqual(policy, {"combinedDailyLimit": 300, "reservedRecoverySlots": 1})
        daily_cap = "$env:MAX_LIVE_SUBMISSIONS_PER_DAY = [string]($dailyPolicy.combinedDailyLimit - $dailyPolicy.reservedRecoverySlots)"
        self.assertLess(worker.index("config\\native_au_pricing_budget.json"), worker.index(daily_cap))
        self.assertLess(worker.index(daily_cap), worker.index('$preflight ='))
        self.assertLess(worker.index('Set-NativeWindowsPricingRuntimeScope'), worker.index('$preflight ='))
        scheduler = source.split("function Ensure-Scheduler {", 1)[1].split("function Show-Status", 1)[0]
        self.assertLess(scheduler.index('Set-NativeWindowsPricingRuntimeScope'), scheduler.index('Start-Process'))
        self.assertIn('allowedMarkets = $env:MARKET_SCHEDULER_ALLOWED_MARKETS', scheduler)
        self.assertLess(worker.index('if (-not $ready)'),worker.index('Start-Process'))
        self.assertIn('status = "local_browser_preflight_blocked"',worker)
        self.assertLess(worker.index('if ($existing.Count -gt 0)'),worker.index('$preflight ='))


if __name__ == "__main__":
    unittest.main()
