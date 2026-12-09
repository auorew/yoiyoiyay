"""Twitter API

Logging notes
-------------
Context (`api`, `tweet_id`, `medium`) is bound with structlog contextvars, so
every log call made while a tweet is being processed carries it automatically.
This requires `structlog.contextvars.merge_contextvars` to be the first
processor in the structlog configuration of the application.
"""

import asyncio
import dataclasses
import datetime
import functools
import re
import time

from typing import Any, Optional
from urllib.parse import urlsplit, urlunsplit

# download from any network now
import gallery_dl

# parse json
import httpx
import msgspec

# structured logging
import structlog

# json-serializable dataclasses
from dataclasses_json import dataclass_json

# parse datetime
from dateutil.parser import parse

# bind logging context for the duration of a block
from structlog.contextvars import bound_contextvars

# escape markdown and get file name
from yoiyoi.bot.formatters import unescape_html

# request helpers
from yoiyoi.extra.request_helpers import get_fake_headers

# requests
from yoiyoi.extra.requests import get_content_size, make_request

# settings
from yoiyoi.extra.settings import bot_settings

# link types and other info
from yoiyoi.services.constants import LINKS

# TweetMedia & TweetContent namedtuples
from yoiyoi.services.namedtuples import TweetContent, TweetMedia

# get logger
log = structlog.get_logger(__name__, service="twitter")

# twitter image sizes, the best first: "orig" is the file exactly as it was
# uploaded, "4096x4096" is the biggest rendition twitter itself serves
QUALITY = ("orig", "4096x4096", "large", "medium", "small")

# twitter dictionary
TWI = LINKS["twitter"]

# twitter URL
TWITTER_LINK = "https://twitter.com"

# tweet URL
TWEET_URL = f"{TWITTER_LINK}/i/status"

# shortened twitter link
TCO_RE = re.compile(r"https?://t\.co/\w+")

# x.com link (also www. and mobile.), but not x.company.com or x.com.evil.com
XCOM_RE = re.compile(
    r"(?P<scheme>https?://)(?:(?:www|mobile)\.)?x\.com(?!\.?[\w-])",
    re.IGNORECASE,
)

# any url inside a text; ASCII only, so it stops at Japanese quotes/brackets
URL_RE = re.compile(r"https?://[A-Za-z0-9\-._~:/?#\[\]@!$&'()*+,;=%]+")

# punctuation that is much more likely to belong to the sentence than to a url
URL_TRAILING_PUNCTUATION = ".,;:!?'"

# hosts of twitter links (x.com ones are turned into twitter.com later)
TWITTER_HOSTS = frozenset(
    f"{prefix}{domain}"
    for prefix in ("", "www.", "mobile.")
    for domain in ("twitter.com", "x.com")
)

# /user/status/123, /i/status/123, /i/web/status/123 (+ /photo/1 and the like)
STATUS_PATH_RE = re.compile(
    r"^/(?:i/web|[^/]+)/status/(?P<id>\d+)(?P<rest>(?:/[^/]+)*)/?$"
)

# youtube hosts and the query keys that are only tracking
YOUTUBE_HOSTS = frozenset(
    {"youtu.be", "youtube.com", "www.youtube.com", "m.youtube.com", "music.youtube.com"}
)
YOUTUBE_TRACKING_KEYS = frozenset({"si"})

# fixtweet facets that never carry a link
FIXTWEET_SKIPPED_FACETS = frozenset({"mention", "hashtag", "inline_media", "italic"})


@dataclass_json
@dataclasses.dataclass
class TextLink:
    text: Optional[str]
    url: str
    tcourl: Optional[str]
    indices: tuple[int, int]
    # link to the tweet's own attachment (pic.x.com/...): it must be removed
    # from the text instead of being expanded
    media: bool = False


class Medium:
    pass


@dataclass_json
@dataclasses.dataclass
class Photo(Medium):
    previewUrl: str
    fullUrl: str
    kind: str = "Photo"
    altText: str = ""


@dataclass_json
@dataclasses.dataclass
class VideoVariant:
    url: str
    contentType: Optional[str]
    bitrate: Optional[int]


@dataclass_json
@dataclasses.dataclass
class Video(Medium):
    thumbnailUrl: Optional[str]
    variants: list[VideoVariant]
    kind: str = "Video"
    duration: Optional[float] = None
    views: Optional[int] = None
    altText: str = ""


@dataclass_json
@dataclasses.dataclass
class Gif(Medium):
    thumbnailUrl: str
    variants: list[VideoVariant]
    kind: str = "Gif"
    altText: str = ""


