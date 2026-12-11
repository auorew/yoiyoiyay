"""Offline tests for pixiv backend using recorded JSON fixtures."""

import json

from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import msgspec
import pytest

from yoiyoi.services.namedtuples import PixivContent, PixivMedia
from yoiyoi.services.pixiv import api

FIXTURES = Path(__file__).parent / "pixiv_fixtures"

MULTI_IDS = [102228556, 101498636]
SINGLE_IDS = [153111479]
DELETED_ID = 102990564
UGOIRA_IDS = [138099676, 137086072]
HASHED_IDS = [152730420, 153099099]


def _ns(data):
    # Keep empty dicts as {} so falsy checks like `elif illust.meta_single_page:`
    # behave like real dicts while non-empty dicts support attribute access.
    if isinstance(data, dict):
        if not data:
            return {}
        return SimpleNamespace(**{k: _ns(v) for k, v in data.items()})
    if isinstance(data, list):
        return [_ns(x) for x in data]
    return data


def load_fixture(illust_id: int) -> dict:
    return json.loads((FIXTURES / f"{illust_id}.json").read_text("utf-8"))


def load_illust(illust_id: int):
    return _ns(load_fixture(illust_id)["illust"])


class FakeAppPixivAPI:
    def __init__(self, *, detail, requested_ids: list[int]):
        self._detail = detail
        self._requested_ids = requested_ids

    async def login(self, refresh_token: str):
        return None

    async def illust_detail(self, pixiv_id: int):
        self._requested_ids.append(pixiv_id)
        return self._detail


class FakePixivClient:
    def __init__(self, api_instance: FakeAppPixivAPI):
        self._api_instance = api_instance

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        return False


def patch_pixiv_client_from_fixture(monkeypatch, illust_id: int):
    raw = load_fixture(illust_id)
    detail = SimpleNamespace(error=raw["error"], illust=_ns(raw["illust"]))
    requested_ids: list[int] = []

    def _client_factory():
        fake_aapi = FakeAppPixivAPI(detail=detail, requested_ids=requested_ids)
        return FakePixivClient(fake_aapi)

    def _aapi_factory(client=None):
        return client._api_instance

    monkeypatch.setattr(api, "PixivClient", _client_factory)
    monkeypatch.setattr(api, "AppPixivAPI", _aapi_factory)
    return requested_ids


# ---------------------------------------------------------------------------
# deleted / invisible artwork
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_deleted_or_invisible_artwork_returns_none(monkeypatch):
    requested_ids = patch_pixiv_client_from_fixture(monkeypatch, DELETED_ID)

    assert await api.get_pixiv_info(DELETED_ID) is None
    assert await api.get_pixiv_links(DELETED_ID) is None
    assert requested_ids == [DELETED_ID, DELETED_ID]


# ---------------------------------------------------------------------------
# single & multiple image posts
# ---------------------------------------------------------------------------


@pytest.mark.anyio
@pytest.mark.parametrize("illust_id", SINGLE_IDS)
async def test_single_image_fixture(illust_id):
    illust = load_illust(illust_id)
    result = await api.get_pixiv_media(illust)

    assert isinstance(result, PixivMedia)
    assert result.id == illust_id
    assert len(result.content) == 1
    assert result.content[0] == PixivContent(
        f"{illust_id}_p0",
        illust.meta_single_page.original_image_url,
        0,
        illust.image_urls.large,
        0,
    )


@pytest.mark.anyio
@pytest.mark.parametrize("illust_id", MULTI_IDS)
async def test_multiple_images_fixture(illust_id):
    illust = load_illust(illust_id)
    result = await api.get_pixiv_media(illust)

    assert isinstance(result, PixivMedia)
    assert result.id == illust_id
    assert len(result.content) == illust.page_count
    assert len(result.content) == len(illust.meta_pages)

    expected_stems = [
        page.image_urls.original.rsplit("/", 1)[1].split(".")[0]
        for page in illust.meta_pages
    ]
    expected_originals = [page.image_urls.original for page in illust.meta_pages]
    expected_thumbs = [page.image_urls.large for page in illust.meta_pages]

    assert [item.id for item in result.content] == expected_stems
    assert [item.original for item in result.content] == expected_originals
    assert [item.thumb for item in result.content] == expected_thumbs


# ---------------------------------------------------------------------------
# hashed artwork filenames (potential breaking change)
# ---------------------------------------------------------------------------


