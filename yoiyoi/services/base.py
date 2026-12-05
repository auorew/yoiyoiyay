"""Base module for services"""

import asyncio
import gc

from abc import ABC, abstractmethod
from contextlib import ExitStack
from dataclasses import dataclass
from pathlib import Path
from typing import AsyncGenerator, Optional

# structured logging
import structlog

# yt-dlp
import yt_dlp

# telegram core bot api
from telegram import (
    InputFile,
    InputMediaDocument,
    InputMediaPhoto,
    InputMediaVideo,
    Update,
)

# telegram constants
from telegram.constants import MediaGroupLimit as MGL
from telegram.constants import ParseMode as PM

# proxy
from yoiyoi.app.proxy import proxy_manager

# bot constants and cache dir
from yoiyoi.bot import CACHE_DIR, MAX_REQUEST_SIZE, MAX_VIDEO_SIZE

# bot formatters
from yoiyoi.bot.formatters import esc, make_file_name, make_thumb_name

# bot processors
from yoiyoi.bot.processors import (
    create_thumbnail,
    process_image,
    process_thumbnail,
    process_video,
)

# bot senders
from yoiyoi.bot.senders import reply_media_group, send_error

# database table
from yoiyoi.db.models import Chat

# retry proxy max tries
from yoiyoi.extra import RETRY_PROXY_MAX_TRIES

# get fake headers
from yoiyoi.extra.request_helpers import get_fake_headers

# http requests
from yoiyoi.extra.requests import save_file

# settings
from yoiyoi.extra.settings import bot_settings

# file utils
from yoiyoi.extra.utils import delete_files, move_file

# service helpers
from yoiyoi.services.helpers import get_yt_cookies_stream

# Link namedtuple
from yoiyoi.services.namedtuples import Link

# setup logger
log = structlog.get_logger(__name__)

ytdlp_opts_base = {
    # extractor settings
    "extractor_args": {
        "youtube": {
            "player_client": [
                "web",
                "web_safari",
                # "web_embedded",
                # "web_music",
                # "web_creator",
                "mweb",
                "tv",
                # "tv_downgraded",
            ],
            "skip": ["android_vr", "ios"],
        },
        "youtubepot-bgutilhttp": {
            "base_url": [bot_settings.pot_provider],
        },
    },
    # `<?` = "keep formats whose size is unknown" (YouTube DASH usually has only
    # filesize_approx, so a plain `[filesize<N]` rejected every format)
    "format": (
        f"bv*[vcodec^=avc1][filesize<?{MAX_VIDEO_SIZE}][filesize_approx<?{MAX_VIDEO_SIZE}]"
        f"+ba[ext=m4a]"
        f"/b[filesize<?{MAX_VIDEO_SIZE}][filesize_approx<?{MAX_VIDEO_SIZE}]"
        f"/bv*+ba/b"
    ),
    "max_filesize": MAX_VIDEO_SIZE,
    # memory unlimited
    "postprocessors": [
        {
            "key": "FFmpegVideoConvertor",
            "preferedformat": "mp4",  # Note the spelling: 'preferedformat'
        }
    ],
    "merge_output_format": "mp4",
    ## memory limiting
    # "buffersize": 1024 * 16,
    # "noresizebuffer": True,
    # "http_chunk_size": 1024 * 1024,
    # "concurrent_fragment_downloads": 4,
    ## metadata limiting
    # "noplaylist": True,
    # "noprogress": True,
    ## additional
    "ignore_no_formats_error": True,
    "nocheckcertificate": True,
    ## other settings
    # "quiet": True,
    "js_runtimes": {"deno": {}},
    "remote_components": ["ejs:github"],
}


# yt-dlp "profiles": the same video can expose different formats depending on
# which clients / cookies are used, so extraction and download must agree.
YTDLP_PROFILES = ("nocookies", "cookies")
YTDLP_DEFAULT_PROFILE = "cookies"


def ytdlp_profile_opts(profile: str) -> dict:
    """yt-dlp overrides for a profile ("cookies" == previous behaviour)."""
    if profile == "nocookies":
        # Signed-out + yt-dlp's default clients (tv/visionos) return full https
        # DASH up to 1440p, while the cookie-compatible clients get SABR-only.
        # Keep the PO token provider settings, drop the player_client override.
        return {
            "cookiefile": None,
            "extractor_args": {
                k: v
                for k, v in ytdlp_opts_base["extractor_args"].items()
                if k != "youtube"
            },
        }
    return {"cookiefile": get_yt_cookies_stream(bot_settings)}


def get_ytdlp_proxy() -> Optional[str]:
    """Same proxy rule as the extraction step, so IP-bound URLs/PO tokens match."""
    if proxy_manager.active and proxy_manager.request_attempts <= RETRY_PROXY_MAX_TRIES:
        return proxy_manager.active
    return None