@dataclass_json
@dataclasses.dataclass
class User:
    username: str
    id: int
    displayname: Optional[str] = None

    @property
    def url(self):
        return f"https://twitter.com/{self.username}"

    def __str__(self):
        return self.url


@dataclass_json
@dataclasses.dataclass
class Tweet:
    url: str
    date: datetime.datetime
    rawContent: str
    renderedContent: str
    id: int
    user: Optional[User]
    replyCount: int
    retweetCount: int
    likeCount: int
    quoteCount: int
    conversationId: int
    lang: str
    links: Optional[list[TextLink]] = None
    media: Optional[list[Photo | Video | Gif]] = None
    quotedTweet: Optional["Tweet"] = None

    def __str__(self):
        return self.url


# set config
gallery_dl.config.set(
    ("extractor", "twitter"),
    "browser",
    "firefox:linux",
)
gallery_dl.config.set(
    ("extractor", "twitter"),
    "csrf",
    "cookies",
)
gallery_dl.config.set(
    ("extractor", "twitter"),
    "username",
    bot_settings.tw_user,
)
gallery_dl.config.set(
    ("extractor", "twitter"),
    "password",
    bot_settings.tw_pass,
)
gallery_dl.config.set(
    ("extractor", "twitter", "cookies"),
    "auth_token",
    bot_settings.tw_token,
)
gallery_dl.config.set(
    ("extractor", "twitter", "cookies"),
    "ct0",
    bot_settings.tw_cookie,
)


# ---------------------------------------------------------------------------
# shared helpers
# ---------------------------------------------------------------------------


def _since(started: float) -> str:
    return f"{(time.perf_counter() - started) * 1000:.0f}ms"


def backend(name: str):
    """Marks a coroutine as a tweet backend.

    While it runs, `api` and `tweet_id` are bound to the logging context, so
    every log line (including the ones from helpers it calls) carries them.
    Also logs how long the backend took and logs its crash with a traceback.
    """

    def decorator(func):
        @functools.wraps(func)
        async def wrapper(tweet_id: int, *args, **kwargs):
            with bound_contextvars(api=name, tweet_id=tweet_id):
                started = time.perf_counter()
                try:
                    tweet = await func(tweet_id, *args, **kwargs)
                except Exception:
                    log.exception("Backend crashed.", took=_since(started))
                    raise
                log.debug(
                    "Backend finished.",
                    found=tweet is not None,
                    took=_since(started),
                )
                return tweet

        wrapper.api = name
        return wrapper

    return decorator


def _int(value: Any, default: int = 0) -> int:
    """Converts value to int, returns default if it is missing or malformed."""
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _to_datetime(value: str | datetime.datetime) -> datetime.datetime:
    """Parses a date and makes it timezone-aware (naive dates are UTC)."""
    if isinstance(value, str):
        value = parse(value)
    if value.tzinfo is None:
        value = value.replace(tzinfo=datetime.timezone.utc)
    return value


def photo_links(url: str) -> Optional[tuple[str, ...]]:
    """Builds download links of a photo for every size, the best quality first.

    Links are built from the photo id and format only, never taken from the
    backend as is: backends hand out different sizes (".jpg" is a medium one,
    "name=small" is a thumbnail), and the best one is what must be downloaded.
    Understands every url form (see TWI["file"]): "NAME.jpg", "NAME.jpg?name=orig",
    "NAME?format=jpg&name=orig", "NAME?format=png&name=4096x4096".

    Args:
        url (str): photo url given by a backend

    Returns:
        Optional[tuple[str, ...]]: links, None if url is not a twitter photo
    """
    if not (matched := TWI["file"].search(url)):
        return None
    args = matched.groupdict()
    return tuple(TWI["image"].format(**args, size=size) for size in QUALITY)


def normalize_twitter_links(text: str) -> str:
    """Replaces x.com links with twitter.com ones."""
    return XCOM_RE.sub(r"\g<scheme>twitter.com", text)


def _drop_query_keys(query: str, keys: frozenset[str]) -> str:
    """Removes given keys from a query, everything else is kept byte for byte."""
    return "&".join(
        part for part in query.split("&") if part.split("=", 1)[0] not in keys
    )


