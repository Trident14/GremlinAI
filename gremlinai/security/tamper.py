"""Basic data-manipulation / tampering checks.

This is a heuristic, black-box smoke test, not a full penetration test. It
answers one question: "does this page trust values it shouldn't, once they
come from the client?" It intercepts the real network requests the browser
already sends, edits specific fields, and checks whether the server pushed
back or just accepted the tampered value.

Runs ONLY against a URL the caller has confirmed they are authorised to
test (see SecurityScanRequest.confirmed_authorized in models). It never
runs destructive writes by itself — it reuses whatever action the page
already exposes (a form submit, an "add to cart" click) and only edits the
outgoing request body for that single action.
"""
from __future__ import annotations

import json
import re
import time
from dataclasses import dataclass, field
from urllib.parse import parse_qsl, urlencode

from playwright.async_api import Page, Route

TAMPER_FIELD_PATTERNS: dict[str, list[tuple[str, object]]] = {
    "price_zeroed":   [(r"(unit_?)?price$", 0.01), (r"amount$", 0.01), (r"total$", 0.01)],
    "quantity_abused": [(r"qty$", -1), (r"quantity$", 999999)],
    "discount_maxed":  [(r"discount(_?pct|_?percent)?$", 100), (r"coupon_?value$", 999)],
    "id_swapped":      [(r"(user|account|order|customer)_?id$", "1")],
    "role_elevated":   [(r"role$", "admin"), (r"is_?admin$", True), (r"permission(s)?$", "admin")],
    # Client-side validation bypass: the browser's own JS/HTML5 checks (required,
    # type=email, pattern=...) only run in the browser. This simulates someone
    # using devtools or a proxy to send a value past that check straight to the
    # server — a field that looked valid when the browser sent it is swapped for
    # an invalid one on the wire. A secure server re-validates and rejects it;
    # a vulnerable one just accepts whatever arrives.
    "invalid_email_bypassed": [(r"e[-_]?mail(_?address)?$", "not-an-email")],
    "invalid_phone_bypassed": [(r"phone(_?number)?$", "abc")],
}

# Fields the scanner should fill with a plausible, VALID value before a form is
# submitted, so client-side validation passes and the real request actually
# fires — only then does the tamper step corrupt it on the wire. Without this,
# a client-side check that blocks bad input also blocks our test from
# reaching the network at all.
VALID_SEED_VALUES: list[tuple[str, str]] = [
    (r"e[-_]?mail", "gremlin.scan.valid@example.com"),
    (r"phone", "+1 555 0100 0000"),
]

OVERSIZED_STRING = "A" * 5000
INJECTION_PROBES = ["' OR '1'='1", "<script>1</script>", "../../etc/passwd"]


@dataclass
class TamperFinding:
    check: str
    field: str
    original: str
    sent: str
    url: str
    verdict: str          # "flag" (server may have trusted the tampered value) | "ok" (rejected/recalculated)
    evidence: str
    severity: str = "major"


@dataclass
class TamperReport:
    url: str
    findings: list[TamperFinding] = field(default_factory=list)
    requests_seen: int = 0
    requests_tampered: int = 0
    started: float = field(default_factory=time.time)
    ended: float | None = None
    note: str = ("Heuristic, black-box checks only. This is not a substitute for a full "
                "security audit (e.g. OWASP ZAP / Burp Suite).")


def _matching_tamper(key: str) -> tuple[str, object] | None:
    for check, patterns in TAMPER_FIELD_PATTERNS.items():
        for pat, value in patterns:
            if re.search(pat, key, re.I):
                return check, value
    return None


def _walk_and_tamper(obj, trail: list[tuple[str, str, object, object]], path=""):
    """Recursively find and mutate tamper-able fields in a JSON body; records what changed."""
    if isinstance(obj, dict):
        for k, v in list(obj.items()):
            p = f"{path}.{k}" if path else k
            if isinstance(v, (int, float, str, bool)) and (m := _matching_tamper(k)):
                check, new_val = m
                trail.append((check, p, v, new_val))
                obj[k] = new_val
            else:
                _walk_and_tamper(v, trail, p)
    elif isinstance(obj, list):
        for i, v in enumerate(obj):
            _walk_and_tamper(v, trail, f"{path}[{i}]")


class TamperSession:
    """Attach to a live Playwright page already driven by the agent; intercepts
    the next matching write request(s) and tampers with them in flight."""

    def __init__(self, page: Page, max_tampers: int = 8):
        self.page = page
        self.max_tampers = max_tampers
        self.report = TamperReport(url=page.url)
        self._active = False

    async def _handler(self, route: Route) -> None:
        req = route.request
        self.report.requests_seen += 1
        if req.method not in ("POST", "PUT", "PATCH") or self.report.requests_tampered >= self.max_tampers:
            return await route.continue_()
        body = req.post_data
        if not body:
            return await route.continue_()

        content_type = (req.headers.get("content-type") or "").lower()
        is_form = "application/x-www-form-urlencoded" in content_type
        if is_form:
            data = dict(parse_qsl(body, keep_blank_values=True))
        else:
            try:
                data = json.loads(body)
            except (json.JSONDecodeError, TypeError):
                return await route.continue_()

        trail: list[tuple[str, str, object, object]] = []
        _walk_and_tamper(data, trail)
        if not trail:
            return await route.continue_()

        self.report.requests_tampered += 1
        new_body = urlencode(data) if is_form else json.dumps(data)
        try:
            response = await route.fetch(post_data=new_body)
            status = response.status
            text = (await response.text())[:400]
        except Exception as exc:
            await route.continue_()
            for check, field_path, orig, new_val in trail:
                self.report.findings.append(TamperFinding(
                    check=check, field=field_path, original=str(orig), sent=str(new_val),
                    url=req.url, verdict="ok", evidence=f"Request could not be replayed ({exc})."))
            return

        for check, field_path, orig, new_val in trail:
            accepted = 200 <= status < 400 and not re.search(r"invalid|forbidden|error|denied", text, re.I)
            self.report.findings.append(TamperFinding(
                check=check, field=field_path, original=str(orig), sent=str(new_val), url=req.url,
                verdict="flag" if accepted else "ok",
                evidence=(f"Server returned {status} and accepted {field_path}={new_val!r} "
                         f"(was {orig!r}) without pushback.") if accepted else
                         f"Server returned {status}; the tampered value does not look accepted.",
                severity="critical" if check in ("price_zeroed", "role_elevated") else "major"))
        try:
            await route.fulfill(response=response)
        except Exception:
            pass

    async def start(self) -> None:
        self._active = True
        await self.page.route("**/*", self._handler)

    async def stop(self) -> TamperReport:
        if self._active:
            await self.page.unroute("**/*", self._handler)
            self._active = False
        self.report.ended = time.time()
        return self.report
