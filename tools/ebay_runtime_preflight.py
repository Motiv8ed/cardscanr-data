#!/usr/bin/env python3
"""Fail-closed local pricing startup check; never launches a browser or navigates."""
from __future__ import annotations

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from cardscanr_market_engine.local_browser_runtime import probe_pre_live_runtime
from cardscanr_market_engine.providers.search_entry_contract import resolved_ebay_browser_nav_mode


def readiness():
    try:
        mode = resolved_ebay_browser_nav_mode()
        if mode not in {"linux_x11", "desktop_win32", "desktop", "real_desktop"}:
            return {"ready": False, "reason": "unsupported_navigation_mode"}
        receipt = probe_pre_live_runtime(runtime_mode="COLD_START")
        ready = (isinstance(receipt, dict)
                 and receipt.get("ready") is True
                 and receipt.get("cdpReady") is True
                 and receipt.get("chromeWindowReady") is True)
        if mode == "linux_x11":
            ready = ready and all(receipt.get(key) is True for key in (
                "xvfbReady", "x11NavigationRuntimeReady", "preSubmitGuiReady"))
        if mode in {"desktop_win32", "desktop", "real_desktop"}:
            ready = ready and receipt.get("pricingTabVisibility") in {"visible", "hidden"}
            if receipt.get("reasonCodes") == ["NATIVE_PRICING_TAB_STATE_UNKNOWN"]:
                return {"ready": False, "reason": "native_pricing_tab_state_unknown"}
        return {"ready": bool(ready), "reason": "ready" if ready else "local_runtime_not_ready"}
    except Exception:
        # Do not disclose raw exception strings or browser target URLs.
        return {"ready": False, "reason": "local_runtime_probe_failed"}


def main():
    receipt = readiness()
    print(json.dumps(receipt))
    return 0 if receipt["ready"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
