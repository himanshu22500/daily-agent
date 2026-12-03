"""Print a resume page to PDF in the installed Chrome (#220, Mac only).

Playwright drives the Mac's Chrome (``channel="chrome"``, as auto-apply
does; no ``playwright install`` needed), headless, with no profile. The page
is set from an HTML string, so no network is touched.
"""

from __future__ import annotations


async def html_to_pdf(html: str) -> bytes:
    from playwright.async_api import async_playwright  # Mac only

    async with async_playwright() as pw:
        browser = await pw.chromium.launch(channel="chrome", headless=True)
        try:
            page = await browser.new_page()
            await page.set_content(html, wait_until="load")
            await page.emulate_media(media="print")
            return await page.pdf(
                format="A4", print_background=True, prefer_css_page_size=True
            )
        finally:
            await browser.close()
