"""Windows rendered-UI navigation on the verified dedicated pricing browser."""
from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
import ctypes
from ctypes import wintypes
from dataclasses import dataclass
import os
from pathlib import Path
import time
from typing import Any, Callable
from urllib.parse import parse_qs, urlsplit
from websocket import WebSocketTimeoutException

from ..ebay_browser_work_gate import evaluate_native_browser_work_gate
from ..live_navigation_attempt import emit_search_submission_started, has_search_submission_started
from ..marketplace_gate_url import is_marketplace_gate_page
from ..native_windows_pricing_browser import (
    PORT as DEFAULT_CDP_PORT, browser_lock, cdp_json, ensure_browser,
    listener_owner, valid_socket,
)
from ..navigation_runtime_context import PRE_SUBMIT_QUERY_READY, pre_submit_only_requested
from .post_sold_capture_cdp import CHALLENGE_UI_JS, DirectCdpSession
from .native_search_trace import NativeSearchTrace, document_snapshot, safe_destination

_HOME = "https://www.ebay.com.au/"
_ORIGIN = "https://www.ebay.com.au"
_CONTROLS = r"""
    const visible = e => e.getClientRects().length && getComputedStyle(e).visibility === 'visible';
    const label = e => (e.getAttribute('aria-label') || e.innerText || e.value || e.placeholder || '').trim();
    const fields = [...document.querySelectorAll('input[name="_nkw"]')]
        .filter(e => !e.disabled && !e.readOnly && visible(e));
    const field = fields.length === 1 ? fields[0] : null;
    const buttons = [...(field?.form?.elements || [])].filter(e =>
        e.type === 'submit' && !e.disabled && visible(e) && label(e).toLowerCase() === 'search');
    const sold = [...document.querySelectorAll('a,label,button,[role="checkbox"],input[type="checkbox"]')]
        .filter(e => label(e) === 'Sold items' && !e.disabled && visible(e));
    const point = e => {
        if (!e) return null;
        const r = e.getBoundingClientRect();
        const x = r.x + r.width / 2, y = r.y + r.height / 2;
        return r.width > 0 && r.height > 0 && e.contains(document.elementFromPoint(x, y))
            ? [x, y] : null;
    };
    const controls = {field, submit: buttons.length === 1 ? buttons[0] : null,
                      sold: sold.length === 1 ? sold[0] : null};
    // Only the known optional AU app advert, never a login or access dialog.
    const appPromoClose = () => {
        if (location.pathname !== '/' || !controls.submit || point(controls.submit)) return null;
        const dialogs = [...document.querySelectorAll('[role="dialog"].lightbox-dialog')].filter(visible);
        if (dialogs.length !== 1) return null;
        const d = dialogs[0];
        if (d.querySelector('iframe, input, form, [role="alert"]')) return null;
        const heading = d.querySelector('h1,h2,h3,[role="heading"]');
        if (heading?.innerText.trim() !== 'Get AU $10.00 off when you purchase in our app!') return null;
        const r = controls.submit.getBoundingClientRect();
        if (!d.contains(document.elementFromPoint(r.x + r.width / 2, r.y + r.height / 2))) return null;
        const buttons = d.querySelectorAll('button.lightbox-dialog__close[aria-label="Close"]');
        const close = buttons.length === 1 ? buttons[0] : null;
        return close && !close.disabled && visible(close) && point(close) ? close : null;
    };
"""
_CHALLENGE_UI = "(" + CHALLENGE_UI_JS + ")()"
_STATE = "(() => {" + _CONTROLS + r"""
    const navigationEntry = performance.getEntriesByType('navigation')[0];
    const responseStatus = navigationEntry?.responseStatus;
    return {url: location.href, title: document.title, body: document.body?.innerText.slice(0, 60000) || '',
        documentHttpStatus: Number.isInteger(responseStatus) && responseStatus >= 100 && responseStatus <= 599
            ? responseStatus : null,
        documentNavigationType: navigationEntry?.type || null,
        documentRedirectCount: Number.isInteger(navigationEntry?.redirectCount) ? navigationEntry.redirectCount : null,
        field: !!field, query: field?.value, form: field?.form?.action, method: field?.form?.method,
        submit: !!controls.submit, knownSearchPromo: !!appPromoClose(),
        submitReachable: !!point(controls.submit), fieldReachable: !!point(field),
        sold: !!controls.sold, soldDestination: controls.sold?.tagName === 'A' ? controls.sold.href : null, visibility: document.visibilityState, challengeUi: """ + _CHALLENGE_UI + """};
})()"""

