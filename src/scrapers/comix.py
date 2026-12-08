"""Comix.to scraper.

Comix serves its chapter list and reader data through a signed, encrypted
single page app. Patchright lets the site's own JavaScript render the chapter
links and reader pages before MDL collects their image URLs.
"""

from __future__ import annotations

import asyncio
import re
from decimal import Decimal
from pathlib import Path
from urllib.parse import urlencode, urljoin, urlparse, urlunparse

from patchright.async_api import Error as PlaywrightError
from patchright.async_api import async_playwright
from rich.align import Align
from rich.console import Console
from rich.panel import Panel
from rich.table import Table

from src.config import get_config_path
from src.network.image_cache import cache_image, clear_cached_images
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


class _ComixChallenge(RuntimeError):
    """The chapter API requires the site's human verification check."""


async def _navigate(page, url: str, predicate: str, *, arg=None, timeout=30000):
    """Wait for reader content or an explicit API challenge, whichever arrives first."""
    challenge = asyncio.Event()

    async def inspect_response(response):
        parsed = urlparse(response.url)
        if (
            response.status == 403
            and is_comix_url(response.url)
            and parsed.path.startswith("/api/")
        ):
            try:
                payload = await response.json()
            except (PlaywrightError, ValueError):
                return
            if isinstance(payload, dict) and payload.get("error") == "captcha_required":
                challenge.set()

    page.on("response", inspect_response)
    ready = blocked = None
    try:
        await page.goto(url, wait_until="domcontentloaded", timeout=45000)
        ready = asyncio.create_task(page.wait_for_function(predicate, arg=arg, timeout=timeout))
        blocked = asyncio.create_task(challenge.wait())
        await asyncio.wait((ready, blocked), return_when=asyncio.FIRST_COMPLETED)
        if challenge.is_set():
            raise _ComixChallenge("Comix requires human verification for its chapter API.")
        await ready
    finally:
        page.remove_listener("response", inspect_response)
        for task in (ready, blocked):
            if task is not None and not task.done():
                task.cancel()
        await asyncio.gather(
            *(task for task in (ready, blocked) if task is not None), return_exceptions=True
        )


async def _verify_browser(page, return_url: str) -> None:
    """Let the user complete Comix's check in the same browser profile."""
    target = urlparse(return_url)
    relative = urlunparse(target._replace(scheme="", netloc="", fragment=""))
    challenge_url = BASE_URL + "/@waf/challenge?" + urlencode({"return": relative})
    console.print(
        "[yellow]Comix requires human verification. Complete the check in the opened "
        "Chromium window; downloading will resume automatically.[/]"
    )
    await page.goto(challenge_url, wait_until="domcontentloaded", timeout=45000)
    try:
        await page.wait_for_url(
            lambda url: is_comix_url(str(url)) and not urlparse(str(url)).path.startswith("/@waf/"),
            timeout=240000,
        )
    except PlaywrightError as exc:
        raise RuntimeError(
            "Comix verification was not completed. Rerun the download and complete "
            "the check in the Chromium window."
        ) from exc


async def _fetch_chapter_links(
    page, series_url: str, *, max_retries: int = 3
) -> list[tuple[str, str]]:
    """Read every rendered pagination page, failing if discovery stalls."""
    parsed = urlparse(series_url)
    base = urlunparse(parsed._replace(query="", fragment=""))
    chapters: dict[str, tuple[str, str]] = {}
    previous_first_href = None
    for page_number in range(1, 501):
        if stop_signal:
            return []
        for attempt in range(max_retries):
            try:
                # Missing anchors are a loading state, never a fresh page.
                await _navigate(
                    page,
                    f"{base}?page={page_number}",
                    "previous => { const a = document.querySelector('.mchap-row__primary'); "
                    "return a && a.getAttribute('href') !== previous; }",
                    arg=previous_first_href,
                )
                break
            except PlaywrightError as exc:
                if attempt + 1 == max_retries:
                    raise RuntimeError(
                        f"Comix chapter list stalled at page {page_number}; retry discovery."
                    ) from exc
                await asyncio.sleep(attempt + 1)
        rows = await page.locator(".mchap-item").evaluate_all(
            "rows => rows.map(row => { const a = row.querySelector('.mchap-row__primary'); "
            "const title = row.querySelector('.mchap-row__title'); "
            "const chapter = row.querySelector('.mchap-row__ch'); "
            "return {href: a?.getAttribute('href'), label: title?.textContent?.trim() "
            "|| chapter?.textContent?.trim() || ''}; })"
        )
        if not rows:
            raise RuntimeError(f"Comix returned no chapter rows on page {page_number}.")
        previous_first_href = rows[0].get("href")
        for row in rows:
            if not row.get("href"):
                continue
            chapter_url = urljoin(BASE_URL, row["href"])
            validate_http_url(chapter_url, allowed_hosts=COMIX_DOMAINS)
            if _is_chapter_url(chapter_url):
                chapters.setdefault(chapter_url, (chapter_url, row.get("label") or ""))
        text = await page.locator("body").inner_text()
        summary = re.search(
            r"Showing\s+([\d,]+)\s+to\s+([\d,]+)\s+of\s+([\d,]+)\s+items", text, re.I
        )
        if not summary:
            raise RuntimeError(
                "Comix pagination summary missing; cannot confirm chapter completeness."
            )
        first, last, total = (int(value.replace(",", "")) for value in summary.groups())
        if first != (page_number - 1) * 20 + 1:
            raise RuntimeError(f"Comix rendered the wrong chapter list for page {page_number}.")
        if not CLEAN_OUTPUT:
            console.print(f"[cyan]Comix: discovered {len(chapters)}/{total} chapter entries.[/]")
        if last >= total:
            if len(chapters) != total:
                raise RuntimeError(
                    f"Comix discovered {len(chapters)}/{total} chapter entries; retry discovery."
                )
            break
    else:
        raise RuntimeError("Comix exceeded 500 chapter list pages; discovery is incomplete.")

    # Multiple scan groups may publish the same number. Keep the site's first
    # release, matching one numbered folder per chapter instead of mixing pages.
    selected = {}
    for chapter_url, label in chapters.values():
        number = Decimal(_chapter_label(chapter_url, label))
        selected.setdefault(number, (chapter_url, label))
    return [selected[number] for number in sorted(selected)]


