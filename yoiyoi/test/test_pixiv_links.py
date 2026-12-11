"""Offline tests for the pixiv backend using recorded JSON fixtures.

Layout:
    1. constants
    2. fixture loading helpers
    3. fakes for the pixiv client
    4. builders for media / senders
    5. API tests (illust -> PixivMedia)
    6. sender tests (PixivMedia -> MediaItem stream, incl. the >10 images rule)
    7. live tests (opt-in)

Fixtures are recorded with record_pixiv_fixtures.py.
"""

import json

from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import msgspec
import pytest

from yoiyoi.bot import PixivParse
from yoiyoi.services.base import MediaItem, SenderError
from yoiyoi.services.namedtuples import PixivContent, PixivMedia
from yoiyoi.services.pixiv import api as pixiv_api
from yoiyoi.services.pixiv import sender as pixiv_sender

# ---------------------------------------------------------------------------
# constants
# ---------------------------------------------------------------------------

FIXTURES = Path(__file__).parent / "pixiv_fixtures"

# Telegram media groups hold at most this many files.
MAX_FILES = 10

SINGLE_IDS = [153111479]
MULTI_IDS = [102228556, 101498636]
UGOIRA_IDS = [138099676, 137086072]
HASHED_IDS = [152730420, 153099099]
DELETED_ID = 102990564
LARGE_ID = 153071800  # 20 images
SMALL_ID = 152914235  # 5 images


# ---------------------------------------------------------------------------
# fixture helpers
# ---------------------------------------------------------------------------


def to_namespace(data):
    """Recursively turn dicts into attribute-accessible namespaces.

    Empty dicts stay ``{}`` so that falsy checks such as
    ``elif illust.meta_single_page:`` behave like they do on real responses.
    """
    if isinstance(data, dict):
        if not data:
            return {}
        return SimpleNamespace(**{k: to_namespace(v) for k, v in data.items()})
    if isinstance(data, list):
        return [to_namespace(x) for x in data]
    return data


def load_fixture(illust_id: int) -> dict:
    path = FIXTURES / f"{illust_id}.json"
    if not path.exists():
        pytest.fail(
            f"Missing fixture {path.name}. "
            "Add the id to record_pixiv_fixtures.py IDS and run it."
        )
    return json.loads(path.read_text("utf-8"))


def load_illust(illust_id: int):
    return to_namespace(load_fixture(illust_id)["illust"])


def url_stem(url: str) -> str:
    """``https://host/a/b/123_p0.png`` -> ``123_p0``."""
    return url.rsplit("/", 1)[-1].rsplit(".", 1)[0]


def url_filename(url: str) -> str:
    return url.rsplit("/", 1)[-1]


# ---------------------------------------------------------------------------
# fakes for the pixiv client
# ---------------------------------------------------------------------------


class FakeAppPixivAPI:
    def __init__(self, detail):
        self._detail = detail
        self.requested_ids: list[int] = []

    async def login(self, refresh_token: str):
        return None

    async def illust_detail(self, pixiv_id: int):
        self.requested_ids.append(pixiv_id)
        return self._detail


class FakePixivClient:
    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        return False


def patch_pixiv_api(monkeypatch, illust_id: int) -> list[int]:
    """Make ``pixiv_api`` answer with a recorded fixture.

    Returns the list that collects every requested illustration id.
    """
    raw = load_fixture(illust_id)
    detail = SimpleNamespace(error=raw["error"], illust=to_namespace(raw["illust"]))
    fake_api = FakeAppPixivAPI(detail)

    monkeypatch.setattr(pixiv_api, "PixivClient", FakePixivClient)
    monkeypatch.setattr(pixiv_api, "AppPixivAPI", lambda client=None: fake_api)
    return fake_api.requested_ids


# ---------------------------------------------------------------------------
# builders
# ---------------------------------------------------------------------------


