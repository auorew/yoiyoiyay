"""Proxy module"""

import asyncio
import random
import ssl
import time

# typing for type hints
from typing import Iterable, Optional
from urllib.parse import urlsplit

# http requests
import httpx

# structured logging
import structlog

# parsing html
from bs4 import BeautifulSoup

# get proxy dict and constant
from yoiyoi.extra import PROXY_CID, PROXY_LIMIT, PROXY_TIMEOUT

# get fake headers
from yoiyoi.extra.request_helpers import get_fake_headers

# bot settings
from yoiyoi.extra.settings import bot_settings

log = structlog.get_logger(__name__)

COOLDOWN = 600  # seconds a bad proxy is left alone
MAX_STRIKES = 3  # for failures where the proxy port is still open
PROXY_ERRORS = (httpx.ConnectError, httpx.ConnectTimeout, httpx.ProxyError)
# present in a real video page, missing from block and captcha pages
PAGE_MARKER = "__UNIVERSAL_DATA_FOR_REHYDRATION__"


def parse_proxy_table(content: bytes) -> list[tuple[str, str, str, str]]:
    """Returns (scheme, ip, port, country_code) for HTTPS-capable HTTP proxies.

    Header-driven, so it handles both the new 7-column layout
    (IP:Port | Protocol | Code | Country | Anonymity | Https | Last Checked)
    and the old 8-column one
    (IP | Port | Code | Country | Anonymity | Google | Https | Checked)
    """
    soup = BeautifulSoup(content, "lxml")
    table = soup.select_one("div.fpl-list table")
    if table is None:
        return []
    headers = [th.get_text(strip=True).lower() for th in table.select("thead th")]

    def col(*names: str) -> int:
        for i, h in enumerate(headers):
            if h in names:
                return i
        return -1

    i_addr, i_ip, i_port = col("ip:port"), col("ip address", "ip"), col("port")
    i_proto, i_code, i_https = col("protocol"), col("code"), col("https")
    result = []
    for tr in table.select("tbody tr"):
        cells = [td.get_text(strip=True) for td in tr.find_all("td")]
        if len(cells) < len(headers):
            continue
        if i_addr >= 0:
            ip, _, port = cells[i_addr].rpartition(":")
        elif i_ip >= 0 and i_port >= 0:
            ip, port = cells[i_ip], cells[i_port]
        else:
            continue
        proto = cells[i_proto].lower() if i_proto >= 0 else "http"
        https = cells[i_https].lower() == "yes" if i_https >= 0 else False
        # we tunnel https:// targets, so we need CONNECT support + a plain HTTP proxy
        if proto == "http" and https and ip and port.isdigit():
            result.append(("http", ip, port, cells[i_code] if i_code >= 0 else ""))
    return result


async def _port_open(proxy: str) -> bool:
    url = urlsplit(proxy)
    port = url.port or {"https": 443, "socks5": 1080}.get(url.scheme, 80)
    try:
        _, writer = await asyncio.wait_for(
            asyncio.open_connection(url.hostname, port), timeout=3
        )
    except (OSError, asyncio.TimeoutError):
        return False
    writer.close()
    return True


class ProxyManager:
    def __init__(self, static_url: Optional[str] = None, disabled: bool = False):
        self.disabled: bool = disabled
        self.active: Optional[str] = None
        self.is_static: bool = False
        if not disabled and static_url is not None:
            self.active = str(static_url)
            self.is_static = True
        self.pool: list = []  # fastest first
        self.log: structlog.BoundLogger = log.bind(service="proxy_manager")
        self._lock = asyncio.Lock()
        self.request_attempts: int = 0
        self._down_until: dict = {}
        self._strikes: dict = {}
        self._exhausted = False

    def usable(self, proxy: Optional[str]) -> bool:
        if self.disabled:
            return False
        return bool(proxy) and self._down_until.get(proxy, 0) <= time.monotonic()

    def _next(self) -> Optional[str]:
        candidates = [self.active] if self.is_static else self.pool
        return next((p for p in candidates if self.usable(p)), None)

    async def pick(self) -> Optional[str]:
        """Healthy proxy to use, or None to connect directly."""
        if self.disabled:
            return None
        if self.usable(self.active):
            return self.active
        async with self._lock:
            if not self.usable(self.active):
                found = self._next()
                if not self.is_static:
                    self.active = found
                if not found and not self._exhausted:
                    self.log.warning("No usable proxy, connecting directly.")
                self._exhausted = not found
            return self.active if self.usable(self.active) else None

    async def rotate(self):
        """Moves to another healthy proxy. Does nothing if proxy is static."""
        if self.disabled or self.is_static:
            return None
        if self.is_static:
            return self.active

        async with self._lock:
            self.request_attempts += 1
            if self.active in self.pool:  # send to the back of the line
                self.pool.remove(self.active)
                self.pool.append(self.active)
            self.active = self._next()
            return self.active

    def ok(self, proxy: Optional[str]):
        self._strikes.pop(proxy, None)
        self.reset_attempts()

    async def report(self, proxy: Optional[str], exception: Exception):
        """Call after a failed request made through `proxy`."""
        if not isinstance(exception, PROXY_ERRORS) or not self.usable(proxy):
            return
        self._strikes[proxy] = self._strikes.get(proxy, 0) + 1
        if await _port_open(proxy) and self._strikes.get(proxy, 0) < MAX_STRIKES:
            return
        if not self.usable(proxy):
            return  # a parallel request got here first
        self._down_until[proxy] = time.monotonic() + COOLDOWN
        self._strikes.pop(proxy, None)
        self.log.warning(
            "Proxy marked as down.",
            proxy_host=urlsplit(proxy).hostname,  # no credentials in logs
            reason=type(exception).__name__,
            cooldown=COOLDOWN,
        )

    def reset_attempts(self):
        """Resets counter after a successful request."""
        self.request_attempts = 0

    def update_pool(self, new_proxies: Iterable[str]):
        """Job calls this with freshly tested proxies, fastest first."""
        if self.disabled:
            return
        new_items = list(new_proxies)
        # an empty refresh (e.g. sources down) keeps the old pool
        if self.is_static or not new_items:
            return
        self.pool = new_items
        for proxy in new_items:  # just passed a test, so lift any cooldown
            self._down_until.pop(proxy, None)
            self._strikes.pop(proxy, None)
        if self.active not in new_items:
            self.active = new_items[0]
        self._exhausted = False

    def invalidate(self):
        """Clears the active proxy if it fails."""
        if not self.is_static:
            self.active = None