def _page_url(url: str, chapter: str, number: int) -> str:
    """Carry a stable local name in a fragment (never sent to the CDN)."""
    parsed = urlparse(url)
    suffix = parsed.path.rsplit(".", 1)[-1].lower()
    if suffix not in {"avif", "gif", "jpeg", "jpg", "png", "webp"}:
        suffix = "webp"
    filename = f"{chapter}-{number:03d}.{suffix}"
    return urlunparse(parsed._replace(fragment=urlencode({"mdl_filename": filename})))


async def _fetch_chapter_images(page, chapter_url: str) -> list[str]:
    # Browser-rendered images can be forbidden to a second HTTP client. Capture
    # their original responses while clearance is valid, spooling bytes to disk.
    captures = []

    async def capture(response):
        if response.request.resource_type != "image" or response.status != 200:
            return
        if not response.headers.get("content-type", "").startswith("image/"):
            return
        try:
            content = await response.body()
        except PlaywrightError:
            return
        if content:
            await cache_image(response.url, content)

    def on_response(response):
        captures.append(asyncio.create_task(capture(response)))

    page.on("response", on_response)
    try:
        return await _read_chapter_images(page, chapter_url)
    finally:
        page.remove_listener("response", on_response)
        if captures:
            await asyncio.gather(*captures)


async def _read_chapter_images(page, chapter_url: str) -> list[str]:
    try:
        await _navigate(page, chapter_url, "() => !!document.querySelector('.rpage-page')")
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
        except (PlaywrightError, ValueError) as exc:
            raise RuntimeError(
                f"Comix page {number}/{count} failed to render: {chapter_url}"
            ) from exc
    if stop_signal:
        return []
    if len(urls) != count:
        raise RuntimeError(f"Comix captured {len(urls)}/{count} pages: {chapter_url}")
    chapter = _chapter_label(chapter_url)
    return [_page_url(image, chapter, index) for index, image in enumerate(urls, 1)]


async def fetch_comix_images(
    url: str,
    workers: int = 5,
    *,
    start_chapter: int = 0,
    max_retries: int = 5,
) -> tuple[list[tuple[str, str]], str]:
    """Return (image URL, chapter folder) pairs and the Comix title."""
    del workers  # One browser page is used serially.
    try:
        validate_http_url(url, allowed_hosts=COMIX_DOMAINS)
    except ValueError as exc:
        raise RuntimeError(f"Unsafe Comix URL: {exc}") from exc
    if not CLEAN_OUTPUT:
        console.print(
            Panel.fit(f"[bold magenta]Comix[/]\n[yellow]{url}[/]", border_style="magenta")
        )

    # Store verification cookies outside the checkout. A fresh, ephemeral browser
    # loses Comix's WAF clearance and is challenged again on every invocation.
    clear_cached_images()
    profile = Path(get_config_path()).parent / "comix-browser"
    async with async_playwright() as playwright:
        for headless in (True, False):
            try:
                context = await playwright.chromium.launch_persistent_context(
                    str(profile), headless=headless
                )
            except PlaywrightError as exc:
                raise RuntimeError(
                    "Could not open Comix Chromium. Close other Comix download windows "
                    f"using this browser profile and retry: {exc}"
                ) from exc
            try:
                page = await context.new_page()
                if not headless:
                    await _verify_browser(page, url)
                pages, title = await _extract_pages(
                    page, url, start_chapter=start_chapter, max_retries=max_retries
                )
                break
            except _ComixChallenge as exc:
                if not headless:
                    raise RuntimeError(
                        "Comix still requires verification after the check. Rerun the download."
                    ) from exc
            except PlaywrightError as exc:
                raise RuntimeError(f"Comix browser failed: {exc}") from exc
            finally:
                await context.close()

    if not CLEAN_OUTPUT:
        table = Table(title="Comix extraction summary")
        table.add_column("Field", style="cyan")
        table.add_column("Value")
        table.add_row("Title", title)
        table.add_row("Chapters", str(len({folder for _, folder in pages})))
        table.add_row("Images", str(len(pages)))
        console.print(Panel(Align.center(table), border_style="magenta"))
    return pages, title


async def _extract_pages(page, url: str, *, start_chapter: int, max_retries: int):
    """Extract with the browser session that owns the current WAF clearance."""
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
        title = (
            urlparse(url)
            .path.rstrip("/")
            .rsplit("/", 1)[-1]
            .split("-", 1)[-1]
            .replace("-", " ")
            .title()
        )

    if _is_chapter_url(url):
        chapters = [(url, title)]
    else:
        chapters = await _fetch_chapter_links(page, url, max_retries=max_retries)
        if not chapters:
            raise RuntimeError(
                "No Comix chapters found. The page may be blocked or its chapter list changed."
            )
    if not CLEAN_OUTPUT:
        console.print(f"[green]Comix: found {len(chapters)} chapter(s) using Chromium.[/]")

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
    return pages, title
