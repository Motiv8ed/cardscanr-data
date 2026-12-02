"""Serialized browser-local input, adapted from Studio capture/cdp_lib.mjs.

No OS input, focus or visibility changes. Caller holds the dedicated browser
lock, verifies the rendered control, and owns the one-attempt request budget.
Never replay a press or release on timeout.
"""
from __future__ import annotations

import time


def click_once(session, point, *, confirm_before_press, trace=None):
    x, y = point
    session.call("Input.dispatchMouseEvent", {"type": "mouseMoved", "x": x, "y": y}, timeout=4)
    time.sleep(0.03)
    confirm_before_press()
    session.call("Input.dispatchMouseEvent", {"type": "mousePressed", "x": x, "y": y,
                 "button": "left", "buttons": 1, "clickCount": 1}, timeout=4)
    if trace is not None:
        trace.bump("pressAcknowledged")
    time.sleep(0.06)
    session.call("Input.dispatchMouseEvent", {"type": "mouseReleased", "x": x, "y": y,
                 "button": "left", "buttons": 0, "clickCount": 1}, timeout=4)
    if trace is not None:
        trace.bump("releaseAcknowledged")
    time.sleep(0.03)