def make_pixiv_media(count: int, *, illust_type: str = "illust") -> PixivMedia:
    """Synthetic media with ``count`` pages named ``100_p0 .. 100_p{count-1}``."""
    if illust_type == "ugoira":
        items = [
            PixivContent(
                id="100",
                original="https://t-hk.ugoira.com/ugoira/100.mp4",
                original_size=0,
                thumb="https://i.pximg.net/c/600x1200_90_webp/img-master/img/100_master1200.jpg",
                thumb_size=0,
            )
        ]
    else:
        items = [
            PixivContent(
                id=f"100_p{i}",
                original=f"https://i.pximg.net/img-original/img/100_p{i}.png",
                original_size=0,
                thumb=f"https://i.pximg.net/c/600x1200_90_webp/img-master/img/100_p{i}_master1200.jpg",
                thumb_size=0,
            )
            for i in range(count)
        ]
    return PixivMedia(
        "https://www.pixiv.net/artworks/100",
        100,
        illust_type,
        1,
        "artist",
        "artist_acc",
        "2026-01-01T00:00:00+00:00",
        "Title",
        "Caption",
        items,
    )


def make_sender(
    tmp_path: Path,
    *,
    illust: str | None = None,
    px_orig: bool = False,
) -> pixiv_sender.PixivSender:
    """PixivSender whose downloads are replaced with tiny local files."""
    update = SimpleNamespace(update_id=1)
    link = SimpleNamespace(
        id=100,
        link="https://www.pixiv.net/artworks/100",
        illust=illust,
        action=None,
    )
    chat = SimpleNamespace(px_orig=px_orig)

    sender = pixiv_sender.PixivSender(update, link, chat)
    sender.storage_dir = tmp_path
    sender.storage = set()

    async def _download(url, headers=None):
        path = tmp_path / url_filename(url)
        path.write_bytes(b"img")
        return path, path

    sender.download_helper = AsyncMock(side_effect=_download)
    return sender


def sender_for(
    monkeypatch,
    tmp_path: Path,
    media: PixivMedia | None,
    *,
    illust: str | None = None,
    px_orig: bool = False,
) -> pixiv_sender.PixivSender:
    """Sender that "finds" ``media`` (or nothing, if None) on pixiv.

    ``pixiv_parse`` is intentionally NOT patched: tests exercise the real one.
    """
    monkeypatch.setattr(pixiv_sender, "get_pixiv_links", AsyncMock(return_value=media))
    monkeypatch.setattr(pixiv_sender, "get_info", AsyncMock(return_value="caption"))
    return make_sender(tmp_path, illust=illust, px_orig=px_orig)


async def sender_from_fixture(
    monkeypatch,
    tmp_path: Path,
    illust_id: int,
    *,
    illust: str | None = None,
) -> tuple[pixiv_sender.PixivSender, PixivMedia]:
    """Sender fed by a real recorded post, parsed by the real API code."""
    media = await pixiv_api.get_pixiv_media(load_illust(illust_id))
    return sender_for(monkeypatch, tmp_path, media, illust=illust), media


async def collect(sender: pixiv_sender.PixivSender) -> list[MediaItem]:
    return [item async for item in sender.get_media_generator()]


# ---------------------------------------------------------------------------
# API: deleted / invisible artwork
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_deleted_or_invisible_artwork_returns_none(monkeypatch):
    requested_ids = patch_pixiv_api(monkeypatch, DELETED_ID)

    assert await pixiv_api.get_pixiv_info(DELETED_ID) is None
    assert await pixiv_api.get_pixiv_links(DELETED_ID) is None
    assert requested_ids == [DELETED_ID, DELETED_ID]


# ---------------------------------------------------------------------------
# API: single & multiple image posts
# ---------------------------------------------------------------------------


