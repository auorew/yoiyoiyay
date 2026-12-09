"""Offline tests for twitter backends: parsing, t.co link expansion, and media handling.

Every backend can be fed with a raw response recorded by run_manual_twitter.py
(see twitter_fixtures/), so no network is needed.
"""

import datetime
import json

from pathlib import Path
from unittest.mock import AsyncMock

import httpx
import pytest
import structlog

from yoiyoi.services.namedtuples import TweetContent, TweetMedia
from yoiyoi.services.twitter import api

FIXTURES = Path(__file__).parent / "twitter_fixtures"
TWEET_ID = 2052384152918589462
QUOTE_ID = 2051272798413443439
AUTHOR_ID = 1458622202065334272

# t.co links as they appear in the raw text of the tweet
TCO_QUOTE = "https://t.co/HjiHR9m0Qb"
TCO_MEDIA = "https://t.co/h95PqknhWx"
QUOTE_LINK = "https://x.com/shirakami_rui/status/2051272798413443439?s=20"

# what the user should finally see, whatever backend was used:
# no t.co, no media link, and twitter.com instead of x.com
EXPECTED_TEXT = (
    "のあちゃん  \n#963art\n\n"
    "https://twitter.com/shirakami_rui/status/2051272798413443439"
)

PHOTO = "HHuIgb5b0AAhSvn"
BEST_LINKS = tuple(
    f"https://pbs.twimg.com/media/{PHOTO}?format=jpg&name={size}"
    for size in ("orig", "4096x4096", "large", "medium", "small")
)


def load_raw(name: str, tweet_id: int = TWEET_ID):
    """
    Returns the body of the first recorded request
    from either flat or per-tweet fixture dumps.
    """
    per_tweet_path = FIXTURES / str(tweet_id) / f"{name}.raw.json"
    flat_path = FIXTURES / f"{name}.raw.json"
    target = per_tweet_path if per_tweet_path.exists() else flat_path
    return json.loads(target.read_text("utf-8"))[0]["body"]


def fake_request(body, *, status_code: int = 200):
    async def _make_request(url, *args, **kwargs):
        content = body if isinstance(body, (bytes, str)) else json.dumps(body)
        if isinstance(content, str):
            content = content.encode("utf-8")
        return httpx.Response(status_code, content=content)

    return _make_request


def make_tweet(
    text: str,
    links: list[api.TextLink] | None = None,
    quote: api.Tweet | None = None,
    *,
    tweet_id: int = 1,
    url: str = "https://twitter.com/u/status/1",
    media: list[api.Photo | api.Video | api.Gif] | None = None,
) -> api.Tweet:
    return api.Tweet(
        url=url,
        date=datetime.datetime(2026, 1, 1, tzinfo=datetime.timezone.utc),
        rawContent=text,
        renderedContent=text,
        id=tweet_id,
        user=api.User(username="u", id=1),
        replyCount=0,
        retweetCount=0,
        likeCount=0,
        quoteCount=0,
        conversationId=tweet_id,
        lang="en",
        links=links,
        media=media,
        quotedTweet=quote,
    )


def links_of(tweet: api.Tweet):
    return [(link.tcourl, link.url, link.media) for link in tweet.links or []]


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
    for item in raw:
        if (
            isinstance(item, (list, tuple))
            and len(item) >= 2
            and isinstance(item[1], dict)
        ):
            if "date" in item[1]:
                item[1]["date"] = datetime.datetime(2026, 5, 7, 13, 44, 48)
        elif isinstance(item, dict) and isinstance(item.get("legacy"), dict):
            item["legacy"]["created_at"] = "Thu May 07 13:44:48 +0000 2026"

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
    quote = make_tweet("quoted", tweet_id=777, url="https://twitter.com/q/status/777")
    tweet = make_tweet("my comment", quote=quote)
    assert api.expand_text_links(tweet) == (
        "my comment\n\nhttps://twitter.com/q/status/777"
    )