_recovery_guard: ContextVar[Callable[[str | None], None] | None] = ContextVar(
    "native_recovery_browser_guard", default=None,
)


@contextmanager
def recovery_browser_scope(guard: Callable[[str | None], None]):
    token = _recovery_guard.set(guard)
    try:
        yield
    finally:
        _recovery_guard.reset(token)


def verify_recovery_browser(target: str | None = None) -> bool:
    guard = _recovery_guard.get()
    if guard is None:
        return False
    guard(target)
    return True



@dataclass
class DesktopNavResult:
    ok: bool
    query: str
    search_success: bool
    sold_click_success: bool
    sold_state_verified: bool
    url: str
    title: str
    sorry: bool
    challenge: bool
    sold_date_lines: int
    error: str | None = None
    diagnostics: dict[str, Any] | None = None


def ensure_chrome_with_cdp(*, profile_dir: Path | None = None, cdp_port: int = DEFAULT_CDP_PORT,
                           start_url: str = "about:blank") -> dict:
    if profile_dir is not None or cdp_port != DEFAULT_CDP_PORT or start_url != "about:blank":
        raise RuntimeError("Native pricing requires its dedicated profile, port and blank startup")
    return ensure_browser()


def _origin(url: str) -> bool:
    parts = urlsplit(url)
    return f"{parts.scheme}://{parts.netloc}" == _ORIGIN


def _select_browser_window(windows: list[dict]) -> int:
    """Allow only a single main window and its noninteractive status bubble.

    Chromium may expose its link-hover status bubble as a visible owned
    Chrome_WidgetWin_1. Never treat another independent browser window,
    a dialog, or an ambiguous owned popup as the verified pricing window.
    """
    main = [w for w in windows if not w["owner"] and w["style"] & 0x00C00000 == 0x00C00000
            and not w["style"] & 0x80000000]
    if len(main) != 1:
        raise RuntimeError("NATIVE_PRICING_WINDOW_UNVERIFIED")
    window = main[0]
    for w in windows:
        if w is window:
            continue
        left, top, right, bottom = w["rect"]
        ml, mt, mr, mb = window["rect"]
        # Observed Chrome status bubble: empty title, directly owned,
        # WS_POPUP, WS_EX_TOOLWINDOW | WS_EX_NOACTIVATE, narrow bottom strip.
        if not (w["owner"] == window["hwnd"] and w["titleEmpty"]
                and w["style"] & 0x80000000 and not w["style"] & 0x00C00000
                and w["exstyle"] & 0x08000080 == 0x08000080
                and 0 < bottom - top <= 64 and 0 < right - left <= mr - ml
                and ml <= left < right <= mr and mt <= top < bottom <= mb
                and mb - bottom <= 64):
            raise RuntimeError("NATIVE_PRICING_WINDOW_UNVERIFIED")
    return window["hwnd"]


def _window(pid: int) -> int:
    user32 = ctypes.windll.user32
    windows = []
    # HWND returns must not be truncated on 64-bit Windows.
    user32.GetWindow.restype = wintypes.HWND
    user32.GetWindow.argtypes = [wintypes.HWND, wintypes.UINT]

    @ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
    def collect(hwnd, _):
        owner = wintypes.DWORD()
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(owner))
        if owner.value == pid and user32.IsWindowVisible(hwnd):
            name = ctypes.create_unicode_buffer(64)
            user32.GetClassNameW(hwnd, name, 64)
            if name.value == "Chrome_WidgetWin_1":
                rect = wintypes.RECT()
                if not user32.GetWindowRect(hwnd, ctypes.byref(rect)):
                    return False
                windows.append({"hwnd": hwnd, "owner": user32.GetWindow(hwnd, 4) or 0,
                    "titleEmpty": user32.GetWindowTextLengthW(hwnd) == 0,
                    "style": user32.GetWindowLongW(hwnd, -16) & 0xffffffff,
                    "exstyle": user32.GetWindowLongW(hwnd, -20) & 0xffffffff,
                    "rect": (rect.left, rect.top, rect.right, rect.bottom)})
        return True

    if not user32.EnumWindows(collect, 0):
        raise RuntimeError("NATIVE_PRICING_WINDOW_UNVERIFIED")
    return _select_browser_window(windows)


