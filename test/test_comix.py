"""Regression coverage for Comix pagination, page naming and CBZ cleanup."""

import zipfile
from unittest.mock import AsyncMock, MagicMock
from xml.etree import ElementTree as ET

import pytest
from patchright.async_api import TimeoutError as BrowserTimeout

from src import cbz, downloader
from src.scrapers import comix
from src.utils import image_filename


class ChapterPage:
    """Navigation briefly removes rows before rendering the requested page."""

    def __init__(self, *, stall=False):
        self.number = 0
        self.stall = stall

    async def goto(self, url, **kwargs):
        self.number = int(url.rsplit("=", 1)[-1])

    async def wait_for_function(self, script, **kwargs):
        assert "return !a" not in script, "Missing rows during loading are not a fresh page"
        if self.stall and self.number == 2:
            raise BrowserTimeout("stalled")

    def locator(self, selector):
        locator = MagicMock()
        start = (self.number - 1) * 20
        end = min(start + 20, 45)
        locator.evaluate_all = AsyncMock(
            return_value=[
                {"href": f"/title/hash-series/{1000 - i}-chapter-{100 - i}", "label": ""}
                for i in range(start, end)
            ]
        )
        locator.inner_text = AsyncMock(return_value=f"Showing {start + 1} to {end} of 45 items")
        return locator


async def test_pagination_waits_for_fresh_rows_and_includes_oldest_chapter(monkeypatch):
    monkeypatch.setattr(comix, "CLEAN_OUTPUT", True)
    monkeypatch.setattr(comix, "stop_signal", False)
    page = ChapterPage()
    chapters = await comix._fetch_chapter_links(page, "https://comix.to/title/hash-series")
    assert page.number == 3
    assert len(chapters) == 45
    assert chapters[0][0].endswith("-chapter-56")
    assert chapters[-1][0].endswith("-chapter-100")


async def test_stalled_pagination_fails_instead_of_returning_latest_page(monkeypatch):
    monkeypatch.setattr(comix, "stop_signal", False)
    with pytest.raises(RuntimeError, match="stalled at page 2"):
        await comix._fetch_chapter_links(
            ChapterPage(stall=True), "https://comix.to/title/hash", max_retries=1
        )


async def test_unrendered_reader_page_fails_whole_chapter(monkeypatch):
    monkeypatch.setattr(comix, "stop_signal", False)
    page = MagicMock()
    page.goto = AsyncMock()
    locator = MagicMock()
    locator.first.wait_for = AsyncMock()
    locator.count = AsyncMock(return_value=2)
    locator.scroll_into_view_if_needed = AsyncMock(side_effect=BrowserTimeout("missing"))
    page.locator.return_value = locator
    with pytest.raises(RuntimeError, match="page 1/2 failed"):
        await comix._fetch_chapter_images(page, "https://comix.to/title/hash/1-chapter-87.5")


async def test_opaque_cdn_page_download_has_ordered_name_and_cbz_cleans_folder(
    tmp_path, monkeypatch
):
    root = tmp_path / "Title"
    folder = root / "chapter_87.5"
    url = comix._page_url("https://cdn.example/opaque-token?signature=keep", "87.5", 2)
    assert url.startswith("https://cdn.example/opaque-token?signature=keep#")
    assert image_filename(url) == "87.5-002.webp"
    response = MagicMock()
    response.status = 200
    response.read = AsyncMock(return_value=b"RIFFtestWEBPpage")
    session = MagicMock()
    session.get.return_value.__aenter__ = AsyncMock(return_value=response)
    session.get.return_value.__aexit__ = AsyncMock(return_value=False)
    monkeypatch.setattr(downloader, "stop_signal", False)
    result = await downloader.download_all_pages(
        [(url, str(folder))],
        session=session,
        track_to_db=False,
        track_history=False,
    )
    assert result.complete
    assert (folder / "87.5-002.webp").read_bytes() == b"RIFFtestWEBPpage"
    archive = cbz.create_cbz_for_all(str(root))
    assert not folder.exists()
    with zipfile.ZipFile(archive) as book:
        assert book.read("chapter_87.5/87.5-002.webp") == b"RIFFtestWEBPpage"
        assert ET.fromstring(book.read("ComicInfo.xml")).findtext("PageCount") == "1"


def test_filename_hint_cannot_escape_folder():
    assert image_filename("https://cdn.example/token#mdl_filename=../../bad.webp") == "token"


async def test_multiple_group_releases_do_not_mix_into_one_chapter(monkeypatch):
    monkeypatch.setattr(comix, "stop_signal", False)
    page = ChapterPage()
    original_locator = page.locator

    def locator(selector):
        result = original_locator(selector)
        if selector == ".mchap-item" and page.number == 1:
            rows = result.evaluate_all.return_value
            # Two distinct release IDs for chapter 100.
            rows[1]["href"] = "/title/hash-series/999-chapter-100"
        return result

    page.locator = locator
    chapters = await comix._fetch_chapter_links(page, "https://comix.to/title/hash")
    assert len(chapters) == 44
    assert [url for url, _ in chapters if url.endswith("-chapter-100")] == [
        "https://comix.to/title/hash-series/1000-chapter-100"
    ]