class ProxyGetter:
    free_proxy_sources = (
        "https://www.sslproxies.org/",
        "https://free-proxy-list.net/",
    )
    test_links = (
        "https://www.tiktok.com/@osudailybanger/video/7167401459322080518",
        "https://www.tiktok.com/@jeesejuice/video/7060481973659405570",
        "https://www.tiktok.com/@perrikaryal/video/7234874564365339930",
        "https://www.tiktok.com/@reo5419233/video/7218525971639553282",
        "https://www.tiktok.com/@giftgenius/video/7323685510692523269",
        "https://www.tiktok.com/@anthonysistilli/video/7365519366001315077",
        "https://www.tiktok.com/@shonci/video/7324459656825294086",
    )

    def __init__(
        self,
        *,
        country: Optional[Iterable[str]] = None,
        timeout: float = 1,
        limit: int = 10,
        disabled: bool = False,
    ):
        self.disabled = disabled
        self.country = set(country) if country else None
        self.timeout = timeout
        self.limit = limit
        self.working_proxy: dict = {}  # proxy -> latency in seconds
        self.log: structlog.BoundLogger = log.bind(service="proxy_getter")
        self._semaphore = None

    @property
    def semaphore(self):
        if self._semaphore is None:
            self._semaphore = asyncio.Semaphore(self.limit)
        return self._semaphore

    async def get(self) -> list[str]:
        """Returns working proxies, fastest first."""
        if self.disabled:
            self.log.info("Proxy refresh skipped (disabled).")
            return []
        self._semaphore = None
        self.working_proxy.clear()

        await self.get_proxy()

        found = sorted(self.working_proxy, key=self.working_proxy.get)
        self.log.info("Proxy refresh done.", working=len(found))
        return found

    def get_sync_wrapper(self) -> list[str]:
        return asyncio.run(self.get())

    async def test_proxy(self, proxy: str):
        async with self.semaphore:
            try:
                # short connect timeout drops dead proxies, a longer read one
                # leaves time to download a whole page
                timeout = httpx.Timeout(max(self.timeout, 8), connect=self.timeout)
                async with httpx.AsyncClient(timeout=timeout, proxy=proxy) as client:
                    started = time.monotonic()
                    response = await client.get(
                        random.choice(self.test_links),
                        headers=get_fake_headers(),
                        follow_redirects=True,
                    )
                if response.status_code == 200 and PAGE_MARKER in response.text:
                    self.working_proxy[proxy] = time.monotonic() - started
            except (ValueError, ssl.SSLError, httpx.HTTPError):
                return
            except Exception as ex:
                self.log.debug("Test proxy exception. %s: %s.", type(ex).__name__, ex)

    async def get_proxy(self):
        variants = set()
        async with httpx.AsyncClient(headers=get_fake_headers()) as client:
            for source in self.free_proxy_sources:
                try:
                    page = await client.get(source, timeout=10, follow_redirects=True)
                    if page.is_error:
                        self.log.warning(
                            "Proxy source failed.",
                            source=source,
                            status=page.status_code,
                        )
                        continue
                    found = parse_proxy_table(page.content)
                except Exception as ex:
                    # one broken source must not discard the other one
                    self.log.warning(
                        "Proxy source failed. %s: %s.",
                        ex.__class__.__name__,
                        ex,
                        source=source,
                    )
                    continue
                # if this logs 0 again, the page layout changed
                self.log.info("Parsed proxy source.", source=source, found=len(found))
                variants.update(found)

        # now check every proxy (country code is variant[3], not the port)
        candidates = {
            f"{scheme}://{ip}:{port}"
            for scheme, ip, port, country in variants
            if not self.country or country in self.country
        }
        # retest what we already hold, so stale entries drop out
        if not proxy_manager.is_static:
            candidates.update(proxy_manager.pool)

        try:
            async with asyncio.TaskGroup() as tg:
                for proxy in candidates:
                    tg.create_task(self.test_proxy(proxy))
        except Exception as ex:
            self.log.warning(
                "Proxy testing failed. %s: %s.", ex.__class__.__name__, ex, exc_info=True
            )


proxy_manager = ProxyManager(
    static_url=bot_settings.proxy_url,
    disabled=bot_settings.proxy_disabled,
)
proxy_getter = ProxyGetter(
    country=PROXY_CID,
    timeout=PROXY_TIMEOUT,
    limit=PROXY_LIMIT,
    disabled=bot_settings.proxy_disabled,
)
