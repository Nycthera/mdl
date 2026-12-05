"""Regression coverage for Comix pagination, page naming and CBZ cleanup."""

import asyncio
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

    def on(self, event, callback):
        pass

    def remove_listener(self, event, callback):
        pass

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
    page.wait_for_function = AsyncMock(return_value=True)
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


async def test_captcha_response_interrupts_render_wait_immediately():
    page = MagicMock()
    response = MagicMock(status=403, url="https://comix.to/api/v1/manga/hash/chapters")
    response.json = AsyncMock(return_value={"error": "captcha_required"})
    callbacks = {}
    page.on.side_effect = lambda event, callback: callbacks.update({event: callback})

    async def goto(*args, **kwargs):
        await callbacks["response"](response)

    async def wait_for_function(*args, **kwargs):
        await asyncio.Event().wait()

    page.goto = AsyncMock(side_effect=goto)
    page.wait_for_function = wait_for_function
    with pytest.raises(comix._ComixChallenge, match="human verification"):
        await asyncio.wait_for(
            comix._navigate(page, "https://comix.to/title/hash", "() => false"), 1
        )
    page.remove_listener.assert_called_once_with("response", callbacks["response"])


async def test_verification_timeout_gives_actionable_error():
    page = MagicMock()
    page.goto = AsyncMock()
    page.wait_for_url = AsyncMock(side_effect=BrowserTimeout("verification pending"))
    with pytest.raises(RuntimeError, match="check in the Chromium window"):
        await comix._verify_browser(page, "https://comix.to/title/hash")
    assert page.goto.call_args.args[0].startswith("https://comix.to/@waf/challenge?return=")


async def test_challenge_reopens_same_profile_visibly_and_resumes(tmp_path, monkeypatch):
    contexts = [MagicMock(), MagicMock()]
    for context in contexts:
        context.new_page = AsyncMock(return_value=MagicMock())
        context.close = AsyncMock()
    playwright = MagicMock()

    async def launch(*args, **kwargs):
        if not kwargs["headless"]:
            contexts[0].close.assert_awaited_once()
        return contexts[0] if kwargs["headless"] else contexts[1]

    playwright.chromium.launch_persistent_context = AsyncMock(side_effect=launch)
    manager = MagicMock()
    manager.__aenter__ = AsyncMock(return_value=playwright)
    manager.__aexit__ = AsyncMock(return_value=False)
    monkeypatch.setattr(comix, "async_playwright", lambda: manager)
    monkeypatch.setattr(comix, "get_config_path", lambda: str(tmp_path / "config.json"))
    monkeypatch.setattr(comix, "CLEAN_OUTPUT", True)
    extract = AsyncMock(side_effect=[comix._ComixChallenge("captcha"), ([], "Title")])
    verify = AsyncMock()
    monkeypatch.setattr(comix, "_extract_pages", extract)
    monkeypatch.setattr(comix, "_verify_browser", verify)
    assert await comix.fetch_comix_images("https://comix.to/title/hash") == ([], "Title")
    calls = playwright.chromium.launch_persistent_context.call_args_list
    assert [call.kwargs["headless"] for call in calls] == [True, False]
    assert calls[0].args == calls[1].args == (str(tmp_path / "comix-browser"),)
    verify.assert_awaited_once_with(
        contexts[1].new_page.return_value, "https://comix.to/title/hash"
    )
    contexts[1].close.assert_awaited_once()


async def test_browser_response_is_spooled_and_used_without_second_http_request(
    tmp_path, monkeypatch
):
    from src.network import image_cache

    image_cache.clear_cached_images()
    raw_url = "https://cdn.example/browser-only-token"
    url = comix._page_url(raw_url, "1", 1)
    body = b"RIFFtestWEBPbrowser-page"
    response = MagicMock(status=200, url=raw_url, headers={"content-type": "image/webp"})
    response.request.resource_type = "image"
    response.body = AsyncMock(return_value=body)
    page = MagicMock()
    callbacks = {}
    page.on.side_effect = lambda event, callback: callbacks.update({event: callback})

    async def render(*args):
        callbacks["response"](response)
        return [url]

    monkeypatch.setattr(comix, "_read_chapter_images", render)
    session = MagicMock()
    monkeypatch.setattr(downloader, "stop_signal", False)
    try:
        assert await comix._fetch_chapter_images(
            page, "https://comix.to/title/hash/1-chapter-1"
        ) == [url]
        assert image_cache.read_cached_image(url) == body
        assert image_cache.read_cached_image(raw_url) == body
        root = tmp_path / "Title"
        folder = root / "chapter_1"
        result = await downloader.download_all_pages(
            [(url, str(folder))],
            session=session,
            track_to_db=False,
            track_history=False,
        )
        assert result.complete
        session.get.assert_not_called()
        assert (folder / "1-001.webp").read_bytes() == body
        archive = cbz.create_cbz_for_all(str(root))
        assert not folder.exists()
        with zipfile.ZipFile(archive) as book:
            assert book.read("chapter_1/1-001.webp") == body
    finally:
        image_cache.clear_cached_images()
    assert image_cache.read_cached_image(url) is None
