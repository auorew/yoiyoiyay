"""Manual inspection of every Twitter backend (focused on t.co links).

Usage:
    python record_twitter_fixtures.py 2121569300767273039 2121569300767273040
    python record_twitter_fixtures.py 2121569300767273039 -b fixtweet -b twimg
    python record_twitter_fixtures.py 2121569300767273039 -o ./twitter_dump -v

For every (tweet, backend) pair it:
  * records the RAW json each backend received (make_request / gallery-dl),
  * runs the real parser and prints the resulting Tweet (text + links),
  * simulates the t.co replacement done in process_tweet and reports
    t.co links that are still left in the text.

Everything is dumped to <out>/<tweet_id>/<backend>.{raw,tweet}.json so you
can paste the structure back here.

Test command:
    poetry run python -m yoiyoi.tools.record_twitter_fixtures \
        2119988415290921445 \
        2112161723738423495 \
        1739631430853083400 \
        2061756905278874013 \
        2052384152918589462
"""

import argparse
import asyncio
import dataclasses
import json
import re

from pathlib import Path

import structlog

from yoiyoi.services.twitter import api

TCO_RE = re.compile(r"https?://t\.co/\w+")

# backend name -> parser coroutine
BACKENDS = {
    "twimg": api.get_from_twimg_api,
    "fixtweet": api.get_from_fixtweet_api,
    "graphql": api.get_from_twitter_api,  # gallery-dl
}


def setup_logging(verbose: bool) -> None:
    import logging

    level = logging.DEBUG if verbose else logging.WARNING
    structlog.configure(
        processors=[
            structlog.contextvars.merge_contextvars,
            structlog.processors.add_log_level,
            structlog.processors.format_exc_info,
            structlog.dev.ConsoleRenderer(),
        ],
        wrapper_class=structlog.make_filtering_bound_logger(level),
    )


def jsonable(obj):
    """Best-effort conversion to something json.dumps can handle."""
    return json.loads(json.dumps(obj, default=str, ensure_ascii=False))


def decode(content: bytes | str):
    try:
        return json.loads(content)
    except (ValueError, TypeError):
        return content.decode(errors="replace") if isinstance(content, bytes) else content


class Recorder:
    """Wraps api.make_request and api.get_info_from_twitter_graphql
    so the raw upstream payloads can be saved."""

    def __init__(self):
        self.raw: list[dict] = []
        self._make_request = api.make_request
        self._graphql = api.get_info_from_twitter_graphql

    def install(self):
        async def make_request(url, *args, **kwargs):
            response = await self._make_request(url, *args, **kwargs)
            self.raw.append(
                {
                    "url": url,
                    "params": kwargs.get("params"),
                    "status": getattr(response, "status_code", None),
                    "body": decode(response.content) if response else None,
                }
            )
            return response

        async def graphql(tweet_id):
            data = await self._graphql(tweet_id)
            self.raw.append({"url": "gallery-dl", "body": jsonable(data)})
            return data

        api.make_request = make_request
        api.get_info_from_twitter_graphql = graphql

    def reset(self):
        self.raw = []


def simulate_replacement(tweet: api.Tweet) -> tuple[str, list[str]]:
    """Same replacement as process_tweet, without touching the network."""
    text = tweet.rawContent or ""
    for link in tweet.links or []:
        if link.tcourl:
            text = text.replace(link.tcourl, link.url)
    return text, TCO_RE.findall(text)


def describe(tweet: api.Tweet) -> None:
    print(f"  user:     @{tweet.user.username if tweet.user else None}")
    print(f"  media:    {len(tweet.media or [])} item(s)")
    print(f"  quote:    {tweet.quotedTweet.url if tweet.quotedTweet else None}")
    print(f"  rawContent: {tweet.rawContent!r}")
    print(f"  t.co in rawContent: {TCO_RE.findall(tweet.rawContent or '')}")
    print(f"  links ({len(tweet.links or [])}):")
    for link in tweet.links or []:
        print(
            f"    - tcourl={link.tcourl!r}\n"
            f"      url={link.url!r}\n"
            f"      text={link.text!r} indices={link.indices}"
        )
    replaced, left = simulate_replacement(tweet)
    print(f"  after replacement: {replaced!r}")
    print(f"  t.co LEFT OVER:    {left or 'none'}")


async def run_one(tweet_id: int, name: str, out: Path, rec: Recorder) -> None:
    print(f"\n=== tweet {tweet_id} | backend: {name} ===")
    rec.reset()
    try:
        tweet = await BACKENDS[name](tweet_id)
    except Exception as ex:  # keep going, we want to see every backend
        print(f"  EXCEPTION: {type(ex).__name__}: {ex}")
        tweet = None

    (out / f"{name}.raw.json").write_text(
        json.dumps(jsonable(rec.raw), indent=2, ensure_ascii=False), encoding="utf-8"
    )

    if not tweet:
        print("  -> no tweet returned (see raw dump for what the API sent)")
        return

    (out / f"{name}.tweet.json").write_text(
        json.dumps(jsonable(dataclasses.asdict(tweet)), indent=2, ensure_ascii=False),
        encoding="utf-8",
    )
    describe(tweet)


async def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("tweet_ids", nargs="+", type=int)
    parser.add_argument(
        "-b",
        "--backend",
        action="append",
        choices=sorted(BACKENDS),
        help="backend to test (repeatable). Default: all",
    )
    parser.add_argument(
        "-o", "--out", type=Path, default=Path("yoiyoi/test/twitter_fixtures")
    )
    parser.add_argument("-v", "--verbose", action="store_true")
    args = parser.parse_args()

    setup_logging(args.verbose)
    rec = Recorder()
    rec.install()

    for tweet_id in args.tweet_ids:
        out = args.out / str(tweet_id)
        out.mkdir(parents=True, exist_ok=True)
        for name in args.backend or BACKENDS:
            await run_one(tweet_id, name, out, rec)

    print(f"\nDumps saved to: {args.out.resolve()}")


if __name__ == "__main__":
    asyncio.run(main())
