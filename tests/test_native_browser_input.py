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


@pytest.mark.parametrize("fail_at",["mousePressed","mouseReleased"])
def test_timeout_never_replays(fail_at):
    session=Mock(); kinds=[]
    def call(command,params,**kw):
        kinds.append(params["type"])
        if kinds[-1]==fail_at:raise TimeoutError()
    session.call.side_effect=call
    with pytest.raises(TimeoutError):click_once(session,[12,34],confirm_before_press=lambda:None)
    assert kinds.count(fail_at)==1 and kinds[-1]==fail_at