def _page_socket(target_id: str | None = None) -> tuple[str, str]:
    targets = cdp_json("/json/list")
    pages = [t for t in targets if t.get("type") == "page"]
    if len(pages) != 1 or (target_id is not None and pages[0].get("id") != target_id):
        raise RuntimeError("Expected one unchanged dedicated Chrome target")
    page = pages[0]
    socket = page["webSocketDebuggerUrl"]
    if not valid_socket(socket, "/devtools/page/") or not socket.endswith("/" + page["id"]):
        raise RuntimeError("Unexpected native Chrome target socket")
    return page["id"], socket


def _read(target_id: str | None = None) -> tuple[str, dict]:
    target, socket = _page_socket(target_id)
    session = DirectCdpSession(socket, timeout=4, suppress_origin=True)
    try:
        state = session.evaluate(_STATE, timeout=4)
    finally:
        session.close()
    if not isinstance(state, dict) or not isinstance(state.get("challengeUi"), dict):
        raise RuntimeError("Chrome page inspection returned incomplete state")
    return target, state


def renderer_ready_for_target(target: str) -> bool:
    """Check current tab frames without input, navigation or window changes."""
    from .native_browser_input import renderer_ready
    _, socket = _page_socket(target)
    session = DirectCdpSession(socket, timeout=4, suppress_origin=True)
    try:
        return renderer_ready(session)
    finally:
        session.close()


def _open_home(target: str) -> None:
    _, socket = _page_socket(target)
    session = DirectCdpSession(socket, timeout=6, suppress_origin=True)
    try:
        state = session.evaluate(_STATE, timeout=4)
        if not isinstance(state, dict) or not isinstance(state.get("challengeUi"), dict):
            raise RuntimeError("Chrome page inspection returned incomplete state")
        _check_page(state, allow_blank=True)
        verify_recovery_browser(target)
        session.call("Page.navigate", {"url": _HOME}, timeout=6)
    finally:
        session.close()


