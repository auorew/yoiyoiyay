"""Dump real Pixiv illust_detail and ugoira queue responses for offline fixtures.

Fixtures that already exist on disk are skipped. Use --force to re-record them.
"""

import argparse
import asyncio
import json

from pathlib import Path

from pixivpy_async import AppPixivAPI, PixivClient

from yoiyoi.extra.requests import make_request
from yoiyoi.extra.settings import bot_settings

OUT_DIR = Path(__file__).parent.parent / "test" / "pixiv_fixtures"

IDS = [
    102228556,
    101498636,
    102990564,
    153111479,
    138099676,
    137086072,
    152730420,
    153099099,
    153071800,  # 20 images
    152914235,  # 5 images
]

UGOIRA_QUEUE_URL = "https://ugoira.com/api/illusts/queue"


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


def fixture_path(illust_id: int) -> Path:
    return OUT_DIR / f"{illust_id}.json"


async def fetch_ugoira_response(illust_id: int) -> dict:
    resp = await make_request(
        UGOIRA_QUEUE_URL,
        headers={"Content-Type": "application/json"},
        referer="https://ugoira.com/",
        data=json.dumps({"text": str(illust_id)}).encode("utf-8"),
    )
    return {
        "status_code": resp.status_code if resp else None,
        "text": resp.text if resp else None,
    }


async def record_illust(aapi: AppPixivAPI, illust_id: int) -> dict:
    detail = await aapi.illust_detail(illust_id)
    illust = getattr(detail, "illust", None)

    payload = {
        "id": illust_id,
        "error": to_serializable(getattr(detail, "error", None)),
        "illust": to_serializable(illust),
    }
    if illust and getattr(illust, "type", None) == "ugoira":
        payload["ugoira_response"] = await fetch_ugoira_response(illust_id)
    return payload


def write_fixture(illust_id: int, payload: dict) -> Path:
    path = fixture_path(illust_id)
    path.write_text(json.dumps(payload, indent=2, ensure_ascii=False), encoding="utf-8")
    return path


async def main(force: bool = False) -> None:
    OUT_DIR.mkdir(parents=True, exist_ok=True)

    ids = [i for i in IDS if force or not fixture_path(i).exists()]
    for illust_id in IDS:
        if illust_id not in ids:
            print(f"Skipped {fixture_path(illust_id)} (already exists)")

    if not ids:
        print("Nothing to record.")
        return

    async with PixivClient() as client:
        aapi = AppPixivAPI(client=client)
        await aapi.login(refresh_token=bot_settings.px_refresh)

        for illust_id in ids:
            payload = await record_illust(aapi, illust_id)
            print(f"Saved {write_fixture(illust_id, payload)}")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--force",
        action="store_true",
        help="re-record fixtures that already exist",
    )
    args = parser.parse_args()
    asyncio.run(main(force=args.force))
