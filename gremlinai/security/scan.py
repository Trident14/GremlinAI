"""Standalone entry point for a tamper scan: opens the page itself,
logs in if asked, submits the first form it finds while a TamperSession
is attached, and returns the findings. Independent of the main UAT runner
so it can be triggered as its own action in the UI ("Security scan").
"""
from __future__ import annotations

from playwright.async_api import async_playwright

from .exposure import run_exposure_scan, run_reflection_check
from .tamper import VALID_SEED_VALUES, TamperReport, TamperSession


async def _seed_valid_values(page) -> None:
    """Fills email/phone-shaped fields with a plausible VALID value first, so
    the browser's own client-side validation (required, type=email, pattern=…)
    doesn't block the submit — the tamper step then corrupts the value on the
    wire, simulating devtools/proxy-based bypass of that same client check."""
    for name_pattern, seed_value in VALID_SEED_VALUES:
        try:
            field = page.locator(
                f'input[name*="{name_pattern}" i], input[id*="{name_pattern}" i], '
                f'input[type="email" i]' if "mail" in name_pattern else
                f'input[name*="{name_pattern}" i], input[id*="{name_pattern}" i]'
            ).first
            if await field.count():
                await field.fill(seed_value, timeout=1500)
        except Exception:
            continue


async def run_tamper_scan(url: str, username: str = "", password: str = "",
                          login_url: str | None = None, headless: bool = True) -> dict:
    """Runs the tamper check, the exposure scan, and the reflection check
    together and returns a combined, JSON-ready result. None of these
    execute code on the target — see each module's docstring."""
    async with async_playwright() as pw:
        browser = await pw.chromium.launch(headless=headless)
        page = await browser.new_page(viewport={"width": 1280, "height": 800})
        try:
            await page.goto(login_url or url, wait_until="domcontentloaded", timeout=20000)
            if username and password:
                try:
                    email_field = page.locator('input[type=email], input[name*=user i], input[name*=email i]').first
                    pw_field = page.locator('input[type=password]').first
                    await email_field.fill(username, timeout=3000)
                    await pw_field.fill(password, timeout=3000)
                    await pw_field.press("Enter", timeout=3000)
                    await page.wait_for_load_state("networkidle", timeout=4000)
                except Exception:
                    pass   # no login form found — proceed as a logged-out visitor

            if page.url != url:
                await page.goto(url, wait_until="domcontentloaded", timeout=20000)

            session = TamperSession(page)
            await session.start()
            try:
                await _seed_valid_values(page)
                forms = page.locator("form")
                count = await forms.count()
                for i in range(min(count, 3)):
                    form = forms.nth(i)
                    try:
                        submit = form.locator('button[type=submit], input[type=submit], button').first
                        await submit.click(timeout=3000)
                        await page.wait_for_timeout(600)
                    except Exception:
                        continue
                buttons = page.locator("button:visible")
                btn_count = await buttons.count()
                for i in range(min(btn_count, 5)):
                    try:
                        await buttons.nth(i).click(timeout=2000)
                        await page.wait_for_timeout(400)
                    except Exception:
                        continue
                reflection = await run_reflection_check(page)
            finally:
                tamper_report = await session.stop()
        finally:
            await browser.close()

    exposure_report = await run_exposure_scan(url)

    return {
        "url": url,
        "tamper": {
            "requests_seen": tamper_report.requests_seen,
            "requests_tampered": tamper_report.requests_tampered,
            "findings": [f.__dict__ for f in tamper_report.findings],
            "note": tamper_report.note,
        },
        "exposure": {
            "findings": [f.__dict__ for f in exposure_report.findings],
            "note": exposure_report.note,
        },
        "reflection": {
            "findings": [f.__dict__ for f in reflection.findings],
            "note": reflection.note,
        },
        "flagged": sum(1 for f in tamper_report.findings if f.verdict == "flag")
                 + sum(1 for f in exposure_report.findings if f.verdict == "flag")
                 + sum(1 for f in reflection.findings if f.verdict == "flag"),
    }
