"""WeebCentral series bootstrap reuses the direct-host discovery pipeline."""

from unittest.mock import AsyncMock

import pytest

import main
from src.downloader import DownloadResult
from src.scrapers import weebcentral
from src.scrapers.generic import BASE_URLS

SERIES_URL = "https://weebcentral.com/series/series-id/Display-Title"
CHAPTER_URLS = ["https://weebcentral.com/chapters/first", "https://weebcentral.com/chapters/other"]


@pytest.mark.parametrize("base", BASE_URLS)
async def test_series_bootstraps_once_then_probes_direct_hosts(base, tmp_path, monkeypatch):
    slug = "Exact-Image_Slug--v2"
    links = AsyncMock(return_value=(CHAPTER_URLS, "<h1>Different display title</h1>"))
    images = AsyncMock(return_value=([f"{base}{slug}/0042.5-001.png"], "Display title"))
    monkeypatch.setattr(weebcentral, "fetch_weebcentral_chapter_links", links)
    monkeypatch.setattr(weebcentral, "fetch_weebcentral_images", images)
    destination = str(tmp_path / "Saved title")
    pages = [(f"{base}{slug}/0003-001.png", destination + "/chapter_0003")]
    gather = AsyncMock(return_value=pages)
    download = AsyncMock(return_value=DownloadResult(1, 1, [pages[0][1]]))
    monkeypatch.setattr(main, "gather_all_urls", gather)
    monkeypatch.setattr(main, "download_all_pages", download)

    await main._download_url_source(
        "weebcentral",
        SERIES_URL,
        workers=4,
        max_retries=2,
        start_chapter=3,
        start_page=2,
        max_pages=100,
        output_path=destination,
    )

    links.assert_awaited_once_with(SERIES_URL)
    images.assert_awaited_once_with(CHAPTER_URLS[0])
    gather.assert_awaited_once_with(
        slug,
        start_chapter=3,
        start_page=2,
        max_pages=100,
        max_decimals=10,
        workers=4,
        folder_base=destination,
    )
    assert download.call_args.args[0] == pages
    assert download.call_args.kwargs["source_id"] == slug
    assert download.call_args.kwargs["source_url"] == SERIES_URL


async def test_library_update_reuses_saved_slug_without_browser(monkeypatch, tmp_path):
    resolve = AsyncMock(side_effect=AssertionError("Must reuse saved image slug"))
    gather = AsyncMock(return_value=[])
    monkeypatch.setattr(main, "fetch_weebcentral_manga_slug", resolve)
    monkeypatch.setattr(main, "gather_all_urls", gather)
    await main._update_tracked_title(
        {
            "manga_name": "Renamed Title",
            "source_type": "weebcentral",
            "source_url": SERIES_URL,
            "source_id": "Exact_CDN-Slug",
            "output_path": str(tmp_path),
            "latest_chapter_local": 12.5,
        },
        workers=4,
        start_page=1,
        max_pages=80,
        max_retries=2,
        output_format=None,
        cbz_layout="series",
        reading_direction="auto",
        metadata_language=None,
        optimize_mode="off",
    )
    resolve.assert_not_awaited()
    assert gather.call_args.args[0] == "Exact_CDN-Slug"
    assert gather.call_args.kwargs["start_chapter"] == 12
    assert gather.call_args.kwargs["max_pages"] == 80


async def test_no_chapters_fails_before_image_discovery(monkeypatch):
    monkeypatch.setattr(
        weebcentral, "fetch_weebcentral_chapter_links", AsyncMock(return_value=([], ""))
    )
    images = AsyncMock()
    monkeypatch.setattr(weebcentral, "fetch_weebcentral_images", images)
    with pytest.raises(RuntimeError, match="No WeebCentral chapters"):
        await weebcentral.fetch_weebcentral_manga_slug(SERIES_URL)
    images.assert_not_awaited()