def _activate_control(target: str, state: dict, control: str, *, query: str = "", trace=None,
                      prepare_only: bool = False) -> None:
    """Send input to one verified Chrome tab, with no Windows cursor or focus APIs."""
    if control not in {"field", "submit", "sold", "promo"} or (prepare_only and control != "submit"):
        raise ValueError("Unknown pricing control or action")

    _, socket = _page_socket(target)
    session = DirectCdpSession(socket, timeout=4, suppress_origin=True)
    try:
        verify_recovery_browser(target)
        from .native_browser_input import require_renderer_ready
        # Refuse before an activation if the actual renderer is suspended.
        if control == 'submit':
            require_renderer_ready(session)
        activation_js = "(args) => {" + _CONTROLS + r"""
                if (location.href !== args.url) return false;
                if (!['visible', 'hidden'].includes(document.visibilityState)) return 'unknown_visibility';
                const challenge = """ + _CHALLENGE_UI + """;
                if (challenge.visibleChallengeText || challenge.visibleCaptchaFrameCount
                    || challenge.visibleChallengeWidget) return "challenge";
                if (args.control === 'promo') {
                    const close = appPromoClose();
                    if (!close) return false;
                    close.click();
                    return true;
                }
                const control = controls[args.control];
                if (!control || (args.control === 'submit' && field.value !== args.query)) return false;
                if (!args.verifyOnly && !args.prepareOnly)
                    control.scrollIntoView({block: 'center', inline: 'nearest', behavior: 'instant'});
                const targetPoint = e => {
                    if (!args.verifyOnly) return point(e);
                    if (!e || !visible(e) || !Array.isArray(args.expectedPoint)) return null;
                    const [x, y] = args.expectedPoint, r = e.getBoundingClientRect();
                    return x >= r.left && x < r.right && y >= r.top && y < r.bottom
                        && e.contains(document.elementFromPoint(x, y)) ? args.expectedPoint : null;
                };
                if (!point(control)) return false;
                if (args.control === 'field') {
                    field.focus({preventScroll: true});
                    field.select();
                    return document.activeElement === field;
                }
                if (args.prepareOnly) return args.control === 'submit';
                if (args.control === 'sold') {
                    // Use the rendered link, not a constructed filter URL. Restrict
                    // the click to the same search, origin and browsing context.
                    if (control.tagName !== 'A' || !control.hasAttribute('href')
                        || control.hasAttribute('download')
                        || (control.target && control.target !== '_self')) return false;
                    const destination = new URL(control.href), current = new URL(location.href);
                    if (destination.origin !== current.origin || destination.pathname !== current.pathname
                        || !current.searchParams.get('_nkw')
                        || destination.searchParams.get('_nkw') !== current.searchParams.get('_nkw')
                        || destination.searchParams.get('LH_Sold') !== '1') return false;
                    // Modern selection-group links wrap an actual checkbox. Use
                    // that unique enabled unchecked input, not its text container.
                    const inputs = [...control.querySelectorAll('input[type="checkbox"]')];
                    if (inputs.length) {
                        if (inputs.length !== 1 || inputs[0].disabled || inputs[0].checked
                            || inputs[0].getAttribute('aria-disabled') === 'true') return false;
                        const input = inputs[0];
                        if (visible(input)) return targetPoint(input);
                        // eBay's rendered checkbox icon is the visible control;
                        // the native input may be display:none. Never click it.
                        const wrapper = input.parentElement;
                        const icon = input.nextElementSibling;
                        if (!wrapper?.matches('span.checkbox') || !icon?.matches('span.checkbox__icon')
                            || !control.contains(wrapper) || !visible(icon)) return false;
                        return targetPoint(icon);
                    }
                    return targetPoint(control);
                }
                control.click();
                return true;
            }"""
        args = {"url": state["url"], "control": control, "query": state.get("query"),
                "prepareOnly": prepare_only}
        activated = session.evaluate_function(activation_js, args, timeout=4)
        if activated == "unknown_visibility":
            raise RuntimeError("NATIVE_PRICING_TAB_STATE_UNKNOWN")
        if activated == "challenge":
            raise RuntimeError("CHALLENGE_REQUIRED")
        if control == "sold":
            if (not isinstance(activated, list) or len(activated) != 2
                    or not all(isinstance(v, (int, float)) and not isinstance(v, bool)
                               and 0 <= v < 100000 for v in activated)):
                raise RuntimeError("Rendered pricing control changed or is obscured")
            # Pointer input on the already inspected tab follows the normal link
            # interaction path. Never retry a click or navigate directly to its URL.
            # Recheck the work gate and browser immediately before dispatch.
            _require_gate("AU")
            verify_recovery_browser(target)
            from .native_browser_input import click_once, input_step
            read_only_args = {**args, "verifyOnly": True, "expectedPoint": activated}
            def confirm_before_press():
                _require_gate("AU")
                verify_recovery_browser(target)
                confirmed = input_step("RECHECK", lambda: session.evaluate_function(activation_js, read_only_args, timeout=4))
                if confirmed == "unknown_visibility":
                    raise RuntimeError("NATIVE_PRICING_TAB_STATE_UNKNOWN")
                if confirmed == "challenge":
                    raise RuntimeError("CHALLENGE_REQUIRED")
                if confirmed != activated:
                    raise RuntimeError("SOLD_POINT_RECHECK_FAILED")
            # Check fresh frames after scrolling, then revalidate the exact hit.
            require_renderer_ready(session)
            confirm_before_press()
            click_once(session, activated, confirm_before_press=confirm_before_press, trace=trace)
            return
        if activated is not True:
            raise RuntimeError("Rendered pricing control changed or is obscured")
        if control == "field":
            session.call("Input.insertText", {"text": query})
    finally:
        session.close()