def clean_url(url: str, quote: Optional[Tweet] = None) -> str:
    """Removes tracking garbage from a url.

    * twitter tweet links lose the whole query ("?s=20", "?t=...&s=46", "?a=...");
      if such a link points to the quoted tweet it is replaced with the quote's
      own url, rebuilt from the api data (so the author has the proper case),
    * youtube links lose the "si" key, other keys (like "t=" timecode) stay,
    * everything else is returned as is.

    Args:
        url (str): url to clean
        quote (Optional[Tweet]): quoted tweet of the tweet the url is from

    Returns:
        str: cleaned url
    """
    parts = urlsplit(url)
    host = (parts.hostname or "").lower()
    if host in TWITTER_HOSTS and (matched := STATUS_PATH_RE.match(parts.path)):
        if (
            quote
            and quote.user
            and quote.url
            and not matched["rest"]
            and int(matched["id"]) == quote.id
        ):
            return quote.url
        return urlunsplit(parts._replace(query=""))
    if host in YOUTUBE_HOSTS and parts.query:
        query = _drop_query_keys(parts.query, YOUTUBE_TRACKING_KEYS)
        return urlunsplit(parts._replace(query=query))
    return url


def clean_text_urls(text: str, quote: Optional[Tweet] = None) -> str:
    """Applies `clean_url` to every url in the text."""

    def replace(matched: re.Match) -> str:
        url, tail = matched.group(0), ""
        while url and (
            url[-1] in URL_TRAILING_PUNCTUATION
            or (url[-1] == ")" and url.count(")") > url.count("("))
        ):
            url, tail = url[:-1], url[-1] + tail
        return clean_url(url, quote) + tail

    return URL_RE.sub(replace, text)


def expand_text_links(tweet: Tweet) -> str:
    """Returns tweet text with every t.co link replaced by the real one.

    * regular links are replaced with their expanded version,
    * links to the tweet's own media are removed,
    * x.com links are replaced with twitter.com ones,
    * tracking garbage is removed from links (see `clean_url`),
    * links to the quoted tweet are rebuilt from the api data,
    * the quoted tweet link is appended unless the text already has it.

    Args:
        tweet (Tweet): parsed tweet

    Returns:
        str: tweet text
    """
    text = tweet.rawContent or ""
    for link in tweet.links or []:
        if not link.tcourl:
            continue
        text = text.replace(link.tcourl, "" if link.media else link.url)
    # remove media links that backend didn't report as links
    text = re.sub(TWI["media"], "", text).strip()
    # some backends (e.g. gallery-dl) give the text with x.com links already
    text = normalize_twitter_links(text)
    quote = tweet.quotedTweet
    text = clean_text_urls(text, quote)
    # place quoted tweet link after 2 new lines, but don't duplicate it
    if quote and getattr(quote, "url", None) and str(quote.id) not in text:
        text = f"{text}\n\n{quote.url}"
    return text


def _log_parsed(tweet: Tweet) -> None:
    """Logs a summary of a parsed tweet and warns about unexpanded t.co links."""
    leftover = TCO_RE.findall(expand_text_links(tweet))
    log.debug(
        "Parsed tweet.",
        author=tweet.user.username if tweet.user else None,
        media=[medium.kind for medium in tweet.media or []],
        links=[(link.tcourl, link.url, link.media) for link in tweet.links or []],
        quote=tweet.quotedTweet.url if tweet.quotedTweet else None,
        tco_left=leftover,
    )
    if leftover:
        log.warning("Unexpanded t.co links in text.", tco_left=leftover)


# ---------------------------------------------------------------------------
# fixtweet
# ---------------------------------------------------------------------------


async def fetch_tweet_info(tweet_id: int) -> Optional[httpx.Response]:
    url = f"https://api.fxtwitter.com/i/status/{tweet_id}"
    max_retries = 2
    delay = 2

    for attempt in range(1, max_retries + 1):
        response = await make_request(url, "GET", headers=get_fake_headers())
        if response and not response.is_error:
            return response
        log.debug(
            "No tweet info found.",
            attempt=attempt,
            max_retries=max_retries,
            status=getattr(response, "status_code", None),
        )
        if attempt < max_retries:
            await asyncio.sleep(delay)
    log.warning("Gave up requesting tweet info.", attempts=max_retries)
    return None


def _fixtweet_user(author: dict) -> User:
    # fixtweet uses "id", not "id_str"
    return User(
        username=author.get("screen_name", "i"),
        id=_int(author.get("id")),
        displayname=author.get("name", ""),
    )


def _fixtweet_links(facets: Optional[list[dict]]) -> list[TextLink]:
    links = []
    for facet in facets or []:
        kind = facet.get("type")
        if kind in FIXTWEET_SKIPPED_FACETS:
            continue
        if kind not in {"media", "url"}:
            log.warning("Exotic facet.", facet=facet)
            continue
        original = facet.get("original")
        replacement = facet.get("replacement") or original
        if not original or not replacement:
            log.warning("Malformed link facet.", facet=facet)
            continue
        links.append(
            TextLink(
                text=facet.get("display"),
                url=replacement,
                tcourl=original,
                indices=tuple(facet.get("indices") or (0, 0)),
                media=kind == "media",
            )
        )
    return links


