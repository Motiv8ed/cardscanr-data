from unittest.mock import patch
import pytest
from cardscanr_market_engine.local_browser_runtime import probe_pre_live_runtime
from cardscanr_market_engine.providers import desktop_win32_ebay_nav as nav
from cardscanr_market_engine import native_windows_pricing_browser as chrome

@pytest.mark.parametrize("visibility", ["visible", "hidden", None])
def test_local_native_preflight_never_launches_or_navigates(visibility):
    state = {"visibility": visibility}
    with patch("cardscanr_market_engine.providers.search_entry_contract.resolved_ebay_browser_nav_mode", return_value="desktop_win32"), patch.object(chrome, "listener_owner", return_value=42), patch.object(nav, "_window"), patch.object(nav, "_read", return_value=("fixture", state)), patch.object(nav, "_check_page"), patch.object(chrome, "ensure_browser") as launch:
        result = probe_pre_live_runtime()
    assert result["cdpReady"] and result["chromeWindowReady"]
    assert result["ready"] == (visibility in {"visible", "hidden"})
    assert result["pricingTabVisible"] == (visibility == "visible")
    if visibility is None: assert result["reasonCodes"] == ["NATIVE_PRICING_TAB_STATE_UNKNOWN"]
    else: assert result["pricingTabVisibility"] == visibility
    launch.assert_not_called()