def _require_known_tab_state(state: dict) -> None:
    # Windows Chrome can report hidden for an ordinary background tab whose
    # rendered controls receive pointer events. Visibility is diagnostic only;
    # ownership, exact control hit testing and marketplace gates remain mandatory.
    if state.get("visibility") not in {"visible", "hidden"}:
        raise RuntimeError("NATIVE_PRICING_TAB_STATE_UNKNOWN")


def _search_form(state: dict) -> bool:
    return bool(state.get("field") and state.get("submit") and state.get("method") == "get"
                and _origin(state.get("form") or ""))


def _require_gate(market: str) -> None:
    gate = evaluate_native_browser_work_gate(market=market)
    if not gate.allowed or not gate.state_integrity_ok:
        raise RuntimeError("MARKETPLACE_WORK_GATE_BLOCKED")


def document_http_status(state: dict) -> int | None:
    value = state.get("documentHttpStatus")
    return value if type(value) is int and 100 <= value <= 599 else None


class NativePageResponseError(RuntimeError):
    """Carries only the status code, not account or page content."""
    def __init__(self, code: str, status: int | None):
        super().__init__(code)
        self.status = status
        self.document = None


def _check_page(state: dict, *, allow_blank: bool = False) -> None:
    from .ebay_browser_provider import classify_browser_page_state

    url, title, body = state["url"], state["title"], state["body"]
    http = document_http_status(state)
    classification = classify_browser_page_state(
        url=url, title=title, body_text=body, challenge_ui=state.get("challengeUi"),
    )
    outcome = classification["outcome"]
    if outcome == "authentication_required" or http == 401:
        raise NativePageResponseError("EBAY_AUTH_REQUIRED", http)
    if http == 403:
        raise NativePageResponseError("EBAY_ACCESS_DENIED_403", http)
    if (is_marketplace_gate_page(url, title=title, body=body)
            or classification.get("activeChallengeEvidence")
            or outcome in {"challenge_detected", "access_blocked", "ambiguous_security_state"}):
        raise NativePageResponseError("CHALLENGE_REQUIRED", http)
    if http == 429:
        raise NativePageResponseError("EBAY_RATE_LIMITED", http)
    if http is not None and 500 <= http <= 599:
        raise NativePageResponseError("TEMPORARY_EBAY_SERVER_FAILURE", http)
    if http is not None and http >= 400:
        raise NativePageResponseError("EBAY_DOCUMENT_HTTP_ERROR", http)
    if outcome == "provider_unavailable" or "error page" in title.lower() or "/error" in urlsplit(url).path.lower():
        raise NativePageResponseError("TEMPORARY_EBAY_SERVER_FAILURE", http)
    if not _origin(url) and not (allow_blank and url == "about:blank"):
        raise RuntimeError("UNEXPECTED_PRICING_ORIGIN")


def _wait(target: str, ready, *, timeout: float = 25) -> dict:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            _, state = _read(target)
        except (TimeoutError, WebSocketTimeoutException):
            continue
        try:
            _check_page(state, allow_blank=True)
        except NativePageResponseError as exc:
            # Preserve the actual rejected document, not the last successful page.
            exc.document = document_snapshot(state)
            raise
        if ready(state):
            return state
        time.sleep(0.3)
    raise RuntimeError("WINDOWS_PRICING_PAGE_NOT_CONFIRMED")


def wait_for_search_controls(*, timeout_s: float = 30.0):
    target, _ = _read()
    state = _wait(target, _search_form, timeout=timeout_s)
    return state["field"], state["submit"]