@pytest.mark.anyio
@pytest.mark.parametrize("illust_id", HASHED_IDS)
async def test_hashed_single_image_naming_preserves_revision(illust_id):
    illust = load_illust(illust_id)
    orig_url = illust.meta_single_page.original_image_url
    expected_stem = orig_url.rsplit("/", 1)[-1].rsplit(".", 1)[0]

    assert f"{illust_id}-" in expected_stem
    assert expected_stem.endswith("_p0")

    result = await api.get_pixiv_media(illust)
    assert len(result.content) == 1
    assert result.content[0].original == orig_url
    assert result.content[0].id == expected_stem


@pytest.mark.parametrize(
    "url, expected_id, expected_illust, expected_format",
    [
        (
            "https://i.pximg.net/img-original/img/2026/12/11/20/51/45/153111479_p0.jpg",
            "153111479_p0",
            "0",
            "jpg",
        ),
        (
            "https://i.pximg.net/img-original/img/2026/12/02/00/30/13/152730420-c62df29f37f0029555e8222b4773ec1f_p0.png",
            "152730420-c62df29f37f0029555e8222b4773ec1f_p0",
            "0",
            "png",
        ),
    ],
)
def test_pixiv_file_regex_matches_revision_hash(
    url, expected_id, expected_illust, expected_format
):
    match = api.LINKS["pixiv"]["file"].search(url)
    assert match is not None
    assert match.group("id") == expected_id
    assert match.group("illust") == expected_illust
    assert match.group("format") == expected_format


# ---------------------------------------------------------------------------
# ugoira animations
# ---------------------------------------------------------------------------


@pytest.mark.anyio
@pytest.mark.parametrize("illust_id", UGOIRA_IDS)
async def test_ugoira_fixture_with_recorded_response(monkeypatch, illust_id):
    raw = load_fixture(illust_id)
    illust = _ns(raw["illust"])
    ugoira_body = raw["ugoira_response"]["text"].encode("utf-8")
    expected_mp4 = msgspec.json.decode(ugoira_body)["data"][0]["preview"]["mp4"]

    async def _make_request(*args, **kwargs):
        return httpx.Response(200, content=ugoira_body)

    monkeypatch.setattr(api, "make_request", _make_request)

    result = await api.get_pixiv_media(illust)
    assert isinstance(result, PixivMedia)
    assert result.type == "ugoira"
    assert len(result.content) == 1
    assert result.content[0] == PixivContent(
        str(illust_id),
        expected_mp4,
        0,
        illust.image_urls.large,
        0,
    )


@pytest.mark.anyio
async def test_get_sizes_fetches_original_and_thumb_sizes(monkeypatch):
    illust = load_illust(MULTI_IDS[0])
    expected_calls = len(illust.meta_pages) * 2
    mock_size = AsyncMock(return_value=2048)
    monkeypatch.setattr(api, "get_content_size", mock_size)

    result = await api.get_pixiv_media(illust, get_sizes=True)
    assert mock_size.await_count == expected_calls
    assert all(
        item.original_size == 2048 and item.thumb_size == 2048 for item in result.content
    )


# ---------------------------------------------------------------------------
# live tests (opt-in)
# ---------------------------------------------------------------------------


@pytest.mark.anyio
@pytest.mark.live
async def test_live_custom_ids_fetch_media(live_pixiv_ids):
    for illust_id in live_pixiv_ids:
        result = await api.get_pixiv_links(illust_id)
        assert result is not None, f"Artwork {illust_id} was deleted, private, or failed."
        assert isinstance(result, PixivMedia)
        assert result.id == illust_id
        assert result.type in {"illust", "manga", "ugoira", "novel"}
        assert len(result.content) >= 1

        for item in result.content:
            assert isinstance(item, PixivContent)
            assert item.id
            assert item.original.startswith("https://")
            assert item.thumb.startswith("https://")


@pytest.mark.anyio
@pytest.mark.live
async def test_live_custom_ids_content_sizes(live_pixiv_ids):
    for illust_id in live_pixiv_ids:
        illust = await api.get_pixiv_info(illust_id)
        if illust is None:
            pytest.skip(f"Artwork {illust_id} is unavailable.")

        media = await api.get_pixiv_media(illust, get_sizes=True)
        assert len(media.content) >= 1
        for item in media.content:
            assert item.original_size > 0
            assert item.thumb_size > 0
