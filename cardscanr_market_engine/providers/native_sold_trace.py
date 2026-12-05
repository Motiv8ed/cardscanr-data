"""Bounded, passive diagnostics for one owner-authorized native Sold click.
No navigation, retry, request interception, raw URLs, page text or headers retained.
"""
from urllib.parse import urlsplit, parse_qs

COUNTERS = ("pointerDown", "pointerUp", "trustedClick", "clickBubble", "clickPrevented", "anyPointerDown", "anyPointerUp", "anyTrustedClick", "offTargetPointerDown", "offTargetPointerUp", "offTargetClick", "pressAcknowledged", "releaseAcknowledged", "documentRequests", "soldRequests", "redirects", "documentResponses", "documentCommits", "soldCommits", "failedDocuments", "soldObserved", "verifiedObserved", "polls", "keyDownAcknowledged", "keyUpAcknowledged", "trustedKeyDown", "trustedKeyUp")
FLAGS = ("traceReady", "traceIncomplete", "http403", "http429", "http5xx")
EVENT_COUNTERS = frozenset(COUNTERS[:11]) | {"trustedKeyDown", "trustedKeyUp"}
BINDING = "cardscanrNativeSoldTrace"
WORLD = "cardscanr-native-sold-observer"
EVENT_SCRIPT = r"""(() => {
    globalThis.cardscanrNativeSoldTraceCleanup?.();
    const controller = new AbortController();
    globalThis.cardscanrNativeSoldTraceCleanup = () => controller.abort();
    const emit = name => { try { globalThis.cardscanrNativeSoldTrace(name); } catch (_) {} };
    const matches = e => e.isTrusted && !!e.target?.closest?.('a[href*="LH_Sold=1"]');
    for (const [type, name, any, miss] of [
        ['pointerdown','pointerDown','anyPointerDown','offTargetPointerDown'],
        ['pointerup','pointerUp','anyPointerUp','offTargetPointerUp'],
        ['click','trustedClick','anyTrustedClick','offTargetClick']]) {
        window.addEventListener(type, e => {
            if (!e.isTrusted) return;
            emit(any);
            emit(matches(e) ? name : miss);
        }, {capture:true, passive:true, signal:controller.signal});
    }
    for (const [type, name] of [['keydown','trustedKeyDown'], ['keyup','trustedKeyUp']]) {
        window.addEventListener(type, e => {
            if (e.key === 'Enter' && matches(e)) emit(name);
        }, {capture:true, passive:true, signal:controller.signal});
    }
    window.addEventListener('click', e => {
        if (!matches(e)) return;
        emit('clickBubble');
        if (e.defaultPrevented) emit('clickPrevented');
    }, {capture:false, passive:true, signal:controller.signal});
    return true;
})()"""


def safe_trace(raw):
    if not isinstance(raw, dict): return {}
    return {**{k: min(1000, raw[k]) for k in COUNTERS if type(raw.get(k)) is int and raw[k] >= 0},
            **{k: raw[k] for k in FLAGS if type(raw.get(k)) is bool}}


