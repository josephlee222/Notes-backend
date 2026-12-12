"""Content-Security-Policy violation reports from the web app (its nginx sends report-uri /api/csp-report).

Browsers post a small JSON report whenever the page loads or runs something the policy doesn't allow.
Each one is logged as a single "csp-violation" line (directive, blocked source, page path) so the policy
can be checked in the container logs before it is enforced. No account is needed, so reports are
rate-limited per visitor and cut short.
"""
import json
import threading
import time
from collections import defaultdict, deque
from urllib.parse import urlsplit

from flask import Blueprint, current_app, request

from .utils import client_ip

bp = Blueprint("csp", __name__)

_hits = defaultdict(deque)
_lock = threading.Lock()
PER_MINUTE = 30


def _allowed(ip):
    now = time.time()
    with _lock:
        q = _hits[ip]
        while q and now - q[0] > 60:
            q.popleft()
        if len(q) >= PER_MINUTE:
            return False
        q.append(now)
        if len(_hits) > 5000:
            for k in [k for k, v in _hits.items() if not v or now - v[-1] > 60]:
                del _hits[k]
    return True


def _short(url):
    """Scheme and host of a URL (or the keyword, such as 'inline' or 'eval'), never its path or query."""
    if not isinstance(url, str):
        return ""
    if "://" not in url:
        return url[:40]
    p = urlsplit(url)
    return f"{p.scheme}://{p.netloc}"[:80]


@bp.post("/api/csp-report")
def csp_report():
    if request.content_length and request.content_length > 16_384:
        return "", 413
    if not _allowed(client_ip()):
        return "", 429
    try:
        data = json.loads(request.get_data(cache=False) or b"{}")
    except ValueError:
        return "", 400
    # Old format: {"csp-report": {...}}; Reporting API: [{"type": "csp-violation", "body": {...}}].
    reports = data if isinstance(data, list) else [data]
    for r in reports[:5]:
        if not isinstance(r, dict):
            continue
        body = r.get("csp-report") or r.get("body") or {}
        if not isinstance(body, dict):
            continue
        directive = body.get("effective-directive") or body.get("effectiveDirective") or body.get("violated-directive") or ""
        blocked = body.get("blocked-uri") or body.get("blockedURL") or ""
        page = body.get("document-uri") or body.get("documentURL") or ""
        current_app.logger.warning("csp-violation directive=%s blocked=%s page=%s", str(directive)[:40],
                                   _short(blocked), (urlsplit(page).path if isinstance(page, str) else "")[:80])
    return "", 204