def _fixtweet_medium(medium: dict) -> Photo | Video:
    kind = medium.get("type")
    if kind == "photo":
        return Photo(previewUrl=medium["url"], fullUrl=medium["url"])
    if kind not in {"video", "gif"}:
        log.warning("Unknown medium type, treating as video.", medium=medium)
    variants = [
        VideoVariant(
            url=variant["url"],
            contentType=variant.get("content_type"),
            bitrate=_int(variant.get("bitrate")),
        )
        for variant in medium.get("variants") or []
        if variant.get("url")
    ]
    if not variants and medium.get("url"):
        # e.g. gifs come without variants, only with a direct link
        variants = [VideoVariant(url=medium["url"], contentType="video/mp4", bitrate=0)]
    return Video(
        thumbnailUrl=medium.get("thumbnail_url"),
        variants=variants,
        duration=(medium.get("duration") or 0),
    )


def _fixtweet_tweet(
    info: dict,
    fallback_id: int = 0,
    media: Optional[list[Photo | Video]] = None,
    quote: Optional[Tweet] = None,
) -> Tweet:
    """Builds Tweet from a fixtweet tweet (or quote) object."""
    author = info.get("author")
    user = _fixtweet_user(author) if author else None
    tweet_id = _int(info.get("id"), fallback_id)
    raw_text = info.get("raw_text") or {}
    return Tweet(
        url=TWI["link"].format(id=tweet_id, author=user.username if user else "i"),
        date=_to_datetime(info["created_at"]),
        rawContent=raw_text.get("text", info.get("text", "")),
        renderedContent=info.get("text", ""),
        id=tweet_id,
        user=user,
        replyCount=_int(info.get("replies")),
        retweetCount=_int(info.get("retweets")),
        likeCount=_int(info.get("likes")),
        quoteCount=_int(info.get("quotes")),
        conversationId=tweet_id,
        lang=info.get("lang", "en"),
        links=_fixtweet_links(raw_text.get("facets")) or None,
        quotedTweet=quote,
        media=media,
    )


@backend("fixtweet")
async def get_from_fixtweet_api(tweet_id: int) -> Optional[Tweet]:
    if not (response := await fetch_tweet_info(tweet_id)):
        return
    log.debug("Request to API succeeded.")
    try:
        response_info = msgspec.json.decode(response.content)
    except msgspec.DecodeError:
        log.warning("Couldn't decode json response.", content=response.content)
        return
    log.debug("Loaded JSON.", json=response_info)
    # check tweet status
    if (code := response_info.get("code")) and code != 200:
        log.warning(
            "Failed to get tweet.",
            code=code,
            message=response_info.get("message", "no message provided"),
        )
        return
    if not (tweet_info := response_info.get("tweet")):
        log.warning("Failed to get tweet body.")
        return
    # check user
    if not tweet_info.get("author"):
        log.error("No user info.")
        return
    # check media
    if not (media_info := tweet_info.get("media")) or not media_info.get("all"):
        log.warning("No media.")
        return
    tweet_media = [_fixtweet_medium(medium) for medium in media_info["all"]]
    # check quote
    tweet_quote = None
    if quote_info := tweet_info.get("quote"):
        tweet_quote = _fixtweet_tweet(quote_info)
    tweet = _fixtweet_tweet(
        tweet_info,
        fallback_id=tweet_id,
        media=tweet_media,
        quote=tweet_quote,
    )
    _log_parsed(tweet)
    return tweet


# ---------------------------------------------------------------------------
# twimg (syndication)
# ---------------------------------------------------------------------------


def _twimg_links(entities: dict) -> list[TextLink]:
    """Collects links from both "urls" and "media" entities."""
    links = []
    for key, is_media in (("urls", False), ("media", True)):
        for entity in entities.get(key) or []:
            if not entity.get("url"):
                continue
            links.append(
                TextLink(
                    text=entity.get("display_url"),
                    url=entity.get("expanded_url") or entity["url"],
                    tcourl=entity["url"],
                    indices=tuple(entity.get("indices") or (0, 0)),
                    media=is_media,
                )
            )
    links.sort(key=lambda link: link.indices)
    return links