def test_quote_link_is_not_duplicated():
    quote = make_tweet("quoted", tweet_id=777, url="https://twitter.com/q/status/777")
    tweet = make_tweet(
        "see https://t.co/q",
        links=[
            api.TextLink(
                "x.com/q/…", "https://x.com/q/status/777", "https://t.co/q", (4, 18)
            )
        ],
        quote=quote,
    )
    assert api.expand_text_links(tweet) == "see https://twitter.com/q/status/777"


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
# tracking garbage & quote links
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "url, expected",
    [
        # tweets lose the whole query
        (
            "https://twitter.com/nyamofe/status/2117889753949548732?a=3mzmGbS5mewshii-VOk&s=20",
            "https://twitter.com/nyamofe/status/2117889753949548732",
        ),
        (
            "https://twitter.com/u/status/1?s=46&t=7i5bhWOZjW_c7kASbGVuxg",
            "https://twitter.com/u/status/1",
        ),
        ("https://x.com/u/status/1?s=20", "https://x.com/u/status/1"),
        ("https://twitter.com/i/status/1?s=20", "https://twitter.com/i/status/1"),
        ("https://twitter.com/i/web/status/1?s=20", "https://twitter.com/i/web/status/1"),
        # the path stays
        (
            "https://twitter.com/u/status/1/photo/1?s=20",
            "https://twitter.com/u/status/1/photo/1",
        ),
        ("https://twitter.com/u/status/1/", "https://twitter.com/u/status/1/"),
        # youtube loses only "si"
        (
            "https://youtu.be/rKQptWhAvO0?si=mO8AtdvbmK941IsI",
            "https://youtu.be/rKQptWhAvO0",
        ),
        (
            "https://youtu.be/rKQptWhAvO0?si=mO8AtdvbmK941IsI&t=90",
            "https://youtu.be/rKQptWhAvO0?t=90",
        ),
        (
            "https://youtu.be/rKQptWhAvO0?t=90&si=abc",
            "https://youtu.be/rKQptWhAvO0?t=90",
        ),
        (
            "https://www.youtube.com/watch?v=rKQptWhAvO0&si=abc&t=1m30s",
            "https://www.youtube.com/watch?v=rKQptWhAvO0&t=1m30s",
        ),
        (
            "https://youtube.com/watch?si=abc&v=rKQptWhAvO0",
            "https://youtube.com/watch?v=rKQptWhAvO0",
        ),
        (
            "https://m.youtube.com/watch?v=a&list=b",
            "https://m.youtube.com/watch?v=a&list=b",
        ),
        ("https://youtu.be/a#fragment", "https://youtu.be/a#fragment"),
        # a key that only looks like "si" is not touched
        ("https://youtu.be/a?sig=1", "https://youtu.be/a?sig=1"),
    ],
)
def test_clean_url(url, expected):
    assert api.clean_url(url) == expected


@pytest.mark.parametrize(
    "url",
    [
        "https://example.com/a?si=1&s=20",
        "https://example.com/status/1?s=20",
        "https://twitter.com/u?s=21",  # not a tweet
        "https://twitter.com/search?q=cats&src=typed_query",
        "https://notyoutube.com/watch?si=1",
        "https://youtube.com.evil.com/watch?si=1",
    ],
)
def test_clean_url_leaves_other_links_alone(url):
    assert api.clean_url(url) == url


def test_clean_text_urls_in_a_sentence():
    text = (
        "watch https://youtu.be/rKQptWhAvO0?si=abc&t=5. "
        "(https://twitter.com/u/status/1?s=20) "
        "and https://example.com/a?b=1!"
    )
    assert api.clean_text_urls(text) == (
        "watch https://youtu.be/rKQptWhAvO0?t=5. "
        "(https://twitter.com/u/status/1) "
        "and https://example.com/a?b=1!"
    )


def test_clean_text_urls_stops_at_japanese_text():
    text = "動画https://youtu.be/rKQptWhAvO0?si=abcです「https://twitter.com/u/status/1?s=20」"
    assert api.clean_text_urls(text) == (
        "動画https://youtu.be/rKQptWhAvO0です「https://twitter.com/u/status/1」"
    )


def test_clean_text_urls_keeps_balanced_parentheses():
    url = "https://example.com/wiki/Foo_(bar)"
    assert api.clean_text_urls(f"see {url}") == f"see {url}"