def navigate_query_to_sold(
    query: str, *, reset_homepage: bool = True, attempt_id: str | None = None,
    price_key_id: str | None = None, pre_submit_only: bool = False,
) -> DesktopNavResult:
    from .ebay_browser_provider import verify_sold_result_state

    attempt_id = (attempt_id or os.getenv("CARDSCANR_LIVE_ATTEMPT_ID") or "").strip()
    price_key_id = (price_key_id or os.getenv("CARDSCANR_PRICE_KEY_ID") or "").strip() or None
    market = (os.getenv("CARDSCANR_MARKET") or "AU").strip().upper()
    pre_submit = pre_submit_only or pre_submit_only_requested(flag=True)
    search: dict[str, Any] = {"attemptId": attempt_id, "priceKeyId": price_key_id}
    diagnostics = {"search": search}
    state: dict = {}
    search["stage"] = "initial"
    submitted = sold_click = False
    trace = None
    search_trace = None

    def result(error=None, *, success=False, sold_dates=0):
        return DesktopNavResult(
            success, query, submitted or error == PRE_SUBMIT_QUERY_READY, sold_click,
            success and sold_click, state.get("url", ""), state.get("title", ""),
            error == "TEMPORARY_EBAY_SERVER_FAILURE", error == "CHALLENGE_REQUIRED",
            sold_dates, error, diagnostics,
        )

    try:
        _require_gate(market)
        if market != "AU" or not query.strip() or any(not c.isprintable() for c in query):
            raise RuntimeError("INVALID_WINDOWS_PRICING_QUERY_OR_MARKET")
        with browser_lock():
            if not pre_submit and (not attempt_id or has_search_submission_started(attempt_id)):
                raise RuntimeError("SEARCH_ATTEMPT_MISSING_OR_ALREADY_CONSUMED")
            pid = listener_owner()
            if pid is None:
                raise RuntimeError("NATIVE_PRICING_BROWSER_NOT_READY")
            target, state = _read()
            _check_page(state, allow_blank=True)
            _require_known_tab_state(state)
            search["initialTabVisibility"] = state["visibility"]
            _window(pid)
            if state["url"] == "about:blank" or (reset_homepage and state["url"] != _HOME):
                _require_gate(market)
                _open_home(target)
            search["stage"] = "search_form"
            state = _wait(target, _search_form)
            search["searchInputLocated"] = True
            promo_dismissed = False
            if state.get("knownSearchPromo") and state["url"] == _HOME:
                _require_gate(market)
                _activate_control(target, state, "promo")
                promo_dismissed = True
                state = _wait(target, lambda s: _search_form(s) and s.get("fieldReachable"), timeout=5)
            if state.get("query") != query:
                _activate_control(target, state, "field", query=query)
            state = _wait(target, lambda s: _search_form(s) and s.get("query") == query, timeout=8)
            search["queryTyped"] = True
            if pre_submit:
                search.update(resultCode=PRE_SUBMIT_QUERY_READY, submitted=False)
                return result(PRE_SUBMIT_QUERY_READY, success=True)
            if listener_owner() != pid:
                raise RuntimeError("NATIVE_PRICING_BROWSER_OWNER_CHANGED")
            _require_gate(market)
            state = _wait(target, lambda s: _search_form(s) and s.get("query") == query, timeout=8)
            _require_known_tab_state(state)
            verify_recovery_browser(target)
            search["stage"] = "submit_preflight"
            if not promo_dismissed and state.get("knownSearchPromo") and state["url"] == _HOME:
                _require_gate(market)
                _activate_control(target, state, "promo")
                state = _wait(target, lambda s: _search_form(s) and s.get("query") == query
                              and s.get("submitReachable"), timeout=5)
            # Check the exact rendered button without clicking. If the UI moves
            # after this point, the real click still performs the same checks.
            _activate_control(target, state, "submit", prepare_only=True)
            if listener_owner() != pid:
                raise RuntimeError("NATIVE_PRICING_BROWSER_OWNER_CHANGED")
            _require_gate(market)
            verify_recovery_browser(target)
            event = emit_search_submission_started(
                attempt_id=attempt_id, price_key_id=price_key_id, query=query, market=market,
                currency=os.getenv("CARDSCANR_CURRENCY"), fingerprint=os.getenv("CARDSCANR_FINGERPRINT"),
            )
            search["searchSubmissionStarted"] = event.to_dict()
            _require_gate(market)
            search["stage"] = "submit"
            search["renderedSearchDestination"] = safe_destination(state.get("form"), query)
            # Observational only. A trace failure does not replace the work gate
            # or grant permission to submit. Keep the same single click.
            try:
                _, search_socket = _page_socket(target)
                search_trace = NativeSearchTrace(DirectCdpSession(search_socket, timeout=2, suppress_origin=True), query)
                search_trace.arm()
            except Exception:
                search["searchTraceUnavailable"] = True
            _require_gate(market)
            verify_recovery_browser(target)
            _activate_control(target, state, "submit")
            submitted = True
            search.update(submitted=True, submit="windows_tab_control_click")

            def query_matches(s):
                return query in parse_qs(urlsplit(s["url"]).query).get("_nkw", [])

            def ordinary_results(s):
                return query_matches(s) and "/sch/" in urlsplit(s["url"]).path

            # URL navigation can finish before the asynchronously rendered filter
            # is present. Wait for the exact control; never broaden selectors or
            # resubmit the search when the control is missing.
            search["stage"] = "results_and_sold_control"
            state = _wait(target, lambda s: ordinary_results(s) and bool(s.get("sold")))
            if listener_owner() != pid:
                raise RuntimeError("SOLD_CONTROL_OR_BROWSER_OWNER_UNVERIFIED")
            _require_gate(market)
            _, state = _read(target)
            _check_page(state)
            _require_known_tab_state(state)
            search["filterTabVisibility"] = state["visibility"]
            if not ordinary_results(state) or not state.get("sold"):
                raise RuntimeError("SOLD_CONTROL_CHANGED")
            search["stage"] = "sold_click"
            search["renderedSoldDestination"] = safe_destination(state.get("soldDestination"), query)
            # Arm passive diagnostics only for the explicitly reviewed recovery.
            # No additional submission or browser navigation is introduced.
            if verify_recovery_browser(target):
                from .native_sold_trace import NativeSoldTrace
                _, trace_socket = _page_socket(target)
                trace = NativeSoldTrace(DirectCdpSession(trace_socket, timeout=4, suppress_origin=True), state["url"])
                try:
                    trace.arm()
                except Exception:
                    trace.data["traceIncomplete"] = True
                    raise RuntimeError("SOLD_TRACE_ARM_FAILED") from None
            _activate_control(target, state, "sold", trace=trace)
            sold_click = True

            # URL alone can precede the rendered sold result rows. Require the
            # existing independent verifier to pass within the same bounded wait.
            search["stage"] = "sold_result_verification"
            def sold_results_ready(s):
                verified = (ordinary_results(s)
                            and "1" in parse_qs(urlsplit(s["url"]).query).get("LH_Sold", [])
                            and verify_sold_result_state(url=s["url"], title=s["title"], body_text=s["body"])["SOLD_STATE_VERIFIED"])
                if trace is not None:
                    trace.observe(s, verified)
                return verified

            state = _wait(target, sold_results_ready)
            diagnostics["sold"] = {"body": state["body"]}
            sold_state = verify_sold_result_state(
                url=state["url"], title=state["title"], body_text=state["body"],
            )
            if not sold_state["SOLD_STATE_VERIFIED"]:
                raise RuntimeError("SOLD_STATE_NOT_VERIFIED")
            search["stage"] = "complete"
            return result(success=True, sold_dates=int(sold_state["soldDateLines"]))
    except Exception as exc:
        error = str(exc) if isinstance(exc, RuntimeError) else type(exc).__name__
        search["resultCode"] = error
        if isinstance(exc, NativePageResponseError):
            search["documentHttpStatus"] = exc.status
            search["rejectedDocument"] = exc.document or document_snapshot(state, query)
            # Legacy url may still describe the prior document. Explicitly label it.
            search["resultUrlMayBeStale"] = exc.document is not None
        return result(error)
    finally:
        if search_trace is not None:
            search["documentTrace"] = search_trace.finish()
        if trace is not None:
            search["soldTrace"] = trace.finish()