def _twimg_medium(medium: dict) -> Photo | Video:
    if medium["type"] == "photo":
        return Photo(
            previewUrl=medium["media_url_https"],
            fullUrl=medium["media_url_https"],
        )
    video_info = medium.get("video_info") or {}
    return Video(
        thumbnailUrl=medium["media_url_https"],
        variants=[
            VideoVariant(
                url=variant["url"],
                contentType=variant.get("content_type"),
                bitrate=variant.get("bitrate"),
            )
            for variant in video_info.get("variants") or []
        ],
        duration=(video_info.get("duration_millis") or 0) / 1000,
    )


def _twimg_tweet(
    info: dict,
    media: Optional[list[Photo | Video]] = None,
    quote: Optional[Tweet] = None,
) -> Tweet:
    """Builds Tweet from a syndication tweet (or quoted tweet) object."""
    user = None
    if user_info := info.get("user"):
        user = User(
            username=user_info.get("screen_name", "i"),
            id=_int(user_info.get("id_str")),
            displayname=user_info.get("name", ""),
        )
    tweet_id = _int(info["id_str"])
    return Tweet(
        url=TWI["link"].format(id=tweet_id, author=user.username if user else "i"),
        date=_to_datetime(info["created_at"]),
        rawContent=info["text"],
        renderedContent=info["text"],
        id=tweet_id,
        user=user,
        replyCount=_int(info.get("reply_count")),
        retweetCount=_int(info.get("retweet_count")),
        likeCount=_int(info.get("favorite_count")),
        quoteCount=0,
        conversationId=tweet_id,
        lang=info.get("lang", "en"),
        links=_twimg_links(info.get("entities") or {}) or None,
        quotedTweet=quote,
        media=media,
    )


@backend("twimg")
async def get_from_twimg_api(tweet_id: int) -> Optional[Tweet]:
    response = await make_request(
        "https://cdn.syndication.twimg.com/tweet-result",
        "GET",
        data="",
        headers={
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64; rv:109.0) "
            "Gecko/20100101 Firefox/114.0",
            "Accept": "*/*",
            "Accept-Language": "en-US,en;q=0.5",
            "Accept-Encoding": "gzip, deflate, br",
            "Origin": "https://platform.twitter.com",
            "Connection": "keep-alive",
            "Referer": "https://platform.twitter.com/",
            "Sec-Fetch-Dest": "empty",
            "Sec-Fetch-Mode": "cors",
            "Sec-Fetch-Site": "cross-site",
            "Pragma": "no-cache",
            "Cache-Control": "no-cache",
            "TE": "trailers",
        },
        params={"id": str(tweet_id), "lang": "en", "token": "ghostery"},
        with_proxy=True,
    )
    if not response:
        log.warning("No response from API.")
        return
    # check response
    if response.is_error:
        log.warning("API returned an error.", status=response.status_code)
        return
    log.debug("Request to API succeeded.")
    try:
        tweet_info = msgspec.json.decode(response.content)
    except msgspec.DecodeError:
        log.warning("Couldn't decode json response.", content=response.content)
        return
    log.debug("Loaded JSON.", json=tweet_info)
    if tomb := tweet_info.get("tombstone"):
        error = tomb["text"]["text"]
        if error.startswith("Age-restricted"):
            log.warning("Age-restricted.", url=f"{TWEET_URL}/{tweet_id}")
        else:
            log.warning("Dead tweet.", url=f"{TWEET_URL}/{tweet_id}", error=error)
        return
    if tweet_info.get("note_tweet", None):
        log.warning("Note tweet.", url=f"{TWEET_URL}/{tweet_id}")
        return
    if not ((user := tweet_info.get("user")) and user.get("screen_name")):
        log.error("No user found.")
        return
    if not (media_info := tweet_info.get("mediaDetails")):
        log.warning("No media tweet.")
        return
    tweet_media = [_twimg_medium(medium) for medium in media_info]
    quote_info = None
    if quote := tweet_info.get("quoted_tweet", None):
        quote_info = _twimg_tweet(quote)
    tweet = _twimg_tweet(tweet_info, media=tweet_media, quote=quote_info)
    _log_parsed(tweet)
    return tweet


# ---------------------------------------------------------------------------
# graphql (gallery-dl)
# ---------------------------------------------------------------------------


def _configure_gallery_dl_twitter() -> None:
    gallery_dl.config.set(("extractor", "twitter"), "browser", "firefox:linux")
    gallery_dl.config.set(("extractor", "twitter"), "csrf", "cookies")
    if getattr(bot_settings, "tw_user", None):
        gallery_dl.config.set(("extractor", "twitter"), "username", bot_settings.tw_user)
    if getattr(bot_settings, "tw_pass", None):
        gallery_dl.config.set(("extractor", "twitter"), "password", bot_settings.tw_pass)

    cookies: dict[str, str] = {}
    if getattr(bot_settings, "tw_token", None):
        cookies["auth_token"] = bot_settings.tw_token
    if getattr(bot_settings, "tw_cookie", None):
        cookies["ct0"] = bot_settings.tw_cookie
    if cookies:
        gallery_dl.config.set(("extractor", "twitter"), "cookies", cookies)