@dataclass
class MediaItem:
    path: Path
    type: str  # 'video', 'photo'
    caption: str = ""
    thumb_path: Optional[Path] = None
    orig_path: Optional[Path] = None
    width: int = 0
    height: int = 0
    duration: int = 0


class SenderError(Exception):
    def __init__(self, message: str, telegram_message: str):
        super().__init__(message)
        self.message = message
        self.telegram_message = telegram_message


class BaseSender(ABC):
    SERVICE: str = ""

    def __init__(self, update: Update, link: Link, chat: Chat):
        if self.SERVICE is None or self.SERVICE == "":
            raise NotImplementedError(
                f"Class {self.__class__.__name__} must define a 'SERVICE' attribute."
            )

        self.update: Update = update
        self.link: Link = link
        self.chat: Chat = chat
        self.update_id: int = update.update_id
        self.caption_above = bool(self.link.action and self.link.action.get("top"))

        # setup storage
        self.storage_dir: Path = Path(CACHE_DIR / str(self.update_id))
        self.storage_dir.mkdir(parents=True, exist_ok=True)
        self.storage: set = set()

        # error message
        self.error: str = f"This {self.SERVICE} content({self.link.link})"
        self.telegram_error: str = (
            f"[*This {esc(self.SERVICE)} content*]({self.link.link})"
        )

        # sender logger
        self.log: structlog.BoundLogger = log.bind(service=self.SERVICE)

    @abstractmethod
    async def get_media_generator(self) -> AsyncGenerator[MediaItem, None]:
        """Yields MediaItem objects one by one."""
        pass

    async def run(self):
        """Main entry point."""
        try:
            generator = self.get_media_generator()
            await self._send_batched(generator)

        except SenderError as error:
            self.log.error(
                "SenderError in %s: %r.",
                self.__class__.__name__,
                error.message,
                # more info
                chat=self.chat,
                storage=self.storage,
            )
            await send_error(
                self.update,
                f"{self.telegram_error} {error.telegram_message}",
                do_quote=not self.chat.delete_link,
            )

        except Exception as exception:
            self.log.error(
                "Error in %s: %r.",
                self.__class__.__name__,
                exception,
                exc_info=True,
                # more info
                chat=self.chat,
                storage=self.storage,
            )
            await send_error(
                self.update,
                f"{self.telegram_error} crashed the bot unexpectedly\\.",
                do_quote=not self.chat.delete_link,
            )
        finally:
            self._cleanup()

    async def download_helper(
        self,
        url: str,
        headers: Optional[dict] = None,
        filename="",
        to_ext="",
        ytdlp_format: Optional[str] = None,
        ytdlp_profile: str = YTDLP_DEFAULT_PROFILE,
        **kwargs,
    ):
        """Orchestrates the download and processing flow."""
        # downloading
        if self._is_youtube_or_hls(url):
            filepath = await self._download_youtube(
                url, headers, ytdlp_format, ytdlp_profile
            )
        else:
            filepath = await self._download_direct(url, headers, **kwargs)

        if not filepath or not filepath.exists():
            return None, None

        # renaming
        if filename:
            target_path = Path(filename)
            if not target_path.suffix:
                filename = f"{filename}{filepath.suffix}"
            new_filepath = filepath.with_name(filename)
            filepath.rename(new_filepath)
            filepath = new_filepath

        # saving
        self.storage.add(filepath)

        # processing
        procpath = await self._process_media(filepath, to_ext)

        # returning
        return procpath, filepath

    async def prepare_thumbnail(
        self,
        thumb: Optional[str] = None,
        videopath: Optional[Path] = None,
        headers: Optional[dict] = None,
        video_width: Optional[int] = None,
        video_height: Optional[int] = None,
        crop: bool = False,
    ) -> Optional[Path]:
        """Prepares a Telegram-compliant native JPEG thumbnail."""
        thumbfile = None

        if thumb:
            try:
                raw_thumb, _ = await self.download_helper(thumb, headers=headers)
                if raw_thumb and raw_thumb.exists():
                    thumbfile = raw_thumb
            except Exception as exception:
                self.log.warning(
                    "Failed to download thumbnail from %s: %r.", thumb, exception
                )

        if not thumbfile and videopath and videopath.exists():
            try:
                self.log.info("Extracting thumbnail from video %s...", videopath.name)
                thumbfile = await create_thumbnail(videopath)
                if thumbfile:
                    self.storage.add(thumbfile)
            except Exception as exception:
                self.log.warning(
                    "Failed to create thumbnail from video %s: %r.",
                    videopath.name,
                    exception,
                )

        if not thumbfile or not thumbfile.exists():
            self.log.warning("No thumbnail available for %s.", videopath)
            return None

        proc_thumb = await process_thumbnail(
            thumbfile,
            video_width=video_width,
            video_height=video_height,
            crop=crop,
        )
        if not proc_thumb or not proc_thumb.exists():
            self.log.warning("Failed to process thumbnail %s.", thumbfile)
            return None

        self.storage.add(proc_thumb)

        base_name = videopath.name if videopath else proc_thumb.name
        thumbname = await make_thumb_name(base_name, proc_thumb)
        final_thumbpath = self.storage_dir / thumbname

        if proc_thumb != final_thumbpath:
            final_thumbpath = move_file(proc_thumb, final_thumbpath)
            self.storage.discard(proc_thumb)
            self.storage.add(final_thumbpath)

        return final_thumbpath

    # helpers

    async def _send_batched(self, generator: AsyncGenerator[MediaItem, None]):
        """Processes items in chunks with automatic memory flushing."""
        batch_items = []
        current_media_size = 0
        current_doc_size = 0

        async for item in generator:
            if not item.path.exists():
                self.log.info("Item doesn't exist!", item=item)
                for file in item.path.parent.iterdir():
                    if file.is_file():
                        self.log.debug(file.name)
                continue
            # get sizes
            item_media_size = item.path.stat().st_size
            item_doc_size = item.orig_path.stat().st_size if item.orig_path else 0

            # if reached any limit then flush
            if (
                (len(batch_items) >= MGL.MAX_MEDIA_LENGTH)
                or ((current_media_size + item_media_size) > MAX_REQUEST_SIZE)
                or ((current_doc_size + item_doc_size) > MAX_REQUEST_SIZE)
            ):
                if batch_items:
                    await self._process_and_flush(batch_items)
                    batch_items.clear()
                    current_media_size = 0
                    current_doc_size = 0

            # add otherwise
            batch_items.append(item)
            # accumulate sizes
            current_media_size += item_media_size
            current_doc_size += item_doc_size

        if batch_items:
            await self._process_and_flush(batch_items)

    async def _process_and_flush(self, items):
        """Opens files, sends to Telegram, and closes everything immediately."""
        with ExitStack() as stack:
            media_group = []
            doc_group = []

            for idx, item in enumerate(items):
                media_handle = stack.enter_context(item.path.open("rb"))
                input_media = InputFile(
                    media_handle,
                    filename=item.path.name,
                    attach=True,
                    read_file_handle=False,
                )

                thumb_handle = input_thumb = None
                if item.thumb_path and item.thumb_path.exists():
                    thumb_handle = stack.enter_context(item.thumb_path.open("rb"))
                    input_thumb = InputFile(
                        thumb_handle,
                        filename=item.thumb_path.name,
                        attach=True,
                        read_file_handle=False,
                    )

                caption = item.caption if idx == 0 else None

                # Build Telegram objects
                if item.type == "video":
                    media_group.append(
                        InputMediaVideo(
                            media=input_media,
                            thumbnail=input_thumb,
                            caption=caption,
                            parse_mode=PM.HTML,
                            width=item.width,
                            height=item.height,
                            duration=item.duration,
                            show_caption_above_media=self.caption_above,
                        )
                    )
                else:
                    media_group.append(
                        InputMediaPhoto(
                            media=input_media,
                            caption=caption,
                            parse_mode=PM.HTML,
                            show_caption_above_media=self.caption_above,
                        )
                    )

                if item.orig_path:
                    doc_handle = stack.enter_context(item.orig_path.open("rb"))
                    input_doc = InputFile(
                        doc_handle,
                        filename=item.orig_path.name,
                        attach=True,
                        read_file_handle=False,
                    )
                    doc_group.append(
                        InputMediaDocument(
                            media=input_doc,
                            thumbnail=input_thumb,
                            parse_mode=PM.HTML,
                            disable_content_type_detection=True,
                        )
                    )

            self.log.info("Sending media group...")
            if self.update.effective_message and (
                post := await reply_media_group(
                    self.update.effective_message,
                    media=media_group,
                    do_quote=not self.chat.delete_link,
                )
            ):
                self.log.info("Sent media group.")
                self.sent_any = True
                if not doc_group:
                    return
                self.log.info("Sending document group...")
                if await reply_media_group(
                    post[0],
                    media=doc_group,
                    do_quote=True,
                ):
                    self.log.info("Sent document group.")
        # Force garbage collector first to release any pyvips or image file locks/handles
        gc.collect()

        for item in items:
            try:
                item.path.unlink(missing_ok=True)
                if item.thumb_path:
                    item.thumb_path.unlink(missing_ok=True)
                if item.orig_path:
                    item.orig_path.unlink(missing_ok=True)
                # Remove from the global set so _cleanup doesn't try again
                self.storage.discard(item.path)
                if item.thumb_path:
                    self.storage.discard(item.thumb_path)
                if item.orig_path:
                    self.storage.discard(item.orig_path)
            except Exception as exception:
                self.log.warning("Incremental cleanup failed: %r.", exception)

        # Force garbage collector again
        gc.collect()

    def _is_youtube_or_hls(self, url: str) -> bool:
        if any(url.lower().endswith(ext) for ext in [".jpg", ".jpeg", ".png", ".webp"]):
            return False

        return any(x in url for x in [".m3u8", "googlevideo.com"]) or (
            "youtube.com" in url or "youtu.be" in url
        )

    async def _download_youtube(
        self,
        url: str,
        headers: Optional[dict],
        ytdlp_format: Optional[str] = None,
        ytdlp_profile: str = YTDLP_DEFAULT_PROFILE,
    ) -> Optional[Path]:
        """Downloads (and merges DASH video+audio) with yt-dlp.

        With `ytdlp_format` the URL is a watch URL and yt-dlp does the whole job,
        including chunked googlevideo requests that avoid throttling.
        """
        self.log.debug(
            "Entered yt-dlp download",
            url=url,
            format=ytdlp_format,
            profile=ytdlp_profile,
        )
        loop = asyncio.get_running_loop()

        # Attempt 1: given URL; Attempt 2: source link (only if it differs)
        targets = [("direct", url)]
        source = url if "googlevideo.com" not in url else self.link.link
        if source != url:
            targets.append(("fallback", source))

        for number, (name, target_url) in enumerate(targets, start=1):
            try:
                dest_tmpl = str(self.storage_dir / f"{self.update_id}_yt_{name}.%(ext)s")
                self.log.debug("Attempt %s: %s download", number, name, url=target_url)
                opts = {
                    **ytdlp_opts_base,
                    "outtmpl": dest_tmpl,
                    **ytdlp_profile_opts(ytdlp_profile),
                    "proxy": get_ytdlp_proxy(),
                }
                if ytdlp_format:
                    # let yt-dlp use its own per-client headers
                    opts["format"] = ytdlp_format
                else:
                    opts["http_headers"] = headers or get_fake_headers()

                with yt_dlp.YoutubeDL(opts) as ydl:
                    info = await loop.run_in_executor(
                        None,
                        lambda: ydl.extract_info(target_url, download=True),
                    )
                    # final path after merge/postprocessing
                    if downloads := info.get("requested_downloads"):
                        dest = Path(downloads[0]["filepath"])
                    else:
                        dest = Path(ydl.prepare_filename(info))
                self.log.debug("Attempt %s returned path: %s", number, dest)
                if dest.exists() and dest.stat().st_size > 0:
                    self.log.info("Attempt %s successful", number, path=dest.name)
                    return dest
            except Exception as exception:
                self.log.warning(f"Attempt {number} failed: {exception}")
        return None

    async def _download_direct(self, url, headers, **kwargs) -> Optional[Path]:
        """Handles standard file downloads."""
        if not (temppath := await save_file(url, headers=headers, **kwargs)):
            return None

        if not (filename := await make_file_name(self.SERVICE, url, temppath)):
            return None

        return move_file(temppath, self.storage_dir / filename)

    async def _process_media(self, filepath: Path, to_ext: str = "") -> Path:
        """Decides whether to process as image or video."""
        ext = filepath.suffix.lower()

        if ext in {".jpg", ".jpeg", ".png", ".webp"}:
            procpath = await process_image(filepath, to_ext)
            if procpath and Path(procpath) != filepath:
                final_path = move_file(procpath, self.storage_dir / f"RE_{procpath.name}")
                self.storage.add(final_path)
                return Path(final_path)

        if ext in {".mp4", ".mov", ".mkv", ".webm"}:
            processed_video = await process_video(filepath)
            if processed_video:
                final_path = Path(processed_video)
                if final_path != filepath:
                    self.storage.add(final_path)
                return final_path

        return filepath

    def _cleanup(self):
        """Deletes all tracked files and the directory."""
        # Force garbage collector first to release any file locks/handles
        gc.collect()

        self.log.debug(
            "Cleaning up storage for update %s: %s.",
            self.update_id,
            self.storage,
        )
        try:
            delete_files(self.storage)
        except Exception as exception:
            self.log.warning("Cleanup: failed to delete files: %r.", exception)

        try:
            if self.storage_dir.exists():
                self.storage_dir.rmdir()
        except Exception as exception:
            self.log.warning("Could not remove storage directory: %r.", exception)

        # Force garbage collector again
        gc.collect()
