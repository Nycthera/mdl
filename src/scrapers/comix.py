"""Comix.to scraper.

Comix serves its chapter list and reader data through a signed, encrypted
single page app. Patchright lets the site's own JavaScript render the chapter
links and reader pages before MDL collects their image URLs.
"""

from __future__ import annotations

import re
from urllib.parse import urljoin, urlparse

from patchright.async_api import Error as PlaywrightError
from patchright.async_api import async_playwright
from rich.align import Align
from rich.console import Console
from rich.panel import Panel
from rich.table import Table

from src.network.urls import validate_http_url
from src.scrapers.html_common import collect_chapters

console = Console()
COMIX_DOMAINS = ("comix.to",)
BASE_URL = "https://comix.to"
_CHAPTER_RE = re.compile(r"/(\d+)-chapter-(\d+(?:\.\d+)?)", re.IGNORECASE)
CLEAN_OUTPUT = False
stop_signal = False


def set_clean_output(value: bool) -> None:
    global CLEAN_OUTPUT
    CLEAN_OUTPUT = value


def set_stop_signal(value: bool) -> None:
    global stop_signal
    stop_signal = value


def is_comix_url(url: str) -> bool:
    host = (urlparse(url).hostname or "").lower()
    return any(host == domain or host.endswith(f".{domain}") for domain in COMIX_DOMAINS)


def _is_chapter_url(url: str) -> bool:
    return _CHAPTER_RE.search(urlparse(url).path) is not None


def _chapter_label(url: str, title: str = "") -> str:
    match = _CHAPTER_RE.search(urlparse(url).path)
    if match:
        return match.group(2)
    match = re.search(r"(?:chapter|ch\.?)[\s_-]*(\d+(?:\.\d+)?)", title, re.I)
    return match.group(1) if match else "1"


def _chapter_folder(label: str, url: str, index: int) -> str:
    number = _chapter_label(url, label)
    try:
        return f"chapter_{float(number):g}"
    except ValueError:
        return f"chapter_{index:04d}"


async def _launch_browser(patchright):
    try:
        return await patchright.chromium.launch(headless=True), "chromium"
    except PlaywrightError as exc:
        raise RuntimeError(f"Could not launch Patchright Chromium: {exc}") from exc


async def _fetch_chapter_links(page, series_url: str) -> list[tuple[str, str]]:
    base = series_url.split("?", 1)[0]
    chapters: list[tuple[str, str]] = []
    seen: set[str] = set()
    previous_first_href = None
    for page_number in range(1, 501):
        target = f"{base}?page={page_number}"
        await page.goto(target, wait_until="domcontentloaded", timeout=45000)
        try:
            if previous_first_href is None:
                await page.locator(".mchap-row__primary").first.wait_for(timeout=15000)
            else:
                await page.wait_for_function(
                    "previous => { const a = document.querySelector('.mchap-row__primary'); "
                    "return !a || a.getAttribute('href') !== previous; }",
                    arg=previous_first_href,
                    timeout=12000,
                )
        except PlaywrightError:
            if page_number > 1:
                break
        rows = await page.locator(".mchap-item").evaluate_all(
            "rows => rows.map(row => { const a = row.querySelector('.mchap-row__primary'); "
            "const title = row.querySelector('.mchap-row__title'); "
            "const chapter = row.querySelector('.mchap-row__ch'); "
            "return {href: a?.getAttribute('href'), label: title?.textContent?.trim() "
            "|| chapter?.textContent?.trim() || ''}; })"
        )
        if not rows:
            break
        previous_first_href = rows[0].get("href")
        added = 0
        for row in rows:
            href = row.get("href")
            if not href:
                continue
            chapter_url = urljoin(BASE_URL, href)
            try:
                validate_http_url(chapter_url, allowed_hosts=COMIX_DOMAINS)
            except ValueError:
                continue
            if not _is_chapter_url(chapter_url) or chapter_url in seen:
                continue
            seen.add(chapter_url)
            chapters.append((chapter_url, row.get("label") or ""))
            added += 1
        if added == 0:
            break
        if page_number % 20 == 0 and not CLEAN_OUTPUT:
            console.print(f"[cyan]Comix: found {len(chapters)} chapters across {page_number} pages.[/]")
    chapters.reverse()  # Comix lists newest first; downloads are chronological.
    return chapters