class NativeSoldTrace:
    def __init__(self, session, expected_url):
        self.session = session
        self.origin = urlsplit(expected_url).netloc
        self.query = parse_qs(urlsplit(expected_url).query).get('_nkw')
        self.frame = None
        self.context = None
        self.requests = set()
        self.data = {**dict.fromkeys(COUNTERS, 0), **dict.fromkeys(FLAGS, False)}

    def bump(self, name):
        self.data[name] = min(1000, self.data[name] + 1)

    def sold(self, url):
        try:
            u = urlsplit(url); q = parse_qs(u.query)
            return u.scheme == 'https' and u.netloc == self.origin and u.path.startswith('/sch/') and bool(self.query) and q.get('_nkw') == self.query and q.get('LH_Sold') == ['1']
        except (ValueError, TypeError): return False

    def event(self, method, p):
        try:
            if method == 'Runtime.bindingCalled' and p.get('name') == BINDING and p.get('executionContextId') == self.context:
                if p.get('payload') in EVENT_COUNTERS: self.bump(p['payload'])
            elif method == 'Network.requestWillBeSent' and p.get('type') == 'Document' and p.get('frameId') == self.frame:
                self.bump('documentRequests')
                if self.sold(p.get('request', {}).get('url', '')): self.bump('soldRequests')
                if p.get('redirectResponse'): self.bump('redirects')
                if len(self.requests) < 64: self.requests.add(p.get('requestId'))
                else: self.data['traceIncomplete'] = True
            elif method == 'Network.responseReceived' and p.get('requestId') in self.requests and p.get('type') == 'Document':
                self.bump('documentResponses'); status = p.get('response', {}).get('status', 0)
                if status == 403: self.data['http403'] = True
                if status == 429: self.data['http429'] = True
                if 500 <= status < 600: self.data['http5xx'] = True
            elif method == 'Network.loadingFailed' and p.get('requestId') in self.requests: self.bump('failedDocuments')
            elif method == 'Page.frameNavigated' and p.get('frame', {}).get('id') == self.frame:
                self.bump('documentCommits')
                if self.sold(p['frame'].get('url', '')): self.bump('soldCommits')
        except Exception:
            self.data['traceIncomplete'] = True

    def arm(self):
        self.session.event_handler = self.event
        self.session.call('Page.enable', timeout=4)
        self.frame = self.session.call('Page.getFrameTree', timeout=4)['frameTree']['frame']['id']
        self.session.call('Runtime.enable', timeout=4)
        self.context = self.session.call('Page.createIsolatedWorld', {'frameId': self.frame, 'worldName': WORLD}, timeout=4)['executionContextId']
        self.session.call('Runtime.addBinding', {'name': BINDING, 'executionContextId': self.context}, timeout=4)
        result = self.session.call('Runtime.evaluate', {'expression': EVENT_SCRIPT, 'contextId': self.context, 'returnByValue': True}, timeout=4)
        if result.get('exceptionDetails') or result.get('result', {}).get('value') is not True: raise RuntimeError('SOLD_TRACE_ARM_FAILED')
        self.session.call('Network.enable', timeout=4)
        self.data['traceReady'] = True

    def observe(self, state, verified):
        self.bump('polls')
        if self.sold(state.get('url', '')): self.bump('soldObserved')
        if verified: self.bump('verifiedObserved')
        self.drain()

    def drain(self):
        try: self.session.call('Page.getFrameTree', timeout=2)
        except Exception: self.data['traceIncomplete'] = True

    def finish(self):
        self.drain()
        try:
            if self.context is not None:
                self.session.call('Runtime.evaluate', {'expression': 'globalThis.cardscanrNativeSoldTraceCleanup?.()', 'contextId': self.context}, timeout=2)
        except Exception:
            # The original document may already have been replaced.
            pass
        finally:
            self.session.close()
        return safe_trace(self.data)


def recovery_diagnosis(raw):
    """Conservative classification for supervisors; never authorizes a request."""
    trace = safe_trace(raw)
    if any(trace.get(k) is True for k in ("http403", "http429", "http5xx")):
        return "MARKETPLACE_RESPONSE_REVIEW_REQUIRED"
    if trace.get("traceReady") is not True or trace.get("traceIncomplete") is not False:
        return "TRACE_INCOMPLETE"
    if trace.get("documentRequests", 0) > 0:
        return "DOCUMENT_NAVIGATION_REVIEW_REQUIRED"
    if trace.get("anyTrustedClick", 0) > 0:
        return "CLICK_WITHOUT_DOCUMENT_NAVIGATION"
    if (trace.get("keyDownAcknowledged") == 1 and trace.get("keyUpAcknowledged") == 1
            and trace.get("trustedKeyDown") == 0 and trace.get("anyTrustedClick") == 0
            and trace.get("documentRequests") == 0 and trace.get("polls", 0) >= 3):
        return "LOCAL_KEY_INPUT_DELIVERY_UNCONFIRMED"
    if (trace.get("pressAcknowledged") == 1 and trace.get("releaseAcknowledged") == 1
            and all(trace.get(k) == 0 for k in ("anyPointerDown", "anyPointerUp", "anyTrustedClick", "documentRequests"))
            and trace.get("polls", 0) >= 3):
        return "LOCAL_INPUT_DELIVERY_UNCONFIRMED"
    return "INPUT_EVIDENCE_INSUFFICIENT"