@pytest.mark.anyio
@pytest.mark.parametrize("illust_id", SINGLE_IDS)
async def test_single_image_fixture(illust_id):
    illust = load_illust(illust_id)
    result = await pixiv_api.get_pixiv_media(illust)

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
    result = await pixiv_api.get_pixiv_media(illust)

    assert isinstance(result, PixivMedia)
    assert result.id == illust_id
    assert len(result.content) == illust.page_count
    assert len(result.content) == len(illust.meta_pages)

    pages = illust.meta_pages
    assert [item.id for item in result.content] == [
        url_stem(page.image_urls.original) for page in pages
    ]
    assert [item.original for item in result.content] == [
        page.image_urls.original for page in pages
    ]
    assert [item.thumb for item in result.content] == [
        page.image_urls.large for page in pages
    ]


@pytest.mark.anyio
@pytest.mark.parametrize(
    "illust_id, expected_pages",
    [(LARGE_ID, 20), (SMALL_ID, 5)],
    ids=["large-20", "small-5"],
)
async def test_fixture_page_counts(illust_id, expected_pages):
    # Guards the fixtures themselves: if the recorded data is not what the
    # sender tests assume, fail here first with an obvious reason.
    media = await pixiv_api.get_pixiv_media(load_illust(illust_id))
    assert len(media.content) == expected_pages


@pytest.mark.anyio
async def test_get_sizes_fetches_original_and_thumb_sizes(monkeypatch):
    illust = load_illust(MULTI_IDS[0])
    mock_size = AsyncMock(return_value=2048)
    monkeypatch.setattr(pixiv_api, "get_content_size", mock_size)

    result = await pixiv_api.get_pixiv_media(illust, get_sizes=True)

    assert mock_size.await_count == len(illust.meta_pages) * 2
    assert all(
        item.original_size == 2048 and item.thumb_size == 2048 for item in result.content
    )


# ---------------------------------------------------------------------------
# API: hashed artwork filenames (potential breaking change)
# ---------------------------------------------------------------------------


@pytest.mark.anyio
@pytest.mark.parametrize("illust_id", HASHED_IDS)
async def test_hashed_single_image_naming_preserves_revision(illust_id):
    illust = load_illust(illust_id)
    orig_url = illust.meta_single_page.original_image_url
    expected_stem = url_stem(orig_url)

    assert f"{illust_id}-" in expected_stem
    assert expected_stem.endswith("_p0")

    result = await pixiv_api.get_pixiv_media(illust)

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
    match = pixiv_api.LINKS["pixiv"]["file"].search(url)

    assert match is not None
    assert match.group("id") == expected_id
    assert match.group("illust") == expected_illust
    assert match.group("format") == expected_format


# ---------------------------------------------------------------------------
# API: ugoira animations
# ---------------------------------------------------------------------------


@pytest.mark.anyio
@pytest.mark.parametrize("illust_id", UGOIRA_IDS)
async def test_ugoira_fixture_with_recorded_response(monkeypatch, illust_id):
    raw = load_fixture(illust_id)
    illust = to_namespace(raw["illust"])
    ugoira_body = raw["ugoira_response"]["text"].encode("utf-8")
    expected_mp4 = msgspec.json.decode(ugoira_body)["data"][0]["preview"]["mp4"]

    async def _make_request(*args, **kwargs):
        return httpx.Response(200, content=ugoira_body)

    monkeypatch.setattr(pixiv_api, "make_request", _make_request)

    result = await pixiv_api.get_pixiv_media(illust)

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
@pytest.mark.parametrize(
    "response",
    [
        None,
        httpx.Response(200, content=b'{"ok": false}'),
        httpx.Response(200, content=b"<html>not json</html>"),
    ],
    ids=["no-response", "ok-false", "invalid-json"],
)
async def test_ugoira_queue_failure_returns_none(monkeypatch, response):
    monkeypatch.setattr(pixiv_api, "make_request", AsyncMock(return_value=response))

    assert await pixiv_api.get_pixiv_media(load_illust(UGOIRA_IDS[0])) is None


