"""Offline tests for twitter backends: parsing and t.co link expansion.

Every backend is fed with a raw response recorded by run_manual_twitter.py
(see twitter_fixtures/), so no network is needed.
"""

import datetime
import json

from pathlib import Path
from unittest.mock import AsyncMock

import httpx
import pytest
import structlog

from yoiyoi.services.twitter import api

FIXTURES = Path(__file__).parent / "twitter_fixtures"
TWEET_ID = 2052384152918589462
QUOTE_ID = 2051272798413443439
AUTHOR_ID = 1458622202065334272

# t.co links as they appear in the raw text of the tweet
TCO_QUOTE = "https://t.co/HjiHR9m0Qb"
TCO_MEDIA = "https://t.co/h95PqknhWx"
QUOTE_LINK = "https://x.com/shirakami_rui/status/2051272798413443439?s=20"

# what the user should finally see, whatever backend was used
EXPECTED_TEXT = f"のあちゃん  \n#963art\n\n{QUOTE_LINK}"


def load_raw(name: str):
    """Returns the body of the first recorded request."""
    return json.loads((FIXTURES / f"{name}.raw.json").read_text("utf-8"))[0]["body"]


def fake_request(body):
    async def _make_request(url, *args, **kwargs):
        return httpx.Response(200, content=json.dumps(body).encode())

    return _make_request


@pytest.fixture
def fixtweet(monkeypatch):
    monkeypatch.setattr(api, "make_request", fake_request(load_raw("fixtweet")))
    return api.get_from_fixtweet_api


@pytest.fixture
def twimg(monkeypatch):
    monkeypatch.setattr(api, "make_request", fake_request(load_raw("twimg")))
    return api.get_from_twimg_api


@pytest.fixture
def graphql(monkeypatch):
    async def _graphql(tweet_id):
        return load_raw("graphql")

    monkeypatch.setattr(api, "get_info_from_twitter_graphql", _graphql)
    return api.get_from_twitter_api


def links_of(tweet: api.Tweet):
    return [(link.tcourl, link.url, link.media) for link in tweet.links or []]


# ---------------------------------------------------------------------------
# fixtweet
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_fixtweet_links(fixtweet):
    tweet = await fixtweet(TWEET_ID)
    assert links_of(tweet) == [
        (TCO_QUOTE, QUOTE_LINK, False),
        (
            TCO_MEDIA,
            "https://x.com/shirakami_rui/status/2052384152918589462/photo/1",
            True,
        ),
    ]


@pytest.mark.anyio
async def test_fixtweet_quote_is_parsed_correctly(fixtweet):
    tweet = await fixtweet(TWEET_ID)
    quote = tweet.quotedTweet
    assert quote is not None
    assert quote.id == QUOTE_ID
    # fixtweet has "id", not "id_str": it used to be parsed as 0
    assert quote.user.id == AUTHOR_ID
    assert quote.user.username == "shirakami_rui"
    # it used to be set to the User object
    assert quote.conversationId == QUOTE_ID
    assert quote.date.tzinfo is not None


@pytest.mark.anyio
async def test_fixtweet_basic_fields(fixtweet):
    tweet = await fixtweet(TWEET_ID)
    assert tweet.id == TWEET_ID
    assert isinstance(tweet.id, int)
    assert tweet.user.id == AUTHOR_ID
    assert (tweet.likeCount, tweet.retweetCount) == (2164, 136)
    assert [type(m) for m in tweet.media] == [api.Photo]


# ---------------------------------------------------------------------------
# twimg
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_twimg_links_include_urls_and_media(twimg):
    tweet = await twimg(TWEET_ID)
    # "entities.urls" used to be ignored, so the quote t.co was never expanded
    assert links_of(tweet) == [
        (TCO_QUOTE, QUOTE_LINK, False),
        (
            TCO_MEDIA,
            "https://x.com/shirakami_rui/status/2052384152918589462/photo/1",
            True,
        ),
    ]


