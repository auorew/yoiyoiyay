"""YouTube Short API"""

import asyncio
import re
import time

from typing import Optional

# parse json
import msgspec

# structured logging
import structlog

# yt-dlp
import yt_dlp

# async caching
from aiocache import cached

# proxy
from yoiyoi.app.proxy import proxy_manager

# retry proxy max tries
from yoiyoi.extra import RETRY_PROXY_MAX_TRIES

# request helpers
from yoiyoi.extra.request_helpers import get_fake_headers

# retriers
from yoiyoi.extra.request_retriers import retry_request

# requests
from yoiyoi.extra.requests import get_content_size, make_request

# settings
from yoiyoi.extra.settings import bot_settings

# base opts
from yoiyoi.services.base import ytdlp_opts_base

# link types and other info
from yoiyoi.services.constants import LINKS

# service helpers
from yoiyoi.services.helpers import get_yt_cookies_stream

# YouTubeShortMedia namedtuple
from yoiyoi.services.namedtuples import Link, YouTubeShortContent, YouTubeShortMedia

# setup logger
log = structlog.get_logger(__name__)

# youtube short dictionary
YTSD = LINKS["youtube_short"]

# ISO 8601 duration parsing regex
duration_regex = re.compile(r"PT(?:(?P<H>\d+)H)?(?:(?P<M>\d+)M)?(?:(?P<S>\d+)S)?")

# yt-dlp options
ytdlp_ops = {
    **ytdlp_opts_base,
    # we only want the full format list here, selection happens in
    # get_ytdlp_links(), so don't let the download selector filter anything
    "format": "bv*+ba/b",
    "verbose": True,
    "simulate": True,
    "forcejson": True,
}


# youtube API thumbnail quality
YT_QUALITY = ["maxres", "standard", "high", "medium", "default"]


def get_ytdlp_thumbnail(info: dict) -> dict:
    for quality in YT_QUALITY:
        if info.get(quality, None):
            return info[quality]["url"]


def parse_duration(duration: str):
    if duration and (parsed_duration := re.match(duration_regex, duration)):
        return sum(
            unit * mul
            for unit, mul in zip(
                map(lambda x: int(x) if x else 0, reversed(parsed_duration.groups())),
                (1, 60, 3600),
                strict=False,
            )
        )


async def get_youtube_info(link: Link) -> Optional[YouTubeShortMedia]:
    """Gets links from YouTube API.

    Args:
        link (Link): youtube short link.

    Returns:
        Optional[YouTubeShortMedia]: youtube info.
    """
    api_log = log.bind(api="ytapi.apps.mattw.io")
    base = "https://mattw.io"
    api = "https://ytapi.apps.mattw.io/v3/videos"
    if response := await make_request(
        url=api,
        method="GET",
        headers={**get_fake_headers(), "Origin": base},
        params={
            "key": "foo1",
            "quotaUser": "8zPW8L9nyFzpnJcTHFeFJWAGTxqssC3686F4wKoT",
            "part": "snippet,recordingDetails,status,contentDetails",
            "id": link.id,
            "_": int(time.time() * 1000),
        },
    ):
        # check response
        if response.is_error:
            return
        api_log.debug("Request to YouTube API succeeded.")
        try:
            info = msgspec.json.decode(response.content)
        except msgspec.DecodeError:
            api_log.warning("Couldn't decode json response: %r.", response.content)
            return
        api_log.debug("JSON: %r.", info)
        if not info["items"]:
            return
        info = info["items"][0]
        snippet = info["snippet"]
        return {
            "source": link.link,
            "id": link.id,
            "title": snippet["title"],
            "thumb": get_ytdlp_thumbnail(snippet["thumbnails"]),
            "desc": snippet["description"],
            "channel_name": snippet["channelTitle"],
            "channel_id": snippet["channelId"],
            "duration": parse_duration(info["contentDetails"]["duration"]),
        }


@cached(
    ttl=15,
    key_builder=lambda fn, *a, **kw: a[0],
    skip_cache_func=lambda r: r is None,
)
@retry_request
async def get_ytdlp_with_proxy(link: str):
    api_log = log.bind(api="yt-dlp")
    use_proxy = (
        proxy_manager.active and proxy_manager.request_attempts <= RETRY_PROXY_MAX_TRIES
    )
    current_proxy = proxy_manager.active if use_proxy else None

    def _extract():
        with yt_dlp.YoutubeDL(
            {
                **ytdlp_ops,
                "cookiefile": get_yt_cookies_stream(bot_settings),
                "proxy": current_proxy,
            }
        ) as ytdl:
            return ytdl.extract_info(link, download=False)

    try:
        info = await asyncio.to_thread(_extract)
        proxy_manager.reset_attempts()
        return info

    except Exception as exception:
        api_log.warning(
            "yt-dlp: Failed because of %s: %r.",
            exception.__class__.__name__,
            exception,
            exc_info=True,
            # function info
            link=link,
        )
        raise