@pytest.mark.anyio
async def test_ugoira_queue_request_shape(monkeypatch):
    illust_id = UGOIRA_IDS[0]
    raw = load_fixture(illust_id)
    mock = AsyncMock(
        return_value=httpx.Response(200, content=raw["ugoira_response"]["text"].encode())
    )
    monkeypatch.setattr(pixiv_api, "make_request", mock)

    await pixiv_api.get_pixiv_media(to_namespace(raw["illust"]))

    args, kwargs = mock.call_args
    assert args[0] == "https://ugoira.com/api/illusts/queue"
    assert msgspec.json.decode(kwargs["data"]) == {"text": str(illust_id)}
    assert kwargs["referer"] == "https://ugoira.com/"


@pytest.mark.anyio
async def test_sender_ugoira_uses_ugoira_headers(monkeypatch, tmp_path):
    sender = sender_for(monkeypatch, tmp_path, make_pixiv_media(1, illust_type="ugoira"))
    sender.prepare_thumbnail = AsyncMock(return_value=None)
    monkeypatch.setattr(
        pixiv_sender, "get_video_info", AsyncMock(return_value=(711, 400, 3.5))
    )

    await collect(sender)

    headers = sender.download_helper.await_args.args[1]
    assert headers["Referer"] == "https://t-hk.ugoira.com/"
    assert headers["Range"] == "bytes=0-"


# ---------------------------------------------------------------------------
# sender: basics
# ---------------------------------------------------------------------------


@pytest.mark.anyio
@pytest.mark.parametrize("px_orig", [False, True])
async def test_sender_respects_px_orig_flag(monkeypatch, tmp_path, px_orig):
    sender = sender_for(monkeypatch, tmp_path, make_pixiv_media(1), px_orig=px_orig)

    yielded = await collect(sender)

    assert len(yielded) == 1
    expected_orig = yielded[0].path if px_orig else None
    assert yielded[0].orig_path == expected_orig


@pytest.mark.anyio
async def test_sender_ugoira_yields_video(monkeypatch, tmp_path):
    thumb_file = tmp_path / "thumb.jpg"
    thumb_file.write_bytes(b"thumb")

    sender = sender_for(monkeypatch, tmp_path, make_pixiv_media(1, illust_type="ugoira"))
    sender.prepare_thumbnail = AsyncMock(return_value=thumb_file)
    monkeypatch.setattr(
        pixiv_sender,
        "get_video_info",
        AsyncMock(return_value=(711, 400, 3.5)),
    )

    yielded = await collect(sender)

    assert len(yielded) == 1
    item = yielded[0]
    assert isinstance(item, MediaItem)
    assert item.type == "video"
    assert item.thumb_path == thumb_file
    assert (item.width, item.height, item.duration) == (711, 400, 3.5)


@pytest.mark.anyio
async def test_sender_raises_when_artwork_missing(monkeypatch, tmp_path):
    sender = sender_for(monkeypatch, tmp_path, None)

    with pytest.raises(SenderError):
        await collect(sender)


@pytest.mark.anyio
async def test_sender_raises_when_download_fails(monkeypatch, tmp_path):
    sender = sender_for(monkeypatch, tmp_path, make_pixiv_media(1))
    sender.download_helper = AsyncMock(return_value=(None, None))

    with pytest.raises(SenderError):
        await collect(sender)


# ---------------------------------------------------------------------------
# sender: parser
# ---------------------------------------------------------------------------


@pytest.mark.anyio
@pytest.mark.parametrize(
    "count, expected_status",
    [
        (1, PixivParse.SUCCESS),
        (5, PixivParse.SUCCESS),
        (MAX_FILES, PixivParse.SUCCESS),
        (MAX_FILES + 1, PixivParse.NO_INFO),
        (20, PixivParse.NO_INFO),
    ],
)
async def test_pixiv_parse_without_selection(count, expected_status):
    status, ids = await pixiv_sender.pixiv_parse(None, count)

    assert status == expected_status
    if expected_status == PixivParse.SUCCESS:
        assert ids == tuple(range(1, count + 1))


