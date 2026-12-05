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

# Chromium may acknowledge input while its occluded renderer is not drawing.
# A bounded double-frame check is read-only and does not alter visibility,
# scheduling, focus, browser configuration, or the page's marketplace state.
_RENDER_READY_JS = r"""new Promise(resolve => {
    let settled = false, first = 0, second = 0;
    const finish = ready => {
        if (settled) return;
        settled = true;
        clearTimeout(timer);
        cancelAnimationFrame(first);
        cancelAnimationFrame(second);
        resolve(ready && document.visibilityState === 'visible');
    };
    const timer = setTimeout(() => finish(false), 1200);
    if (document.visibilityState !== 'visible') return finish(false);
    first = requestAnimationFrame(() => {
        second = requestAnimationFrame(() => finish(true));
    });
})"""


def renderer_ready(session) -> bool:
    """False for hidden, suspended, unresponsive or unverifiable renderers."""
    try:
        return session.evaluate(_RENDER_READY_JS, await_promise=True, timeout=3) is True
    except (TimeoutError, WebSocketTimeoutException, WebSocketConnectionClosedException, RuntimeError):
        return False


def require_renderer_ready(session) -> None:
    try:
        ready = renderer_ready(session)
    except OSError:
        # A socket failure after a claim must enter the same local fault hold.
        # Preclaim callers still distinguish a transport failure from occlusion.
        ready = False
    if not ready:
        raise RuntimeError("NATIVE_PRICING_RENDERER_NOT_READY") from None