@pytest.mark.anyio
async def test_twimg_ids_are_ints(twimg):
    tweet = await twimg(TWEET_ID)
    assert tweet.id == TWEET_ID
    assert tweet.quotedTweet.id == QUOTE_ID
    assert tweet.user.id == AUTHOR_ID
    assert tweet.likeCount == 2164


# ---------------------------------------------------------------------------
# graphql (gallery-dl)
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_graphql_text_is_already_expanded(graphql):
    tweet = await graphql(TWEET_ID)
    assert "t.co" not in tweet.rawContent
    assert tweet.links is None


@pytest.mark.anyio
async def test_graphql_photo_url_is_kept_as_is(graphql):
    tweet = await graphql(TWEET_ID)
    assert tweet.media[0].fullUrl == (
        "https://pbs.twimg.com/media/HHuIgb5b0AAhSvn?format=jpg&name=orig"
    )


@pytest.mark.anyio
async def test_graphql_date_and_quote(graphql):
    tweet = await graphql(TWEET_ID)
    assert tweet.date == datetime.datetime(
        2026, 5, 7, 13, 44, 48, tzinfo=datetime.timezone.utc
    )
    assert tweet.quotedTweet.id == QUOTE_ID


@pytest.mark.anyio
async def test_graphql_accepts_datetime_objects(monkeypatch):
    # gallery-dl returns real datetime objects, the json dump has strings
    raw = load_raw("graphql")
    raw[0][1]["date"] = datetime.datetime(2026, 5, 7, 13, 44, 48)

    async def _graphql(tweet_id):
        return raw

    monkeypatch.setattr(api, "get_info_from_twitter_graphql", _graphql)
    tweet = await api.get_from_twitter_api(TWEET_ID)
    assert tweet.date.tzinfo is not None


# ---------------------------------------------------------------------------
# text expansion (what the user finally sees)
# ---------------------------------------------------------------------------


@pytest.mark.anyio
@pytest.mark.parametrize("backend", ["fixtweet", "twimg", "graphql"])
async def test_every_backend_gives_the_same_text(backend, request):
    get_tweet = request.getfixturevalue(backend)
    tweet = await get_tweet(TWEET_ID)
    text = api.expand_text_links(tweet)
    assert text == EXPECTED_TEXT
    assert not api.TCO_RE.search(text)


def make_tweet(text, links=None, quote=None) -> api.Tweet:
    return api.Tweet(
        url="https://twitter.com/u/status/1",
        date=datetime.datetime(2026, 1, 1, tzinfo=datetime.timezone.utc),
        rawContent=text,
        renderedContent=text,
        id=1,
        user=api.User(username="u", id=1),
        replyCount=0,
        retweetCount=0,
        likeCount=0,
        quoteCount=0,
        conversationId=1,
        lang="en",
        links=links,
        quotedTweet=quote,
    )


def test_expand_regular_link():
    tweet = make_tweet(
        "look https://t.co/aaa and https://t.co/bbb",
        links=[
            api.TextLink("a.com", "https://a.com/x", "https://t.co/aaa", (5, 21)),
            api.TextLink("b.com", "https://b.com/y", "https://t.co/bbb", (26, 42)),
        ],
    )
    assert api.expand_text_links(tweet) == "look https://a.com/x and https://b.com/y"


def test_media_link_is_removed():
    tweet = make_tweet(
        "caption https://t.co/pic",
        links=[
            api.TextLink(
                "pic.x.com/pic",
                "https://x.com/u/status/1/photo/1",
                "https://t.co/pic",
                (8, 24),
                media=True,
            )
        ],
    )
    assert api.expand_text_links(tweet) == "caption"


def test_quote_link_is_appended_when_missing():
    quote = make_tweet("quoted")
    quote.id = 777
    quote.url = "https://twitter.com/q/status/777"
    tweet = make_tweet("my comment", quote=quote)
    assert api.expand_text_links(tweet) == (
        "my comment\n\nhttps://twitter.com/q/status/777"
    )