# ---------------------------------------------------------------------------
# sender: more than 10 images (synthetic media, real pixiv_parse)
# ---------------------------------------------------------------------------


@pytest.mark.anyio
@pytest.mark.parametrize("count", [1, 5, MAX_FILES])
async def test_sender_yields_all_items_up_to_ten(monkeypatch, tmp_path, count):
    sender = sender_for(monkeypatch, tmp_path, make_pixiv_media(count))

    yielded = await collect(sender)

    assert len(yielded) == count
    assert all(isinstance(item, MediaItem) and item.type == "photo" for item in yielded)
    assert [item.path.name for item in yielded] == [f"100_p{i}.png" for i in range(count)]


@pytest.mark.anyio
@pytest.mark.parametrize("count", [MAX_FILES + 1, 12, 20])
async def test_sender_rejects_over_ten_without_selection(monkeypatch, tmp_path, count):
    sender = sender_for(monkeypatch, tmp_path, make_pixiv_media(count))

    with pytest.raises(SenderError):
        await collect(sender)

    sender.download_helper.assert_not_awaited()


@pytest.mark.anyio
async def test_sender_allows_explicit_selection_over_ten(monkeypatch, tmp_path):
    sender = sender_for(monkeypatch, tmp_path, make_pixiv_media(12), illust="2,11")

    yielded = await collect(sender)

    assert [item.path.name for item in yielded] == ["100_p1.png", "100_p10.png"]


# ---------------------------------------------------------------------------
# sender: more than 10 images (real recorded posts)
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_post_with_20_images_warns_and_sends_nothing(monkeypatch, tmp_path):
    sender, media = await sender_from_fixture(monkeypatch, tmp_path, LARGE_ID)
    assert len(media.content) > MAX_FILES

    sent = []
    with pytest.raises(SenderError) as exc_info:
        async for item in sender.get_media_generator():
            sent.append(item)

    assert sent == []
    sender.download_helper.assert_not_awaited()
    # the warning tells the user the valid range
    assert f"[1-{len(media.content)}]" in exc_info.value.message


@pytest.mark.anyio
async def test_post_with_5_images_has_no_warning(monkeypatch, tmp_path):
    sender, media = await sender_from_fixture(monkeypatch, tmp_path, SMALL_ID)
    assert len(media.content) <= MAX_FILES

    # a SenderError would propagate and fail the test
    yielded = await collect(sender)

    assert len(yielded) == len(media.content)
    assert all(item.type == "photo" for item in yielded)
    assert sender.download_helper.await_count == len(media.content)


@pytest.mark.anyio
async def test_post_with_20_images_allows_explicit_selection(monkeypatch, tmp_path):
    sender, media = await sender_from_fixture(
        monkeypatch, tmp_path, LARGE_ID, illust="1,20"
    )

    yielded = await collect(sender)

    assert [item.path.name for item in yielded] == [
        url_filename(media.content[0].original),
        url_filename(media.content[19].original),
    ]


# ---------------------------------------------------------------------------
# live tests (opt-in, need the `live_pixiv_ids` fixture from conftest)
# ---------------------------------------------------------------------------


@pytest.mark.anyio
@pytest.mark.live
async def test_live_custom_ids_fetch_media(live_pixiv_ids):
    for illust_id in live_pixiv_ids:
        result = await pixiv_api.get_pixiv_links(illust_id)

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
        illust = await pixiv_api.get_pixiv_info(illust_id)
        if illust is None:
            pytest.skip(f"Artwork {illust_id} is unavailable.")

        media = await pixiv_api.get_pixiv_media(illust, get_sizes=True)

        assert len(media.content) >= 1
        for item in media.content:
            assert item.original_size > 0
            assert item.thumb_size > 0
