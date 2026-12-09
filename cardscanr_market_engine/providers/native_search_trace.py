"""Bounded, passive main-document navigation diagnostics.

Never records headers, cookies, raw query strings, response bodies, identifiers
or arbitrary URL paths. Does not submit requests or authorize recovery.
"""
from urllib.parse import urlsplit, parse_qs

MAX_EVENTS = 24
KNOWN_PATHS = {"/", "/sch/i.html", "/sch/", "/error", "/error.html"}

def safe_destination(url, query=""):
    try:
        if not isinstance(url, str) or len(url) > 8192:
            return {"route": "unknown"}
        u = urlsplit(url)
        trusted = u.scheme == "https" and u.netloc == "www.ebay.com.au"
        q = parse_qs(u.query, max_num_fields=100)
        return {
            "origin": "ebay_au" if trusted else "other",
            "route": u.path if trusted and u.path in KNOWN_PATHS else "other",
            "queryMatches": bool(query) and q.get("_nkw") == [query],
            "soldFilter": q.get("LH_Sold") == ["1"],
        }
    except (ValueError, TypeError):
        return {"route": "unknown"}

def safe_status(value):
    if type(value) in (int, float) and 100 <= value <= 599 and int(value) == value:
        return int(value)
    return None

def document_snapshot(state, query=""):
    n = state.get("documentNavigationType")
    count = state.get("documentRedirectCount")
    return {
        "destination": safe_destination(state.get("url"), query),
        "status": safe_status(state.get("documentHttpStatus")),
        "navigationType": n if n in ("navigate", "reload", "back_forward", "prerender") else None,
        "redirectCount": min(count, 1000) if type(count) is int and count >= 0 else None,
    }

class NativeSearchTrace:
    """Observe only main-frame Document requests on a separate CDP connection."""
    def __init__(self, session, query):
        self.session = session
        self.query = query
        self.frame = None
        self.requests = set()
        self.events = []
        self.ready = False
        self.incomplete = False

    def add(self, event, url=None, status=None):
        if len(self.events) >= MAX_EVENTS:
            self.incomplete = True
            return
        row = {"event": event}
        if url is not None:
            row["destination"] = safe_destination(url, self.query)
        if status is not None:
            row["status"] = safe_status(status)
        self.events.append(row)

    def event(self, method, p):
        try:
            if not self.frame:
                return
            rid = p.get("requestId")
            if method == "Network.requestWillBeSent" and p.get("type") == "Document" and p.get("frameId") == self.frame:
                if not isinstance(rid, str) or len(self.requests) >= MAX_EVENTS:
                    self.incomplete = True
                    return
                self.requests.add(rid)
                redirect = p.get("redirectResponse")
                if isinstance(redirect, dict):
                    self.add("redirect", redirect.get("url"), redirect.get("status"))
                self.add("request", p.get("request", {}).get("url"))
            elif method == "Network.responseReceived" and rid in self.requests and p.get("type") == "Document":
                response = p.get("response", {})
                self.add("response", response.get("url"), response.get("status"))
            elif method == "Network.loadingFailed" and rid in self.requests:
                self.add("load_failed")
            elif method == "Page.frameNavigated" and p.get("frame", {}).get("id") == self.frame:
                self.add("commit", p["frame"].get("url"))
        except Exception:
            self.incomplete = True

    def arm(self):
        try:
            self.session.event_handler = self.event
            self.session.call("Page.enable", timeout=2)
            self.frame = self.session.call("Page.getFrameTree", timeout=2)["frameTree"]["frame"]["id"]
            self.session.call("Network.enable", timeout=2)
            self.ready = True
        except Exception:
            self.incomplete = True

    def finish(self):
        try:
            if self.ready:
                self.session.call("Page.getFrameTree", timeout=2)
        except Exception:
            self.incomplete = True
        finally:
            self.session.close()
        return {"ready": self.ready, "incomplete": self.incomplete, "events": list(self.events)}