_configure_gallery_dl_twitter()


def _apply_extractor_cookies(extractor: Any) -> None:
    """Ensures auth_token and ct0 are set on the initialized extractor cookie jar."""
    jar = getattr(extractor, "cookies", None)
    if jar is None:
        return
    domain = getattr(extractor, "cookies_domain", ".x.com") or ".x.com"
    for name, value in (
        ("auth_token", getattr(bot_settings, "tw_token", None)),
        ("ct0", getattr(bot_settings, "tw_cookie", None)),
    ):
        if value:
            jar.set(name, value, domain=domain, path="/")


def _run_gallery_dl_job(url: str) -> tuple[int, Any, list]:
    """Initializes extractor and runs DataJob in a worker thread."""
    data_job = gallery_dl.job.DataJob(url, file=None)
    extractor = data_job.extractor
    if extractor is not None:
        extractor.initialize()
        _apply_extractor_cookies(extractor)
    status = data_job.run()
    return status, data_job.exception, list(data_job.data)


# ---------------------------------------------------------------------------
# graphql (gallery-dl)
# ---------------------------------------------------------------------------


async def get_info_from_twitter_graphql(tweet_id: int) -> Optional[list]:
    url = f"{TWEET_URL}/{tweet_id}"
    log.info("Starting Twitter GraphQL extraction...", url=url)

    try:
        status, job_exc, messages = await asyncio.to_thread(_run_gallery_dl_job, url)

        if job_exc:
            log.error(
                "DataJob caught an internal exception during run.",
                exc_type=type(job_exc).__name__,
                exc=str(job_exc),
            )

        log.debug(
            "Extraction finished.",
            status=status,
            messages=len(messages),
        )

        if messages:
            log.info("Successfully extracted metadata.", messages=len(messages))
            return messages

        log.warning("No data extracted.", status=status)

    except gallery_dl.exception.StopExtraction as ex:
        log.error("Twitter extraction stopped prematurely.", reason=str(ex))
    except Exception:
        log.exception("Unexpected error in get_info_from_twitter_graphql.")

    return None


def _parse_graphql_user(
    user_result: Optional[dict], fallback_id: Any = 0
) -> Optional[User]:
    if not isinstance(user_result, dict):
        return None
    core = user_result.get("core") or {}
    legacy = user_result.get("legacy") or {}
    username = core.get("screen_name") or legacy.get("screen_name")
    if not username:
        return None
    return User(
        username=username,
        id=_int(user_result.get("rest_id"), _int(fallback_id)),
        displayname=core.get("name") or legacy.get("name") or username,
    )


def _tweet_from_graphql_obj(item: dict, fallback_id: int) -> Optional[Tweet]:
    """Builds a Tweet from a raw GraphQL Tweet object (with legacy/core/media)."""
    legacy = item.get("legacy")
    if not isinstance(legacy, dict):
        return None

    media_info = (
        (legacy.get("extended_entities") or {}).get("media")
        or (legacy.get("entities") or {}).get("media")
        or []
    )
    if not media_info:
        return None

    user_result = ((item.get("core") or {}).get("user_results") or {}).get("result")
    user = _parse_graphql_user(user_result, fallback_id=legacy.get("user_id_str"))
    if not user:
        return None

    tweet_id = _int(legacy.get("id_str") or item.get("rest_id"), fallback_id)
    tweet_date = _to_datetime(legacy["created_at"])

    quote_info: Optional[Tweet] = None
    quote_result = (item.get("quoted_status_result") or {}).get("result")
    if isinstance(quote_result, dict) and "tombstone" not in quote_result:
        qlegacy = quote_result.get("legacy") or {}
        if qlegacy:
            q_user_result = (
                (quote_result.get("core") or {}).get("user_results") or {}
            ).get("result")
            q_user = _parse_graphql_user(
                q_user_result, fallback_id=qlegacy.get("user_id_str")
            )
            quote_id = _int(qlegacy.get("id_str") or quote_result.get("rest_id"))
            # build the url from the api data: the permalink has the case of
            # the username as it was typed and a tracking query
            if q_user and quote_id:
                quote_url = TWI["link"].format(id=quote_id, author=q_user.username)
            else:
                quote_url = clean_url(
                    (legacy.get("quoted_status_permalink") or {}).get("expanded") or ""
                )
            quote_info = Tweet(
                url=quote_url,
                date=_to_datetime(qlegacy["created_at"]),
                rawContent=qlegacy.get("full_text", ""),
                renderedContent=qlegacy.get("full_text", ""),
                id=quote_id,
                user=q_user,
                replyCount=_int(qlegacy.get("reply_count")),
                retweetCount=_int(qlegacy.get("retweet_count")),
                likeCount=_int(qlegacy.get("favorite_count")),
                quoteCount=_int(qlegacy.get("quote_count")),
                conversationId=_int(qlegacy.get("conversation_id_str"), quote_id),
                lang=qlegacy.get("lang", "en"),
            )

    links = _twimg_links(legacy.get("entities") or {}) or None
    media = [_twimg_medium(m) for m in media_info]

    return Tweet(
        url=TWI["link"].format(id=tweet_id, author=user.username),
        date=tweet_date,
        rawContent=legacy.get("full_text", ""),
        renderedContent=legacy.get("full_text", ""),
        id=tweet_id,
        user=user,
        replyCount=_int(legacy.get("reply_count")),
        retweetCount=_int(legacy.get("retweet_count")),
        likeCount=_int(legacy.get("favorite_count")),
        quoteCount=_int(legacy.get("quote_count")),
        conversationId=_int(legacy.get("conversation_id_str"), tweet_id),
        lang=legacy.get("lang", "en"),
        links=links,
        quotedTweet=quote_info,
        media=media,
    )