def test_quote_link_is_not_duplicated():
    quote = make_tweet("quoted")
    quote.id = 777
    quote.url = "https://twitter.com/q/status/777"
    tweet = make_tweet(
        "see https://t.co/q",
        links=[
            api.TextLink(
                "x.com/q/…", "https://x.com/q/status/777", "https://t.co/q", (4, 18)
            )
        ],
        quote=quote,
    )
    assert api.expand_text_links(tweet) == "see https://x.com/q/status/777"


def test_link_without_tcourl_is_ignored():
    tweet = make_tweet(
        "plain text",
        links=[api.TextLink("a", "https://a.com", None, (0, 0))],
    )
    assert api.expand_text_links(tweet) == "plain text"


def test_unknown_tco_is_left_untouched_and_reported():
    tweet = make_tweet("hi https://t.co/zzz")
    text = api.expand_text_links(tweet)
    assert api.TCO_RE.findall(text) == ["https://t.co/zzz"]


# ---------------------------------------------------------------------------
# fallback chain
# ---------------------------------------------------------------------------


@pytest.mark.anyio
async def test_crashing_backend_falls_back_to_the_next(monkeypatch):
    async def broken(tweet_id):
        raise KeyError("boom")

    monkeypatch.setattr(api, "get_from_twimg_api", broken)
    monkeypatch.setattr(api, "make_request", fake_request(load_raw("fixtweet")))

    data = await api.get_twitter_links(TWEET_ID, json=True)
    assert data["id"] == TWEET_ID
    assert data["links"][0]["tcourl"] == TCO_QUOTE


# ---------------------------------------------------------------------------
# photo quality
# ---------------------------------------------------------------------------

PHOTO = "HHuIgb5b0AAhSvn"
BEST_LINKS = tuple(
    f"https://pbs.twimg.com/media/{PHOTO}?format=jpg&name={size}"
    for size in ("orig", "4096x4096", "large", "medium", "small")
)


@pytest.mark.parametrize(
    "url, expected",
    [
        # as twimg gives it
        (f"https://pbs.twimg.com/media/{PHOTO}.jpg", (PHOTO, "jpg")),
        # as fixtweet gives it
        (f"https://pbs.twimg.com/media/{PHOTO}.jpg?name=orig", (PHOTO, "jpg")),
        # as gallery-dl gives it
        (f"https://pbs.twimg.com/media/{PHOTO}?format=jpg&name=orig", (PHOTO, "jpg")),
        # as twitter web gives it for png
        (
            "https://pbs.twimg.com/media/HYidevfbsAAOTU8?format=png&name=4096x4096",
            ("HYidevfbsAAOTU8", "png"),
        ),
        # legacy size suffix
        (f"https://pbs.twimg.com/media/{PHOTO}.jpg:large", (PHOTO, "jpg")),
        # jpeg is the same as jpg, twitter calls it jpg
        (f"https://pbs.twimg.com/media/{PHOTO}.jpeg", (PHOTO, "jpg")),
        (f"https://pbs.twimg.com/media/{PHOTO}?format=webp&name=small", (PHOTO, "webp")),
    ],
)
def test_parse_photo_url(url, expected):
    photo = api.parse_photo_url(url)
    assert (photo.name, photo.format) == expected


@pytest.mark.parametrize(
    "url",
    [
        "https://example.com/photo.jpg",
        "https://pbs.twimg.com/profile_images/1/avatar.jpg",
        "https://pbs.twimg.com/media/",
        f"https://pbs.twimg.com/media/{PHOTO}",  # no format at all
    ],
)
def test_parse_photo_url_rejects_garbage(url):
    assert api.parse_photo_url(url) is None


def test_photo_links_best_quality_first():
    links = api.photo_links(api.PhotoFile(PHOTO, "jpg"))
    assert links == BEST_LINKS
    assert links[0].endswith("&name=orig")


