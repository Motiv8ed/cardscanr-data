"""Offline regressions for asynchronously rendered native sold controls."""
from contextlib import nullcontext
from types import SimpleNamespace
from urllib.parse import urlencode

import pytest

from cardscanr_market_engine.providers import desktop_win32_ebay_nav as nav


@pytest.mark.parametrize("case", ["delayed", "missing", "no_evidence", "challenge", "hidden", "unknown", "obscured"])
def test_native_sold_filter_readiness(monkeypatch, case):
    query = "Golduck 55 151 Pokemon"
    result_url = nav._ORIGIN + "/sch/i.html?" + urlencode({"_nkw": query})
    base = {"url": nav._HOME, "title": "Fixture", "body": "", "field": True,
            "query": query, "form": nav._ORIGIN + "/sch/i.html", "method": "get",
            "submit": True, "sold": False, "challengeUi": {}, "visibility": "visible"}
    normal = dict(base, url=result_url)
    control = dict(normal, sold=True)
    sold_url = dict(control, url=result_url + "&LH_Sold=1")
    verified = dict(sold_url, body="Sold 1 Dec 2026")
    # Simulate the new search URL appearing before its filter, and the sold
    # URL appearing before any independently verifiable sold evidence.
    states = [base, base, base, normal]
    if case == "missing":
        states += [normal]
    elif case == "challenge":
        states += [dict(control, title="fixture challenge")]
    else:
        states += [control, control, sold_url]
        if case in {"delayed", "hidden"}:
            states += [verified]
    if case == "hidden": states = [dict(state, visibility="hidden") for state in states]
    if case == "unknown": states = [dict(base, visibility=None)]
    calls = []
    emitted = []
    ticks = iter(range(1000))
    monkeypatch.setattr(nav.time, "monotonic", lambda: next(ticks))
    monkeypatch.setattr(nav.time, "sleep", lambda _: None)
    monkeypatch.setattr(nav, "_read", lambda *_: ("target", states.pop(0) if len(states)>1 else states[0]))
    monkeypatch.setattr(nav, "_require_gate", lambda _: None)
    monkeypatch.setattr(nav, "browser_lock", nullcontext)
    monkeypatch.setattr(nav, "listener_owner", lambda: 42)
    monkeypatch.setattr(nav, "_window", lambda _: 1)
    monkeypatch.setattr(nav, "has_search_submission_started", lambda _: False)
    monkeypatch.setattr(nav, "emit_search_submission_started",
                        lambda **kw: (emitted.append(kw) or SimpleNamespace(to_dict=lambda: {})))
    order = []
    def activate(target, state, control, **kw):
        if kw.get("prepare_only"):
            assert control == "submit" and not emitted
            order.append("preflight")
            if case == "obscured":
                raise RuntimeError("Rendered pricing control changed or is obscured")
            return
        if control == "submit":
            assert order == ["preflight"] and len(emitted) == 1
        calls.append(control)
    monkeypatch.setattr(nav, "_activate_control", activate)
    original_check = nav._check_page
    def check(state, **kwargs):
        if state["title"] == "fixture challenge":
            raise RuntimeError("CHALLENGE_REQUIRED")
        original_check(state, **kwargs)
    monkeypatch.setattr(nav, "_check_page", check)
    r = nav.navigate_query_to_sold(query, reset_homepage=False,
                                  attempt_id="fixture", price_key_id="fixture-key")
    if case == "unknown":
        assert not r.ok and r.error == "NATIVE_PRICING_TAB_STATE_UNKNOWN"
        assert not emitted and not calls
        return
    if case == "obscured":
        assert not r.ok and not emitted and not calls
        assert r.diagnostics["search"]["stage"] == "submit_preflight"
        return
    assert len(emitted) == 1
    assert calls.count("submit") == 1
    if case in {"delayed", "hidden"}:
        assert r.ok and r.sold_state_verified and calls == ["submit", "sold"]
        assert r.diagnostics["search"]["stage"] == "complete"
    elif case == "missing":
        assert not r.ok and calls == ["submit"]
        assert r.diagnostics["search"]["stage"] == "results_and_sold_control"
    elif case == "challenge":
        assert not r.ok and r.challenge and calls == ["submit"]
    else:
        assert not r.ok and not r.sold_state_verified and calls == ["submit", "sold"]
        assert r.diagnostics["search"]["stage"] == "sold_result_verification"
