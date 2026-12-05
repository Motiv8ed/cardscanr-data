from unittest.mock import Mock
import pytest
from cardscanr_market_engine.providers.native_browser_input import click_once


def test_studio_sequence_uses_one_session_and_no_focus_commands(monkeypatch):
    from cardscanr_market_engine.providers import native_browser_input as mod
    events=[]
    monkeypatch.setattr(mod.time, "sleep", lambda t: events.append(t))
    session=Mock(); session.call.side_effect=lambda command, params, **kw: events.append((command, params["type"]))
    trace=Mock(); click_once(session,[12,34],confirm_before_press=lambda:events.append("recheck"),trace=trace)
    assert events==[("Input.dispatchMouseEvent","mouseMoved"),.03,"recheck",("Input.dispatchMouseEvent","mousePressed"),.06,("Input.dispatchMouseEvent","mouseReleased"),.03]
    assert [c.args[0] for c in trace.bump.call_args_list]==["pressAcknowledged","releaseAcknowledged"]


def test_changed_control_stops_before_press():
    session=Mock(); guard=Mock(side_effect=RuntimeError("changed"))
    with pytest.raises(RuntimeError,match="changed"):click_once(session,[12,34],confirm_before_press=guard)
    assert session.call.call_count==1


@pytest.mark.parametrize("fail_at,stage",[("mouseMoved","MOVE"),("mousePressed","PRESS"),("mouseReleased","RELEASE")])
def test_timeout_never_replays(fail_at,stage):
    session=Mock(); kinds=[]
    def call(command,params,**kw):
        kinds.append(params["type"])
        if kinds[-1]==fail_at:raise TimeoutError()
    session.call.side_effect=call
    with pytest.raises(RuntimeError,match=f"SOLD_INPUT_{stage}_TIMEOUT"):click_once(session,[12,34],confirm_before_press=lambda:None)
    assert kinds.count(fail_at)==1 and kinds[-1]==fail_at


@pytest.mark.parametrize("reason",["TIMEOUT","DISCONNECTED","ERROR"])
@pytest.mark.parametrize("stage",["MOVE","PRESS","RELEASE","RECHECK"])
def test_bounded_input_diagnostics(stage,reason):
    from websocket import WebSocketTimeoutException, WebSocketConnectionClosedException
    from cardscanr_market_engine.providers.native_browser_input import input_step
    from cardscanr_market_engine.native_au_pricing_recovery import _safe_navigation_failure
    from cardscanr_market_engine.providers.errors import ProviderError
    exc={"TIMEOUT":WebSocketTimeoutException,"DISCONNECTED":WebSocketConnectionClosedException,"ERROR":RuntimeError}[reason]
    with pytest.raises(RuntimeError) as err:input_step(stage,Mock(side_effect=exc("private-data")))
    code=f"SOLD_INPUT_{stage}_{reason}"
    assert str(err.value)==code
    assert _safe_navigation_failure(ProviderError("fixture",diagnostics={"desktopNav":{"search":{"stage":"sold_click","resultCode":code}}}))=={"navigationStage":"sold_click","navigationCode":code}


@pytest.mark.parametrize("last_check,expected",[([12,34],None),(None,"SOLD_POINT_RECHECK_FAILED"),("challenge","CHALLENGE_REQUIRED"),("unknown_visibility","NATIVE_PRICING_TAB_STATE_UNKNOWN")])
def test_activation_rechecks_without_scrolling_and_stops_on_change(monkeypatch,last_check,expected):
    from cardscanr_market_engine.providers import desktop_win32_ebay_nav as nav
    session=Mock();session.evaluate_function.side_effect=[[12,34],[12,34],last_check]
    monkeypatch.setattr(nav,"_page_socket",lambda _: ("target","fixture-socket"))
    monkeypatch.setattr(nav,"DirectCdpSession",lambda *a,**kw:session)
    monkeypatch.setattr(nav,"_require_gate",lambda _:None)
    if expected:
        with pytest.raises(RuntimeError,match=expected):nav._activate_control("target",{"url":"fixture"},"sold")
    else:nav._activate_control("target",{"url":"fixture"},"sold")
    checks=[c.args[1] for c in session.evaluate_function.call_args_list]
    assert "verifyOnly" not in checks[0]
    assert all(c["verifyOnly"] and c["expectedPoint"]==[12,34] for c in checks[1:])
    assert [c.args[1]["type"] for c in session.call.call_args_list]==([] if expected else ["rawKeyDown","keyUp"])


def test_delayed_ack_has_bounded_wait_and_never_replays(monkeypatch):
    from cardscanr_market_engine.providers import native_browser_input as mod
    monkeypatch.setattr(mod.time,"sleep",lambda _:None)
    session=Mock();sent=[]
    def call(command,params,*,timeout):
        sent.append(params["type"])
        # Simulated Chrome response latency beyond old four-second deadline.
        assert 7 < timeout <= 12
    session.call.side_effect=call
    click_once(session,[12,34],confirm_before_press=lambda:None)
    assert sent==["mouseMoved","mousePressed","mouseReleased"]


@pytest.mark.parametrize("failure", [None, "rawKeyDown", "keyUp"])
def test_link_activation_is_single_and_never_replayed(failure):
    from cardscanr_market_engine.providers.native_browser_input import activate_link_once
    s=Mock(); guard=Mock(); sent=[]
    def send(method, params, **kw):
        assert method == "Input.dispatchKeyEvent"
        assert params["key"] == "Enter" and params["code"] == "Enter"
        assert guard.call_count == 1
        sent.append(params["type"])
        if failure == params["type"]:
            raise TimeoutError()
    s.call.side_effect=send
    trace=Mock()
    if failure:
        with pytest.raises(RuntimeError,match="SOLD_INPUT_KEY_"):
            activate_link_once(s,confirm_before_press=guard,trace=trace)
    else:
        activate_link_once(s,confirm_before_press=guard,trace=trace)
    assert sent == (["rawKeyDown"] if failure=="rawKeyDown" else ["rawKeyDown","keyUp"])
    assert [c.args[0] for c in trace.bump.call_args_list] == (
        [] if failure=="rawKeyDown" else ["keyDownAcknowledged"] if failure=="keyUp"
        else ["keyDownAcknowledged","keyUpAcknowledged"])


def test_changed_link_focus_prevents_keyboard_dispatch():
    from cardscanr_market_engine.providers.native_browser_input import activate_link_once
    s=Mock()
    with pytest.raises(RuntimeError, match="focus lost"):
        activate_link_once(s,confirm_before_press=Mock(side_effect=RuntimeError("focus lost")))
    s.call.assert_not_called()