async def _fetch_chapter_images(page, chapter_url: str) -> list[str]:
    await page.goto(chapter_url, wait_until="domcontentloaded", timeout=60000)
    try:
        await page.locator(".rpage-page").first.wait_for(timeout=30000)
    except PlaywrightError as exc:
        raise RuntimeError(f"Comix reader did not render chapter pages: {chapter_url}") from exc

    # Scroll each page to trigger its lazy image.
    count = await page.locator(".rpage-page").count()
    urls: list[str] = []
    for number in range(1, count + 1):
        if stop_signal:
            break
        container = page.locator(f'.rpage-page[data-page="{number}"]')
        try:
            await container.scroll_into_view_if_needed(timeout=5000)
            image = container.locator("img").first
            await image.wait_for(timeout=15000)
            await page.wait_for_function(
                "n => { const el = document.querySelector('.rpage-page[data-page=\"' + n + '\"] img'); "
                "return el && el.complete && el.naturalWidth > 0; }",
                arg=number,
                timeout=15000,
            )
            src = await image.get_attribute("src")
            if src:
                absolute = urljoin(chapter_url, src)
                validate_http_url(absolute)
                if absolute not in urls:
                    urls.append(absolute)
        except (PlaywrightError, ValueError):
            continue
    return urls


async def fetch_comix_images(
    url: str,
    workers: int = 5,
    *,
    start_chapter: int = 0,
    max_retries: int = 5,
) -> tuple[list[tuple[str, str]], str]:
    """Return (image URL, chapter folder) pairs and the Comix title."""
    del workers, max_retries  # One browser page is used serially; navigation is not retried.
    try:
        validate_http_url(url, allowed_hosts=COMIX_DOMAINS)
    except ValueError as exc:
        raise RuntimeError(f"Unsafe Comix URL: {exc}") from exc
    if not CLEAN_OUTPUT:
        console.print(Panel.fit(f"[bold magenta]Comix[/]\n[yellow]{url}[/]", border_style="magenta"))

    async with async_playwright() as playwright:
        browser, browser_name = await _launch_browser(playwright)
        try:
            context = await browser.new_context(
                extra_http_headers={"Referer": BASE_URL + "/"}
            )
            page = await context.new_page()
            # Reader preferences are origin scoped; set eager preload before
            # opening any chapter so the SPA uses it during initial render.
            await page.goto(BASE_URL + "/", wait_until="domcontentloaded", timeout=30000)
            await page.evaluate("""() => {
                try {
                    const key = 'reader.default';
                    const prefs = JSON.parse(localStorage.getItem(key) || '{}');
                    prefs.preload = 'all';
                    localStorage.setItem(key, JSON.stringify(prefs));
                } catch (_) {}
            }""")
            await page.goto(url, wait_until="domcontentloaded", timeout=60000)
            try:
                title_node = page.locator("h1").first
                title = (await title_node.text_content(timeout=10000) or "").strip()
            except PlaywrightError:
                title = ""
            if not title:
                title = urlparse(url).path.rstrip("/").rsplit("/", 1)[-1].split("-", 1)[-1].replace("-", " ").title()

            if _is_chapter_url(url):
                chapters = [(url, title)]
            else:
                chapters = await _fetch_chapter_links(page, url)
                if not chapters:
                    raise RuntimeError("No Comix chapters found. The page may be blocked or its chapter list changed.")
            if not CLEAN_OUTPUT:
                console.print(f"[green]Comix: found {len(chapters)} chapter(s) using {browser_name}.[/]")

            async def read_images(chapter_url: str) -> list[str]:
                # Share one browser page sequentially; the SPA reader is resource heavy.
                return await _fetch_chapter_images(page, chapter_url)

            if _is_chapter_url(url):
                image_urls = await _fetch_chapter_images(page, url)
                if not image_urls:
                    raise RuntimeError(f"No Comix reader images found at {url}")
                folder = _chapter_folder(title, url, 1)
                pages = [(image, folder) for image in image_urls]
            else:
                pages = await collect_chapters(
                    chapters,
                    workers=1,  # A browser page is used serially for stable SPA rendering.
                    read_images=read_images,
                    folder_name=_chapter_folder,
                    stopped=lambda: stop_signal,
                    start_chapter=start_chapter,
                )
        finally:
            await browser.close()

    if not CLEAN_OUTPUT:
        table = Table(title="Comix extraction summary")
        table.add_column("Field", style="cyan")
        table.add_column("Value")
        table.add_row("Title", title)
        table.add_row("Chapters", str(len({folder for _, folder in pages})))
        table.add_row("Images", str(len(pages)))
        console.print(Panel(Align.center(table), border_style="magenta"))
    return pages, title
