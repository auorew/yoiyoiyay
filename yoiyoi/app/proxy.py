"""Proxy module"""

import asyncio
import random
import ssl

# typing for type hints
from typing import Iterable, Optional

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


def parse_proxy_table(content: bytes) -> list[tuple[str, str, str, str]]:
    """Returns (scheme, ip, port, country_code) for HTTPS-capable HTTP proxies.

    Header-driven, so it handles both the new 7-column layout
    (IP:Port | Protocol | Code | Country | Anonymity | Https | Last Checked)
    and the old 8-column one (IP | Port | Code | Country | Anonymity | Google | Https | Checked).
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


class ProxyManager:
    def __init__(self, static_url: Optional[str] = None):
        self.active: Optional[str] = None
        self.is_static: bool = False
        if static_url is not None:
            self.active = str(static_url)
            self.is_static = True
        self.pool: list = []
        self.log: structlog.BoundLogger = log.bind(service="proxy_manager")
        self._lock = asyncio.Lock()
        self.request_attempts: int = 0

    async def rotate(self):
        """Thread-safe rotation. Does nothing if proxy is static."""
        if self.is_static:
            return self.active

        async with self._lock:
            self.request_attempts += 1
            if self.pool:
                self.active = self.pool.pop()
                self.log.info("Proxy rotated.", new_proxy=self.active)
            else:
                self.active = None
                self.log.warning("Proxy pool empty. Continuing without proxy.")
            return self.active

    def reset_attempts(self):
        """Resets counter after a successful request."""
        self.request_attempts = 0

    def update_pool(self, new_proxies: set):
        """Job calls this to add fresh tested proxies."""
        if self.is_static:
            return
        new_items = [p for p in new_proxies if p not in self.pool and p != self.active]
        self.pool.extend(new_items)

    def invalidate(self):
        """Clears the active proxy if it fails."""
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
    ):
        self.country = set(country) if country else None
        self.timeout = timeout
        self.limit = limit
        self.working_proxy = set()
        self.proxy_list = set()
        self.log: structlog.BoundLogger = log.bind(service="proxy_getter")
        self._semaphore = None

    @property
    def semaphore(self):
        if self._semaphore is None:
            self._semaphore = asyncio.Semaphore(self.limit)
        return self._semaphore

    async def get(self):
        self._semaphore = None

        self.log.debug("Clearing working proxy and proxy list...")
        self.working_proxy.clear()
        self.proxy_list.clear()

        self.log.debug("Getting new proxies...")
        await self.get_proxy()

        self.log.debug("Returning new proxies...")
        return self.working_proxy

    def get_sync_wrapper(self) -> set:
        return asyncio.run(self.get())

    async def test_proxy(
        self,
        proxy_protocol: str,
        proxy_addr: str,
        proxy_port: str | int,
    ):
        async with self.semaphore:
            try:
                proxy = f"{proxy_protocol}://{proxy_addr}:{proxy_port}"
                async with httpx.AsyncClient(
                    timeout=self.timeout,
                    proxy=proxy,
                ) as shared_client:
                    if (
                        main_response := await shared_client.get(
                            random.choice(self.test_links),
                            headers=get_fake_headers(),
                        )
                    ) and main_response.is_error:
                        raise httpx.RequestError("Tiktok: Couldn't reach")
                    self.working_proxy.add(proxy)
                    self.proxy_list.add(proxy)
                    return
            except (
                ValueError,
                ssl.SSLError,
                httpx.ProxyError,
                httpx.ConnectError,
                httpx.ConnectTimeout,
                httpx.ReadError,
                httpx.ReadTimeout,
                httpx.RemoteProtocolError,
                httpx.RequestError,
            ):
                return
            except Exception as ex:
                self.log.warning(
                    "Test proxy exception. %s: %s.",
                    ex.__class__.__name__,
                    ex,
                )
                return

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
        try:
            async with asyncio.TaskGroup() as tg:
                for scheme, ip, port, country in variants:
                    if not self.country or country in self.country:
                        tg.create_task(self.test_proxy(scheme, ip, port))
        except Exception as ex:
            self.log.warning(
                "Proxy testing failed. %s: %s.", ex.__class__.__name__, ex, exc_info=True
            )


proxy_manager = ProxyManager(static_url=bot_settings.proxy_url)
proxy_getter = ProxyGetter(country=PROXY_CID, timeout=PROXY_TIMEOUT, limit=PROXY_LIMIT)
