"""WeebCentral scraper using Patchright Chromium browser automation."""

import asyncio
import re
from urllib.parse import urljoin, urlparse

from bs4 import BeautifulSoup
from patchright.async_api import Error as PlaywrightError
from patchright.async_api import async_playwright
from rich.align import Align
from rich.console import Console
from rich.panel import Panel
from rich.table import Table

from src.scrapers.generic import BASE_URLS

console = Console()

# Title pattern from image URLs
TITLE_PATTERN = re.compile(r"/manga/([^/]+)/", re.IGNORECASE)
WEEBCENTRAL_CHAPTER_URL_PATTERN = re.compile(r"/chapters/[^/?#]+", re.IGNORECASE)

# Global configuration
CLEAN_OUTPUT = False


def set_clean_output(value: bool) -> None:
    """Set the clean output mode globally."""
    global CLEAN_OUTPUT
    CLEAN_OUTPUT = value


def extract_title_from_image_urls(img_urls: list[str]) -> str:
    """Extract manga title from image URLs."""
    for url in img_urls:
        match = TITLE_PATTERN.search(url)
        if match:
            return match.group(1)
    return "Unknown_Title"


async def fetch_weebcentral_images(url: str) -> tuple[list[str], str]:
    """Fetch images from WeebCentral using Patchright Chromium."""
    if not CLEAN_OUTPUT:
        console.print(
            Panel.fit(
                f"[bold magenta]WeebCentral ✨[/bold magenta]\n[yellow]{url}[/]",
                title="[white on magenta] Weeb Mode [/]",
                border_style="magenta",
            )
        )

    async with async_playwright() as p:
        try:
            browser = await p.chromium.launch(headless=True, args=[])
        except PlaywrightError as exc:
            raise RuntimeError(f"Failed to launch Patchright Chromium: {exc}") from exc

        if not CLEAN_OUTPUT:
            console.print("[green]Using Patchright Chromium[/]")

        try:
            page = await browser.new_page()

            if not CLEAN_OUTPUT:
                console.print("[cyan] Loading page... please wait...[/]")
            try:
                response = await page.goto(url, wait_until="load", timeout=45000)
                if not response or response.status != 200:
                    if not CLEAN_OUTPUT:
                        console.print(
                            f"[red] Failed to load page (status {response.status if response else 0})[/]"
                        )
                    return [], "Unknown_Title"
            except PlaywrightError as e:
                if not CLEAN_OUTPUT:
                    console.print(f"[red] Page load warning: {e}[/]")
                return [], "Unknown_Title"

            if not CLEAN_OUTPUT:
                console.print("[yellow] Scrolling for lazy-loaded images...[/]")
            for _ in range(20):
                await page.mouse.wheel(0, 1200)
                await asyncio.sleep(0.7)

            await asyncio.sleep(4)

            img_elements = await page.query_selector_all("img")
            img_urls = []
            for img in img_elements:
                src = await img.get_attribute("src")
                if src and "/manga/" in src and src.endswith(".png"):
                    img_urls.append(urljoin(url, src))

            title = extract_title_from_image_urls(img_urls)
        finally:
            await browser.close()

        if not CLEAN_OUTPUT:
            # --- Fancy summary table ---
            table = Table(title="[bold magenta]WeebCentral Extraction Summary[/bold magenta]")
            table.add_column("Field", style="cyan", no_wrap=True)
            table.add_column("Value", style="white")

            table.add_row("Title", f"[bold white]{title}[/]")
            table.add_row("Images Found", f"[green]{len(img_urls)}[/]")
            table.add_row(
                "Status",
                ("[bold green]Success[/]" if img_urls else "[bold red]No images found[/]"),
            )

            console.print()
            console.print(
                Panel(
                    Align.center(table),
                    border_style="magenta",
                    title="Scan Complete",
                )
            )

        return img_urls, title


async def fetch_weebcentral_chapter_links(url: str) -> tuple[list[str], str]:
    """Return chapter URLs and rendered HTML from a WeebCentral manga page."""
    async with async_playwright() as p:
        try:
            browser = await p.chromium.launch(headless=True, args=[])
        except PlaywrightError as exc:
            raise RuntimeError(f"Failed to launch Patchright Chromium: {exc}") from exc

        try:
            page = await browser.new_page()
            response = await page.goto(url, wait_until="load", timeout=45000)
            if not response or response.status != 200:
                raise RuntimeError(
                    f"Failed to load WeebCentral manga page (status {response.status if response else 0})"
                )
            contents = await page.content()
            soup = BeautifulSoup(contents, "html.parser")
            chapter_urls = list(
                dict.fromkeys(
                    absolute_url
                    for anchor in soup.find_all("a", href=True)
                    if (absolute_url := urljoin(url, anchor["href"]))
                    and (parsed := urlparse(absolute_url)).hostname
                    and parsed.hostname.lower().removeprefix("www.") == "weebcentral.com"
                    and WEEBCENTRAL_CHAPTER_URL_PATTERN.match(parsed.path)
                )
            )
            return chapter_urls, contents
        finally:
            await browser.close()


async def fetch_weebcentral_manga_slug(url: str) -> str:
    """Resolve a manga page to its direct-image slug using one chapter.

    The slug can then be passed to gather_all_urls(), which already knows the
    image hosts and chapter/page filename format.
    """
    chapter_urls, _ = await fetch_weebcentral_chapter_links(url)
    if not chapter_urls:
        raise RuntimeError(f"No WeebCentral chapters found at {url}")
    images, _ = await fetch_weebcentral_images(chapter_urls[0])
    for image in images:
        for base in BASE_URLS:
            if image.startswith(base):
                match = re.fullmatch(r"([^/]+)/\d+(?:\.\d+)?-\d+\.png", image[len(base) :])
                if match:
                    return match.group(1)
    raise RuntimeError(f"No supported direct-image URL found for {url}")
