"""YouTube Short sender"""

import structlog

# bot constants
from yoiyoi.bot import MAX_VIDEO_SIZE

# bot formatters
from yoiyoi.bot.formatters import get_video_info

# get info
from yoiyoi.bot.helpers import get_info

# media styles
from yoiyoi.extra.styles import YouTubeShortStyle

# base sender class and media item dataclass
from yoiyoi.services.base import BaseSender, MediaItem, SenderError

# media tuples
from yoiyoi.services.namedtuples import YouTubeShortContent

# youtube short api
from yoiyoi.services.youtube_short.api import get_youtube_short_links

# setup logger
log = structlog.get_logger(__name__)


class YouTubeShortSender(BaseSender):
    SERVICE = "youtube_short"

    async def get_media_generator(self):
        self.log.info("YouTube Short Link: %s.", self.link.link)

        if not (media := await get_youtube_short_links(self.link)):
            raise SenderError(
                message=(
                    "can't be found or downloaded! "
                    "If this seems to be wrong, try again later."
                ),
                telegram_message=(
                    "can't be found or downloaded\\! "
                    "If this seems to be wrong, try again later\\."
                ),
            )

        info = await get_info(self.link, YouTubeShortStyle, self.chat, media)
        videos = [x for x in media.content if isinstance(x, YouTubeShortContent)]
        # best quality first (see get_ytdlp_links); try a few that fit the limit
        fitting = [v for v in videos if 0 < v.size < MAX_VIDEO_SIZE]
        # entries without a format are the cookie last resort: always try them last
        specific = [v for v in fitting if v.kwargs.get("ytdlp_format")]
        last_resort = [v for v in fitting if not v.kwargs.get("ytdlp_format")]
        candidates = specific[:3] + last_resort
        if not candidates:
            raise SenderError(
                message="is too large to be uploaded or has no suitable format.",
                telegram_message=(
                    "is too large to be uploaded or has no suitable format\\."
                ),
            )

        videopath = None
        for target_video in candidates:
            self.log.info(
                "Downloading YouTube Short.",
                ytdlp_format=target_video.kwargs.get("ytdlp_format"),
                ytdlp_profile=target_video.kwargs.get("ytdlp_profile"),
                size=target_video.size,
            )
            videopath, filepath = await self.download_helper(
                target_video.link,
                headers=target_video.headers,
                **target_video.kwargs,
            )
            if videopath and videopath.exists():
                break
        if not (videopath and videopath.exists()):
            raise SenderError(
                message=(
                    "can't be downloaded! If this seems to be wrong, try again later."
                ),
                telegram_message=(
                    "can't be downloaded\\! "
                    "If this seems to be wrong, try again later\\."
                ),
            )

        video_info = await get_video_info(videopath)
        if not all(video_info[:3]):
            raise SenderError(
                message=(
                    "can't be uploaded! "
                    "Corrupted video stream. "
                    "If this seems to be wrong, try again later."
                ),
                telegram_message=(
                    "can't be uploaded\\! "
                    "Corrupted video stream\\. "
                    "If this seems to be wrong, try again later\\."
                ),
            )

        # get YouTubeShortMedia.thumb
        video_w, video_h, *_ = video_info
        thumbpath = await self.prepare_thumbnail(
            thumb=media.thumb,
            videopath=videopath,
            video_width=video_w,
            video_height=video_h,
            crop=True,
        )

        yield MediaItem(
            path=videopath,
            type="video",
            caption=info,
            thumb_path=thumbpath,
            width=video_w,
            height=video_h,
            duration=video_info[2],
        )