def test_quote_link_gets_proper_case_and_no_garbage():
    # the link in the text is what the author typed, the api knows the real name
    quote = make_tweet(
        "quoted",
        tweet_id=1736311046699413644,
        url="https://twitter.com/Haku_8b/status/1736311046699413644",
    )
    tweet = make_tweet(
        "https://t.co/q",
        links=[
            api.TextLink(
                None,
                "https://twitter.com/haku_8b/status/1736311046699413644?s=46&t=7i5bhWOZjW_c7kASbGVuxg",
                "https://t.co/q",
                (0, 14),
            )
        ],
        quote=quote,
    )
    assert api.expand_text_links(tweet) == (
        "https://twitter.com/Haku_8b/status/1736311046699413644"
    )


def test_quote_link_already_in_text_is_rebuilt_too():
    # gallery-dl gives the text with links already expanded
    quote = make_tweet("quoted", tweet_id=5, url="https://twitter.com/Haku_8b/status/5")
    tweet = make_tweet("look https://x.com/haku_8b/status/5?s=46&t=abc", quote=quote)
    assert api.expand_text_links(tweet) == "look https://twitter.com/Haku_8b/status/5"


def test_quote_link_without_known_author_is_only_cleaned():
    quote = make_tweet("", tweet_id=5, url="https://twitter.com/i/status/5")
    quote.user = None
    tweet = make_tweet("look https://x.com/haku_8b/status/5?s=46", quote=quote)
    assert api.expand_text_links(tweet) == "look https://twitter.com/haku_8b/status/5"


def test_other_tweet_links_are_cleaned_but_not_rebuilt():
    quote = make_tweet("q", tweet_id=5, url="https://twitter.com/Quoted/status/5")
    tweet = make_tweet("see https://twitter.com/other/status/6?s=20", quote=quote)
    assert api.expand_text_links(tweet) == (
        "see https://twitter.com/other/status/6\n\nhttps://twitter.com/Quoted/status/5"
    )


def test_link_to_quote_photo_keeps_its_path():
    quote = make_tweet("q", tweet_id=555, url="https://twitter.com/Quoted/status/555")
    tweet = make_tweet("https://twitter.com/quoted/status/555/photo/1?s=20", quote=quote)
    # the id is in the text, so the quote is not appended again
    assert api.expand_text_links(tweet) == "https://twitter.com/quoted/status/555/photo/1"


def test_expanded_youtube_link_has_no_tracking():
    tweet = make_tweet(
        "music https://t.co/yt",
        links=[
            api.TextLink(
                None,
                "https://youtu.be/rKQptWhAvO0?si=mO8AtdvbmK941IsI&t=42",
                "https://t.co/yt",
                (6, 21),
            )
        ],
    )
    assert api.expand_text_links(tweet) == "music https://youtu.be/rKQptWhAvO0?t=42"


# ---------------------------------------------------------------------------
# x.com -> twitter.com
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "text, expected",
    [
        ("https://x.com/u/status/1", "https://twitter.com/u/status/1"),
        ("https://www.x.com/u", "https://twitter.com/u"),
        ("https://mobile.x.com/u", "https://twitter.com/u"),
        ("http://x.com/u", "http://twitter.com/u"),
        ("HTTPS://X.COM/u", "HTTPS://twitter.com/u"),
        ("https://x.com", "https://twitter.com"),
        ("https://x.com?s=20", "https://twitter.com?s=20"),
        ("(https://x.com/u)", "(https://twitter.com/u)"),
        ("see https://x.com.", "see https://twitter.com."),
        (
            "a https://x.com/a b https://x.com/b",
            "a https://twitter.com/a b https://twitter.com/b",
        ),
    ],
)
def test_xcom_is_replaced(text, expected):
    assert api.normalize_twitter_links(text) == expected


@pytest.mark.parametrize(
    "text",
    [
        "https://twitter.com/u/status/1",
        "https://box.com/a",
        "https://netflix.com/a",
        "https://x.company.com/a",
        "https://x.com.evil.com/a",
        "https://x.com-evil.com/a",
        "https://pic.x.com/abc",
        "https://foo.x.com/a",
        "x.com/foo",
        "a mention of x.com in text",
    ],
)
def test_other_links_are_left_untouched(text):
    assert api.normalize_twitter_links(text) == text