def test_photo_links_keep_original_format():
    # a png must stay a png, whatever size the source url had
    photo = api.parse_photo_url(
        "https://pbs.twimg.com/media/HYidevfbsAAOTU8?format=png&name=small"
    )
    links = api.photo_links(photo)
    assert links[0] == "https://pbs.twimg.com/media/HYidevfbsAAOTU8?format=png&name=orig"
    assert all("format=png" in link for link in links)


@pytest.mark.anyio
@pytest.mark.parametrize("backend", ["fixtweet", "twimg", "graphql"])
async def test_every_backend_downloads_the_best_quality(backend, request, monkeypatch):
    monkeypatch.setattr(api, "get_content_size", AsyncMock(return_value=0))
    get_tweet = request.getfixturevalue(backend)
    tweet = await get_tweet(TWEET_ID)

    content = await api.process_twitter_medium(tweet.media[0])
    assert content.type == "photo"
    # the sender downloads links[0]
    assert content.links == BEST_LINKS
    assert len(content.sizes) == len(content.links)


@pytest.mark.anyio
async def test_unparsable_photo_fails_loudly():
    medium = api.Photo(
        previewUrl="https://example.com/a.jpg", fullUrl="https://example.com/a.jpg"
    )
    assert await api.process_twitter_medium(medium) is None


# ---------------------------------------------------------------------------
# logging context
# ---------------------------------------------------------------------------


@pytest.fixture
def logs(monkeypatch):
    """Captures log events the way the app is expected to be configured."""
    events = []

    def capture(logger, method_name, event_dict):
        events.append(dict(event_dict))
        raise structlog.DropEvent

    structlog.reset_defaults()
    structlog.contextvars.clear_contextvars()
    structlog.configure(
        processors=[
            structlog.contextvars.merge_contextvars,
            structlog.processors.add_log_level,
            structlog.processors.format_exc_info,
            capture,
        ],
        logger_factory=structlog.PrintLoggerFactory(),
        cache_logger_on_first_use=False,
    )
    monkeypatch.setattr(api, "log", structlog.get_logger(api.__name__, service="twitter"))
    yield events
    structlog.reset_defaults()
    structlog.contextvars.clear_contextvars()


@pytest.mark.anyio
async def test_backend_logs_carry_api_and_tweet_id(twimg, logs):
    await twimg(TWEET_ID)
    assert logs
    # helpers don't bind anything themselves, the context does it
    assert {(e["api"], e["tweet_id"]) for e in logs} == {("twimg", TWEET_ID)}
    assert any(e["event"] == "Backend finished." and e["found"] for e in logs)


@pytest.mark.anyio
async def test_context_does_not_leak_after_backend(twimg, logs):
    await twimg(TWEET_ID)
    assert structlog.contextvars.get_contextvars() == {}


@pytest.mark.anyio
async def test_crash_is_logged_once_with_context_and_traceback(monkeypatch, logs):
    fixtweet_body = load_raw("fixtweet")

    async def request(url, *args, **kwargs):
        if "syndication" in url:
            raise RuntimeError("boom")
        return httpx.Response(200, content=json.dumps(fixtweet_body).encode())

    monkeypatch.setattr(api, "make_request", request)
    data = await api.get_twitter_links(TWEET_ID, json=True)
    assert data["id"] == TWEET_ID

    crashes = [e for e in logs if e["event"] == "Backend crashed."]
    assert len(crashes) == 1
    assert crashes[0]["api"] == "twimg"
    assert crashes[0]["tweet_id"] == TWEET_ID
    assert "RuntimeError: boom" in crashes[0]["exception"]
    # and the chain reports who finally answered
    assert any(e["event"] == "Got tweet." and e["api"] == "fixtweet" for e in logs)


@pytest.mark.anyio
async def test_failing_photo_log_says_which_medium(logs):
    bad = api.Photo(previewUrl="https://x.com/a.jpg", fullUrl="https://x.com/a.jpg")
    assert await api.get_twitter_media([bad]) is None
    event = next(e for e in logs if e["event"] == "Couldn't parse file.")
    assert event["medium"] == 1
    assert event["medium_kind"] == "Photo"