@backend("graphql")
async def get_from_twitter_api(tweet_id: int) -> Optional[Tweet]:
    """Gets tweet info via gallery_dl in the same Tweet format as other backends."""
    api_data = await get_info_from_twitter_graphql(tweet_id)
    if not api_data:
        log.error("No data received from gallery-dl extraction.")
        return None

    # 1. Raw GraphQL Tweet dict format
    for item in api_data:
        if isinstance(item, dict) and item.get("legacy"):
            tweet = _tweet_from_graphql_obj(item, fallback_id=tweet_id)
            if tweet:
                _log_parsed(tweet)
                return tweet

    # 2. gallery_dl message tuple format: [2, post_dict] and [3, url, media_dict]
    post_data = None
    media_items = []
    for item in api_data:
        if isinstance(item, (list, tuple)):
            msg_type = item[0]
            if msg_type == 2 and len(item) >= 2 and isinstance(item[1], dict):
                post_data = item[1]
            elif msg_type == 3 and len(item) >= 3 and isinstance(item[2], dict):
                media_items.append((item[1], item[2]))

    if not post_data:
        log.error("Failed to extract tweet metadata.")
        return None

    user_info = post_data.get("user") or post_data.get("author") or {}
    username = user_info.get("name")
    if not username:
        log.error("No user found in tweet metadata.")
        return None

    tweet_user = User(
        username=username,
        id=_int(user_info.get("id")),
        displayname=user_info.get("nick") or username,
    )
    tweet_text = post_data.get("content", "")
    tweet_date = _to_datetime(post_data["date"])

    tweet_media = []
    for media_url, media_meta in media_items:
        media_type = media_meta.get("type", "photo")
        if media_type == "photo":
            tweet_media.append(Photo(previewUrl=media_url, fullUrl=media_url))
        else:
            variants = (
                [
                    VideoVariant(
                        url=v.get("url"),
                        contentType=v.get("content_type", "video/mp4"),
                        bitrate=_int(v.get("bitrate")),
                    )
                    for v in media_meta["variants"]
                ]
                if "variants" in media_meta
                else [
                    VideoVariant(
                        url=media_url,
                        contentType="video/mp4",
                        bitrate=_int(media_meta.get("bitrate")),
                    )
                ]
            )
            tweet_media.append(
                Video(
                    thumbnailUrl=media_meta.get("thumbnail"),
                    variants=variants,
                    duration=float(media_meta.get("duration") or 0),
                )
            )

    quote_info = None
    if quoted_id := _int(post_data.get("quoted_id")):
        quote_info = Tweet(
            url=TWI["link"].format(id=quoted_id, author="i"),
            date=tweet_date,
            rawContent="",
            renderedContent="",
            id=quoted_id,
            user=None,
            replyCount=0,
            retweetCount=0,
            likeCount=0,
            quoteCount=0,
            conversationId=quoted_id,
            lang="",
        )

    tweet = Tweet(
        url=TWI["link"].format(id=tweet_id, author=tweet_user.username),
        date=tweet_date,
        rawContent=tweet_text,
        renderedContent=tweet_text,
        id=tweet_id,
        user=tweet_user,
        replyCount=_int(post_data.get("reply_count")),
        retweetCount=_int(post_data.get("retweet_count")),
        likeCount=_int(post_data.get("favorite_count")),
        quoteCount=_int(post_data.get("quote_count")),
        conversationId=_int(post_data.get("conversation_id"), tweet_id),
        lang=post_data.get("lang", "en"),
        links=None,
        quotedTweet=quote_info,
        media=tweet_media,
    )
    _log_parsed(tweet)
    return tweet


