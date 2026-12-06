"""Exposure checks: is anything dangerous left reachable, not "can we use it".

These checks only ever GET a URL and look at the response. Nothing here
executes code, runs commands, or interacts with any console/shell it finds —
that would be exploitation, not detection, and this module deliberately
stops short of it. A finding here means "this is reachable and should be
locked down", not "here is a way in".
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from urllib.parse import urljoin

import httpx

# path -> (what a hit usually means, severity)
DEBUG_SURFACE_PATHS: dict[str, tuple[str, str]] = {
    "/__debug__/":        ("Werkzeug/Flask interactive debugger may be reachable", "critical"),
    "/console":           ("A debug/admin console path responded", "critical"),
    "/.env":              ("Environment file with secrets may be exposed", "critical"),
    "/.git/config":       ("Git metadata is exposed (can leak source + history)", "major"),
    "/phpinfo.php":       ("phpinfo() exposes server configuration", "major"),
    "/server-status":     ("Apache server-status may be exposed", "major"),
    "/.aws/credentials":  ("AWS credentials file may be exposed", "critical"),
    "/actuator/env":      ("Spring Boot actuator env endpoint may be exposed", "critical"),
    "/_profiler/":        ("Symfony profiler may be exposed in production", "major"),
    "/api/graphql?query=%7B__schema%7Btypes%7Bname%7D%7D%7D": ("GraphQL introspection appears enabled", "minor"),
}

# Content fingerprints that confirm a hit isn't just a generic 404 page.
CONFIRM_PATTERNS = {
    "/__debug__/": r"Werkzeug Debugger|Traceback \(most recent call last\)",
    "/console": r"Werkzeug Debugger|console",
    "/.env": r"=.+\n|_KEY|_SECRET|PASSWORD",
    "/.git/config": r"\[core\]|repositoryformatversion",
    "/phpinfo.php": r"PHP Version|phpinfo\(\)",
    "/actuator/env": r'"activeProfiles"|"propertySources"',
    "/_profiler/": r"Symfony Profiler|sf-toolbar",
    "/api/graphql?query=%7B__schema%7Btypes%7Bname%7D%7D%7D": r'"__schema"|"types"',
    "/server-status": r"Apache Status|Server uptime|Scoreboard|Current Time",
    "/.aws/credentials": r"aws_access_key_id|aws_secret_access_key",
}

XSS_MARKER = "gai_xss_probe_7f3a"
XSS_PAYLOADS = [f'<script>/*{XSS_MARKER}*/</script>', f'"><img src=x onerror="/*{XSS_MARKER}*/">']


@dataclass
class ExposureFinding:
    check: str
    url: str
    verdict: str          # "flag" | "ok"
    evidence: str
    severity: str = "major"


@dataclass
class ExposureReport:
    url: str
    findings: list[ExposureFinding] = field(default_factory=list)
    note: str = ("Detection only — nothing here executes code, logs into a console, or runs commands "
                "against the target. A 'flag' means the surface responded and should be investigated "
                "or locked down, not that it was exploited.")


async def run_exposure_scan(base_url: str) -> ExposureReport:
    report = ExposureReport(url=base_url)
    async with httpx.AsyncClient(timeout=8.0, follow_redirects=False) as client:
        for path, (meaning, severity) in DEBUG_SURFACE_PATHS.items():
            target = urljoin(base_url, path)
            try:
                r = await client.get(target)
            except Exception:
                continue
            if r.status_code != 200:
                continue
            pattern = CONFIRM_PATTERNS.get(path)
            if not pattern:
                continue   # no fingerprint defined for this path — skip rather than guess
            body = r.text[:4000]
            if not re.search(pattern, body, re.I):
                continue   # 200 but doesn't look like the real thing (likely a custom 404 page)
            report.findings.append(ExposureFinding(
                check="exposed_surface", url=target, verdict="flag",
                evidence=f"{meaning} (HTTP {r.status_code} at {path}).", severity=severity))
    return report


async def run_reflection_check(page) -> ExposureReport:
    """Injects a harmless marker into visible text inputs and checks whether it
    comes back UNESCAPED in the rendered page — the standard black-box signal
    for a reflected-XSS-shaped bug. Does not execute the payload; it only
    checks whether the raw HTML made it through unescaped."""
    report = ExposureReport(url=page.url)
    try:
        inputs = page.locator('input[type=text], input:not([type]), textarea, input[type=search]')
        count = await inputs.count()
    except Exception:
        count = 0
    for i in range(min(count, 5)):
        box = inputs.nth(i)
        for payload in XSS_PAYLOADS:
            try:
                await box.fill(payload, timeout=2000)
                await page.keyboard.press("Enter")
                await page.wait_for_timeout(400)
                html = await page.content()
            except Exception:
                continue
            if payload in html:
                report.findings.append(ExposureFinding(
                    check="reflected_unescaped", url=page.url, verdict="flag", severity="critical",
                    evidence=f"Input #{i+1} reflected the test payload back without escaping it "
                             f"({XSS_MARKER})."))
            else:
                report.findings.append(ExposureFinding(
                    check="reflected_unescaped", url=page.url, verdict="ok",
                    evidence=f"Input #{i+1}: test payload was not reflected unescaped."))
    return report
