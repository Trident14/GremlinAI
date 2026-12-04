"""Standalone entry point for a tamper scan: opens the page itself,
logs in if asked, submits the first form it finds while a TamperSession
is attached, and returns the findings. Independent of the main UAT runner
so it can be triggered as its own action in the UI ("Security scan").
"""
from __future__ import annotations

from playwright.async_api import async_playwright

from .tamper import TamperReport, TamperSession


async def run_tamper_scan(url: str, username: str = "", password: str = "",
                          login_url: str | None = None, headless: bool = True) -> TamperReport:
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
            finally:
                report = await session.stop()
        finally:
            await browser.close()
    return report