# ---------------------------------------------------------------------------
# processing
# ---------------------------------------------------------------------------


async def process_twitter_medium(medium: Medium) -> Optional[TweetContent]:
    """Processes twitter medium

    Args:
        medium (Medium): medium to process

    Returns:
        Optional[TweetContent]: processed content
    """
    if isinstance(medium, Photo):
        if not (links := photo_links(medium.fullUrl)):
            log.critical("Couldn't parse file.", url=medium.fullUrl)
            return
        # best quality first, the sender downloads the first link
        log.debug("Photo links built.", source=medium.fullUrl, best=links[0])
        return TweetContent(
            "photo",
            links,
            tuple(await asyncio.gather(*(get_content_size(link) for link in links))),
            medium.previewUrl,
            0,
        )
    elif isinstance(medium, Video) or isinstance(medium, Gif):
        links = tuple(
            animated.url
            for animated in sorted(
                medium.variants,
                key=lambda x: x.bitrate or 0,
                reverse=True,
            )
            if animated.contentType == "video/mp4"
        )
        return TweetContent(
            "gif" if len(medium.variants) == 1 else "video",
            links,
            tuple([await get_content_size(link) for link in links]),
            medium.thumbnailUrl,
            medium.duration,
        )
    else:
        log.critical("Unknown medium format.", medium=medium.__class__.__name__)
        return


async def get_twitter_media(media: list[Medium]) -> Optional[list[TweetContent]]:
    """Collects media links from tweet

    Args:
        media (list[Medium]): tweet media list

    Returns:
        Optional[list[TweetContent]]: tweet content list
    """
    content = []
    for index, medium in enumerate(media, 1):
        # a failure below says which medium of the tweet it is
        with bound_contextvars(medium=index, medium_kind=type(medium).__name__):
            if not (item := await process_twitter_medium(medium)):
                return
        content.append(item)
    return content


async def process_tweet(tweet: Tweet) -> Optional[TweetMedia]:
    """Processes tweet for media

    Args:
        tweet (Tweet): tweet dictionary

    Returns:
        Optional[TweetMedia]: twitter media namedtuple
    """
    with bound_contextvars(tweet_id=tweet.id):
        if not (content := await get_twitter_media(tweet.media or [])):
            log.error("Exception occured: No links.")
            return
        # replace short links with full, remove media links, add quote link
        text = expand_text_links(tweet)
        if leftover := TCO_RE.findall(text):
            log.warning("Unexpanded t.co links left in text.", tco_left=leftover)
        log.debug(
            "Processed tweet text.",
            links=len(tweet.links or []),
            before=tweet.rawContent,
            after=text,
        )
        return TweetMedia(
            TWI["link"].format(id=tweet.id, author=tweet.user.username),
            int(tweet.id),
            int(tweet.user.id),
            tweet.user.displayname,
            tweet.user.username,
            tweet.date,
            await unescape_html(text),
            content,
        )


async def get_twitter_links(
    tweet_id: int | str, json: bool = False
) -> Optional[TweetMedia]:
    """Gets twitter media links

    Args:
        tweet_id (int | str): tweet id

    Returns:
        Optional[TweetMedia]: twitter media namedtuple
    """
    try:
        tweet_id = int(tweet_id)
    except ValueError:
        log.error("Invalid tweet id.", tweet_id=tweet_id)
        return

    with bound_contextvars(tweet_id=tweet_id):
        for get_tweet in (
            get_from_twimg_api,  # from twitter
            get_from_fixtweet_api,  # great
            get_from_twitter_api,  # great
        ):
            try:
                tweet = await get_tweet(tweet_id)
            except Exception:
                # already logged with a traceback by the backend itself,
                # one broken backend must not stop the others
                continue
            if tweet:
                log.info("Got tweet.", api=get_tweet.api)
                break
            log.debug("Backend returned nothing, trying next.", api=get_tweet.api)
        else:
            log.error("No tweet.")
            return
        if not tweet.media:
            log.error("No media.")
            return
        if json:
            return msgspec.json.decode(tweet.to_json())
        return await process_tweet(tweet)
