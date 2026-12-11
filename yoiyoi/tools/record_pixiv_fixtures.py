"""Dump real Pixiv illust_detail and ugoira queue responses for offline fixtures."""

import asyncio
import json

from pathlib import Path

from pixivpy_async import AppPixivAPI, PixivClient

from yoiyoi.extra.requests import make_request
from yoiyoi.extra.settings import bot_settings

OUT_DIR = Path(__file__).parent / "pixiv_fixtures"
IDS = [
    102228556,
    101498636,
    102990564,
    153111479,
    138099676,
    137086072,
    152730420,
    153099099,
]


def to_serializable(obj):
    if isinstance(obj, (str, int, float, bool)) or obj is None:
        return obj
    if isinstance(obj, dict):
        return {k: to_serializable(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [to_serializable(x) for x in obj]
    if hasattr(obj, "__dict__"):
        return {k: to_serializable(v) for k, v in vars(obj).items()}
    return str(obj)


async def main():
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    async with PixivClient() as client:
        aapi = AppPixivAPI(client=client)
        await aapi.login(refresh_token=bot_settings.px_refresh)

        for illust_id in IDS:
            detail = await aapi.illust_detail(illust_id)
            payload = {
                "id": illust_id,
                "error": to_serializable(getattr(detail, "error", None)),
                "illust": to_serializable(getattr(detail, "illust", None)),
            }

            illust = getattr(detail, "illust", None)
            if illust and getattr(illust, "type", None) == "ugoira":
                resp = await make_request(
                    "https://ugoira.com/api/illusts/queue",
                    headers={"Content-Type": "application/json"},
                    referer="https://ugoira.com/",
                    data=json.dumps({"text": str(illust_id)}).encode("utf-8"),
                )
                payload["ugoira_response"] = {
                    "status_code": resp.status_code if resp else None,
                    "text": resp.text if resp else None,
                }

            out_file = OUT_DIR / f"{illust_id}.json"
            out_file.write_text(
                json.dumps(payload, indent=2, ensure_ascii=False), encoding="utf-8"
            )
            print(f"Saved {out_file}")


if __name__ == "__main__":
    asyncio.run(main())
