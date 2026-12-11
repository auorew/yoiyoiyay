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

# base opts
from yoiyoi.services.base import YTDLP_PROFILES, ytdlp_opts_base, ytdlp_profile_opts

# link types and other info
from yoiyoi.services.constants import LINKS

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
    key_builder=lambda fn, *a, **kw: f"{a[0]}:{a[1]}",
    skip_cache_func=lambda r: r is None,
)
@retry_request
async def get_ytdlp_with_proxy(link: str, profile: str):
    api_log = log.bind(api="yt-dlp", profile=profile)
    use_proxy = (
        proxy_manager.active and proxy_manager.request_attempts <= RETRY_PROXY_MAX_TRIES
    )
    current_proxy = proxy_manager.active if use_proxy else None

    def _extract():
        with yt_dlp.YoutubeDL(
            {
                **ytdlp_ops,
                **ytdlp_profile_opts(profile),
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


# a profile is "good enough" once it offers something above this height
LOW_QUALITY_HEIGHT = 360


async def _candidates_from_info(
    info: dict, link: Link, profile: str
) -> list[tuple[int, YouTubeShortContent]]:
    """Builds (height, candidate) pairs, best first, from yt-dlp info.

    Each candidate points at the *watch URL*; the yt-dlp format selector and the
    profile it was extracted with travel in ``kwargs`` so that the download
    step re-extracts the same way.
    """
    duration = info.get("duration")
    formats = [
        f
        for f in info.get("formats") or []
        if f.get("url")
        and not f.get("has_drm")
        # keep HLS (m3u8*): with SABR-only clients it's often the only >360p source
        and not str(f.get("protocol", "")).startswith("mhtml")
    ]
    video_only = [
        f
        for f in formats
        if _has_codec(f.get("vcodec"))
        and not _has_codec(f.get("acodec"))
        and f.get("height")
        # https DASH only: HLS video-only (m3u8) is slower and needs more merging
        and f.get("protocol") == "https"
    ]
    audio_only = [
        f
        for f in formats
        if _has_codec(f.get("acodec"))
        and not _has_codec(f.get("vcodec"))
        and f.get("protocol") == "https"
    ]
    progressive = [
        f
        for f in formats
        if _has_codec(f.get("vcodec")) and _has_codec(f.get("acodec")) and f.get("height")
    ]

    # conservative audio size estimate (largest m4a, else largest any)
    m4a = [a for a in audio_only if (a.get("acodec") or "").startswith("mp4a")]
    audio_size = max((_format_size(a, duration) for a in (m4a or audio_only)), default=0)

    # H.264 first (plays everywhere in Telegram), then by height/fps/bitrate.
    def rank(f: dict):
        return (_is_h264(f), f["height"], f.get("fps") or 0, f.get("tbr") or 0)

    result = []
    for video in sorted(video_only, key=rank, reverse=True)[:8]:
        video_size = _format_size(video, duration) or (
            await get_content_size(video["url"], headers=video.get("http_headers"))
            if video.get("protocol") == "https"
            else 0
        )
        if not video_size:
            continue
        fid = video["format_id"]
        result.append(
            (
                video["height"],
                YouTubeShortContent(
                    link.link,
                    video_size + audio_size,
                    {},
                    {
                        # prefer m4a so mp4 muxing is a plain copy
                        "ytdlp_format": f"{fid}+ba[ext=m4a]/{fid}+ba",
                        "ytdlp_profile": profile,
                    },
                ),
            )
        )

    # muxed formats (HLS 301/300/96..., progressive 18)
    for fmt in sorted(progressive, key=rank, reverse=True):
        if size := _format_size(fmt, duration):
            result.append(
                (
                    fmt["height"],
                    YouTubeShortContent(
                        link.link,
                        size,
                        {},
                        {"ytdlp_format": fmt["format_id"], "ytdlp_profile": profile},
                    ),
                )
            )
    return result


async def get_ytdlp_links(link: Link) -> list[Optional[YouTubeShortContent]]:
    """Tries each yt-dlp profile (no cookies first) until one gives > 360p.

    If none does, the profile with the best top height wins. Unless that was the
    cookie profile, a final cookie-based entry is appended as a last resort.

    Args:
        link (Link): youtube short link.

    Returns:
        list[Optional[YouTubeShortContent]]: youtube short content namedtuples.
    """
    api_log = log.bind(api="yt-dlp")
    best: list[tuple[int, YouTubeShortContent]] = []
    best_top = -1
    best_profile = None
    for profile in YTDLP_PROFILES:
        try:
            if not (info := await get_ytdlp_with_proxy(link.link, profile)):
                api_log.warning("Got no data from yt-dlp!", profile=profile)
                continue
            candidates = await _candidates_from_info(info, link, profile)
        except Exception as exception:
            api_log.warning(
                "yt-dlp: profile %s failed because of %s: %r.",
                profile,
                exception.__class__.__name__,
                exception,
                exc_info=True,
                link=link,
            )
            continue

        top = max((h for h, _ in candidates), default=0)
        api_log.debug(
            "Candidates: %s.",
            [(c.kwargs["ytdlp_format"], h, c.size) for h, c in candidates],
            profile=profile,
            top_height=top,
        )
        if top > best_top:
            best, best_top, best_profile = candidates, top, profile
        if top > LOW_QUALITY_HEIGHT:
            break
        api_log.info("Profile %s offers only <= %sp.", profile, top)

    content = [c for _, c in best]
    if content and best_profile != "cookies":
        # Cookies are a last resort: if every candidate above fails to download,
        # let the sender try one extract+download with the account cookies and
        # yt-dlp's default selector. size=1 only satisfies the sender's size filter.
        content.append(
            YouTubeShortContent(link.link, 1, {}, {"ytdlp_profile": "cookies"})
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