def _has_codec(value: Optional[str]) -> bool:
    return value not in (None, "", "none")


def _is_h264(fmt: dict) -> bool:
    return (fmt.get("vcodec") or "").startswith("avc1")


def _format_size(fmt: dict, duration: Optional[float]) -> int:
    """Best-effort size of a single format in bytes (0 if unknown)."""
    if size := fmt.get("filesize") or fmt.get("filesize_approx"):
        return int(size)
    if (tbr := fmt.get("tbr")) and duration:
        return int(tbr * 1000 / 8 * duration)
    return 0


async def get_ytdlp_links(link: Link) -> list[Optional[YouTubeShortContent]]:
    """Builds download candidates (best quality first) from yt-dlp info.

    Each candidate points at the *watch URL* and carries a yt-dlp format
    selector in ``kwargs["ytdlp_format"]``. The actual download + merge of
    video-only and audio-only DASH streams is done by yt-dlp itself.

    Args:
        link (Link): youtube short link.

    Returns:
        list[Optional[YouTubeShortContent]]: youtube short content namedtuples.
    """
    api_log = log.bind(api="yt-dlp")
    content = []
    try:
        if not (info := await get_ytdlp_with_proxy(link.link)):
            api_log.warning("Got no data from yt-dlp!")
            return content

        duration = info.get("duration")
        formats = [
            f
            for f in info.get("formats") or []
            if f.get("url")
            and not f.get("has_drm")
            and not str(f.get("protocol", "")).startswith(("m3u8", "mhtml"))
        ]

        video_only = [
            f
            for f in formats
            if _has_codec(f.get("vcodec"))
            and not _has_codec(f.get("acodec"))
            and f.get("height")
        ]
        audio_only = [
            f
            for f in formats
            if _has_codec(f.get("acodec")) and not _has_codec(f.get("vcodec"))
        ]
        progressive = [
            f
            for f in formats
            if _has_codec(f.get("vcodec"))
            and _has_codec(f.get("acodec"))
            and f.get("height")
        ]

        # conservative audio size estimate (largest m4a, else largest any)
        m4a = [a for a in audio_only if (a.get("acodec") or "").startswith("mp4a")]
        audio_size = max(
            (_format_size(a, duration) for a in (m4a or audio_only)), default=0
        )

        # H.264 first (plays everywhere in Telegram), then by height/fps/bitrate.
        def rank(f: dict):
            return (
                _is_h264(f),
                f["height"],
                f.get("fps") or 0,
                f.get("tbr") or 0,
            )

        for video in sorted(video_only, key=rank, reverse=True)[:8]:
            video_size = _format_size(video, duration) or await get_content_size(
                video["url"], headers=video.get("http_headers")
            )
            if not video_size:
                continue
            fid = video["format_id"]
            content.append(
                YouTubeShortContent(
                    link.link,
                    video_size + audio_size,
                    {},
                    # prefer m4a so mp4 muxing is a plain copy
                    {"ytdlp_format": f"{fid}+ba[ext=m4a]/{fid}+ba"},
                )
            )

        # last resort: muxed (usually 360p) formats
        for fmt in sorted(progressive, key=rank, reverse=True):
            if size := _format_size(fmt, duration):
                content.append(
                    YouTubeShortContent(
                        link.link, size, {}, {"ytdlp_format": fmt["format_id"]}
                    )
                )

        api_log.debug(
            "Candidates: %s.",
            [(c.kwargs["ytdlp_format"], c.size) for c in content],
        )
    except Exception as exception:
        api_log.warning(
            "yt-dlp: Failed because of %s: %r.",
            exception.__class__.__name__,
            exception,
            exc_info=True,
            # function info
            link=link,
        )
    return content


async def get_youtube_short_links(link: Link) -> Optional[YouTubeShortMedia]:
    """Gets youtube short links.

    Args:
        link (Link): youtube short link.

    Returns:
        Optional[YouTubeShortMedia]: youtube media namedtuple.
    """
    if not (info := await get_youtube_info(link)):
        return

    log.info("YouTube Short info: %s.", info)

    for get_links in (get_ytdlp_links,):  # best
        if ytsc := await get_links(link):
            return YouTubeShortMedia(**info, content=ytsc)
        log.info("Trying another API...")
    else:
        return
