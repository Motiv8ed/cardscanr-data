"""Serialized browser-local input, adapted from Studio capture/cdp_lib.mjs.

No OS input, focus or visibility changes. Caller holds the dedicated browser
lock, verifies the rendered control, and owns the one-attempt request budget.
Never replay a press or release on timeout.
"""
from __future__ import annotations

import time
from websocket import WebSocketTimeoutException, WebSocketConnectionClosedException


def input_step(stage, action):
    """Preserve a bounded local failure reason, never raw CDP data."""
    try:
        return action()
    except (TimeoutError, WebSocketTimeoutException):
        raise RuntimeError(f"SOLD_INPUT_{stage}_TIMEOUT") from None
    except WebSocketConnectionClosedException:
        raise RuntimeError(f"SOLD_INPUT_{stage}_DISCONNECTED") from None
    except RuntimeError:
        raise RuntimeError(f"SOLD_INPUT_{stage}_ERROR") from None


# Allow a bounded acknowledgement window for the same input command when
# Chrome is busy. Never resend an uncertain command or change focus/visibility.
INPUT_ACK_TIMEOUT_SECONDS = 12.0


def click_once(session, point, *, confirm_before_press, trace=None):
    x, y = point
    input_step("MOVE", lambda: session.call("Input.dispatchMouseEvent", {"type": "mouseMoved", "x": x, "y": y}, timeout=INPUT_ACK_TIMEOUT_SECONDS))
    time.sleep(0.03)
    confirm_before_press()
    input_step("PRESS", lambda: session.call("Input.dispatchMouseEvent", {"type": "mousePressed", "x": x, "y": y,
                 "button": "left", "buttons": 1, "clickCount": 1}, timeout=INPUT_ACK_TIMEOUT_SECONDS))
    if trace is not None:
        trace.bump("pressAcknowledged")
    time.sleep(0.06)
    input_step("RELEASE", lambda: session.call("Input.dispatchMouseEvent", {"type": "mouseReleased", "x": x, "y": y,
                 "button": "left", "buttons": 0, "clickCount": 1}, timeout=INPUT_ACK_TIMEOUT_SECONDS))
    if trace is not None:
        trace.bump("releaseAcknowledged")
    time.sleep(0.03)

def activate_link_once(session, *, confirm_before_press, trace=None):
    """Activate an already focused, independently verified link with Enter.

    This is one normal keyboard activation, not a pointer retry or URL
    navigation. The caller must verify the same rendered link and gate
    immediately before the keydown. Never resend an uncertain key event.
    """
    confirm_before_press()
    key = {"key": "Enter", "code": "Enter", "windowsVirtualKeyCode": 13,
           "nativeVirtualKeyCode": 13}
    input_step("KEY_DOWN", lambda: session.call(
        "Input.dispatchKeyEvent", {"type": "rawKeyDown", **key},
        timeout=INPUT_ACK_TIMEOUT_SECONDS))
    if trace is not None:
        trace.bump("keyDownAcknowledged")
    input_step("KEY_UP", lambda: session.call(
        "Input.dispatchKeyEvent", {"type": "keyUp", **key},
        timeout=INPUT_ACK_TIMEOUT_SECONDS))
    if trace is not None:
        trace.bump("keyUpAcknowledged")