def test_expanded_xcom_link_becomes_twitter_com():
    tweet = make_tweet(
        "look https://t.co/aaa",
        links=[
            api.TextLink(
                "x.com/u/…", "https://x.com/u/status/5", "https://t.co/aaa", (5, 21)
            )
        ],
    )
    assert api.expand_text_links(tweet) == "look https://twitter.com/u/status/5"


def test_xcom_already_in_text_becomes_twitter_com():
    # gallery-dl gives the text with links already expanded
    tweet = make_tweet("look https://x.com/u/status/5 and https://www.x.com/v")
    assert api.expand_text_links(tweet) == (
        "look https://twitter.com/u/status/5 and https://twitter.com/v"
    )


def test_link_data_is_kept_as_the_backend_gave_it():
    # only the final text is normalized, parsed links stay faithful to the api
    tweet = make_tweet(
        "https://t.co/aaa",
        links=[api.TextLink(None, "https://x.com/u", "https://t.co/aaa", (0, 16))],
    )
    api.expand_text_links(tweet)
    assert tweet.links[0].url == "https://x.com/u"


# ---------------------------------------------------------------------------
# photo quality, media processing & fallback chain
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "url, photo_id, photo_format",
    [
        # as twimg gives it
        (f"https://pbs.twimg.com/media/{PHOTO}.jpg", PHOTO, "jpg"),
        # as fixtweet gives it
        (f"https://pbs.twimg.com/media/{PHOTO}.jpg?name=orig", PHOTO, "jpg"),
        # as gallery-dl gives it
        (f"https://pbs.twimg.com/media/{PHOTO}?format=jpg&name=orig", PHOTO, "jpg"),
        # as twitter web gives it for png
        (
            "https://pbs.twimg.com/media/HYidevfbsAAOTU8?format=png&name=4096x4096",
            "HYidevfbsAAOTU8",
            "png",
        ),
        # a small size must not lower the quality
        (f"https://pbs.twimg.com/media/{PHOTO}?format=webp&name=small", PHOTO, "webp"),
        # legacy size suffix
        (f"https://pbs.twimg.com/media/{PHOTO}.jpg:large", PHOTO, "jpg"),
    ],
)
def test_photo_links_best_quality_for_every_url_form(url, photo_id, photo_format):
    links = api.photo_links(url)
    base = f"https://pbs.twimg.com/media/{photo_id}?format={photo_format}"
    assert links[0] == f"{base}&name=orig"
    assert links[1] == f"{base}&name=4096x4096"
    # same photo, same format, only the size differs
    assert all(link.startswith(base) for link in links)
    assert len(links) == len(api.QUALITY)


@pytest.mark.parametrize(
    "url",
    [
        "https://example.com/photo.jpg",
        "https://pbs.twimg.com/profile_images/1/avatar_200x200.jpg",
        "https://pbs.twimg.com/media/",
        f"https://pbs.twimg.com/media/{PHOTO}",  # no format at all
    ],
)
def test_photo_links_rejects_garbage(url):
    assert api.photo_links(url) is None


def test_photo_links_exact():
    assert api.photo_links(f"https://pbs.twimg.com/media/{PHOTO}.jpg") == BEST_LINKS


@pytest.mark.anyio
@pytest.mark.parametrize("backend", ["fixtweet", "twimg", "graphql"])
async def test_every_backend_downloads_the_best_quality(backend, request, monkeypatch):
    monkeypatch.setattr(api, "get_content_size", AsyncMock(return_value=0))
    get_tweet = request.getfixturevalue(backend)
    tweet = await get_tweet(TWEET_ID)

    content = await api.process_twitter_medium(tweet.media[0])
    assert isinstance(content, TweetContent)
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


@pytest.mark.anyio
async def test_process_tweet_produces_tweet_media(twimg, monkeypatch):
    monkeypatch.setattr(api, "get_content_size", AsyncMock(return_value=1234))
    tweet = await twimg(TWEET_ID)
    result = await api.process_tweet(tweet)
    assert isinstance(result, TweetMedia)
    assert result.id == TWEET_ID
    assert result.desc == EXPECTED_TEXT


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
