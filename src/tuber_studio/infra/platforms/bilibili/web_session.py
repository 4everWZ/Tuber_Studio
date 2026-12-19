"""Session initialization and pre-comment read state of the Bilibili HTTP adapter."""
import asyncio
import random
import re
import time

import httpx

_BV = re.compile(r"BV1[0-9A-Za-z]{9}\Z")
_AV = re.compile(r"av([1-9][0-9]{0,18})\Z", re.IGNORECASE)
BILIBILI_WEB_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)


def bilibili_web_headers(
    *,
    referer: str = "https://www.bilibili.com/",
    origin: str | None = None,
    sec_fetch_site: str = "same-site",
    sec_fetch_mode: str = "cors",
    sec_fetch_dest: str = "empty",
) -> dict[str, str]:
    """Build standard Bilibili Web client headers without synthetic fingerprints."""
    headers = {
        "User-Agent": BILIBILI_WEB_USER_AGENT,
        "Referer": referer,
        "Accept": "application/json, text/plain, */*",
        "Accept-Language": "zh-CN,zh;q=0.9",
        "sec-ch-ua": '"Google Chrome";v="131", "Chromium";v="131", "Not_A Brand";v="24"',
        "sec-ch-ua-mobile": "?0",
        "sec-ch-ua-platform": '"Windows"',
        "Sec-Fetch-Site": sec_fetch_site,
        "Sec-Fetch-Mode": sec_fetch_mode,
        "Sec-Fetch-Dest": sec_fetch_dest,
    }
    if origin:
        headers["Origin"] = origin
    return headers


class WebSessionMixin:
    def _should_bootstrap_session_cookies(self, *, force: bool = False) -> bool:
        if force:
            return True
        if self._bootstrap_session_cookies is not None:
            return bool(self._bootstrap_session_cookies)
        return not self._is_mock_transport()

    def _should_pre_comment_engage(self, *, force: bool = False) -> bool:
        if force:
            return True
        if self._pre_comment_engagement is not None:
            return bool(self._pre_comment_engagement)
        return not self._is_mock_transport()

    def _dwell_bounds(self, *, force: bool = False) -> tuple[float, float]:
        if not force and self._is_mock_transport() and self._pre_comment_engagement is not True:
            return 0.0, 0.0
        lo, hi = self._pre_comment_dwell_range
        return lo, max(lo, hi)

    def _record_video_read(self, info: dict) -> None:
        if not isinstance(info, dict):
            return
        aid = info.get("aid")
        bvid = info.get("bvid")
        cid = info.get("cid")
        if not cid:
            pages = info.get("pages") or info.get("parts")
            if isinstance(pages, list) and pages and isinstance(pages[0], dict):
                cid = pages[0].get("cid")
        entry = {
            "aid": aid,
            "bvid": bvid,
            "cid": cid,
            "duration": info.get("duration"),
        }
        now = time.monotonic()
        if bvid:
            self._recent_video_reads[str(bvid)] = (now, entry)
        if aid:
            self._recent_video_reads[f"av{aid}"] = (now, entry)

    def _recent_video_info(self, *, bvid: str | None = None, oid: str | int | None = None, fresh_seconds: float = 300.0) -> dict | None:
        now = time.monotonic()
        for key in (str(bvid or ""), f"av{oid}" if oid else ""):
            if key and key in self._recent_video_reads:
                ts, entry = self._recent_video_reads[key]
                if now - ts <= fresh_seconds:
                    return entry
        return None

    def _record_comment_read(self, oid: str | int, comment_type: int, root: str | int = "0") -> None:
        self._recent_comment_reads[(str(oid), int(comment_type), str(root or "0"))] = time.monotonic()

    def _was_comment_recently_read(
        self, oid: str | int, comment_type: int, root: str | int = "0", *, fresh_seconds: float = 120.0
    ) -> bool:
        ts = self._recent_comment_reads.get((str(oid), int(comment_type), str(root or "0")))
        return ts is not None and (time.monotonic() - ts) <= fresh_seconds

    async def ensure_session_cookies(
        self, *, force: bool = False, target_client: httpx.AsyncClient | None = None
    ) -> dict[str, str]:
        """Bootstrap official Bilibili session cookies (buvid3/buvid4/b_nut) once per session."""
        client = target_client or self.client
        is_proxy_client = target_client is not None and target_client is self._comment_proxy_client
        bootstrapped = (
            self._session_proxy_cookies_bootstrapped if is_proxy_client else self._session_cookies_bootstrapped
        )
        if not force and bootstrapped:
            return {
                name: val
                for name in ("buvid3", "buvid4", "b_nut")
                if (val := client.cookies.get(name))
            }
        if not self._should_bootstrap_session_cookies(force=force):
            return {}
        async with self._session_bootstrap_lock:
            bootstrapped = (
                self._session_proxy_cookies_bootstrapped if is_proxy_client else self._session_cookies_bootstrapped
            )
            if not force and bootstrapped:
                return {
                    name: val
                    for name in ("buvid3", "buvid4", "b_nut")
                    if (val := client.cookies.get(name))
                }
            any_succeeded = False
            home_headers = bilibili_web_headers(
                referer="https://www.bilibili.com/",
                sec_fetch_site="none",
                sec_fetch_mode="navigate",
                sec_fetch_dest="document",
            ) | {
                "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,*/*;q=0.8"
            }
            try:
                home_resp = await client.get("https://www.bilibili.com/", headers=home_headers)
                if home_resp.status_code < 500:
                    any_succeeded = True
                for cookie_name in ("b_nut", "buvid3", "buvid4"):
                    val = home_resp.cookies.get(cookie_name) or client.cookies.get(cookie_name)
                    if val and not client.cookies.get(cookie_name, domain=".bilibili.com"):
                        client.cookies.set(cookie_name, str(val), domain=".bilibili.com", path="/")
            except (httpx.HTTPError, ValueError):
                pass
            try:
                spi_resp = await client.get(
                    "/x/frontend/finger/spi",
                    headers=bilibili_web_headers(referer="https://www.bilibili.com/", origin="https://www.bilibili.com"),
                )
                if spi_resp.status_code == 200:
                    payload = spi_resp.json()
                    if isinstance(payload, dict) and payload.get("code") == 0 and isinstance(payload.get("data"), dict):
                        any_succeeded = True
                        data = payload["data"]
                        if b_3 := str(data.get("b_3") or "").strip():
                            client.cookies.set("buvid3", b_3, domain=".bilibili.com", path="/")
                        if b_4 := str(data.get("b_4") or "").strip():
                            client.cookies.set("buvid4", b_4, domain=".bilibili.com", path="/")
            except (httpx.HTTPError, ValueError, TypeError):
                pass
            if any_succeeded or any(client.cookies.get(k) for k in ("buvid3", "buvid4", "b_nut")):
                if is_proxy_client:
                    self._session_proxy_cookies_bootstrapped = True
                else:
                    self._session_cookies_bootstrapped = True
            return {
                name: val
                for name in ("buvid3", "buvid4", "b_nut")
                if (val := client.cookies.get(name))
            }

    async def _prepare_comment_engagement(
        self,
        *,
        oid: str | int,
        comment_type: int = 1,
        root: str = "0",
        bvid: str | None = None,
        cid: str | int | None = None,
        duration: float | None = None,
        force: bool = False,
    ) -> dict[str, object]:
        """Run genuine pre-comment watch heartbeat, thread readback, and bounded human dwell."""
        if not self._should_pre_comment_engage(force=force):
            return {"engaged": False, "heartbeat_sent": False, "comment_page_fetched": False, "dwell_seconds": 0.0}
        await self.ensure_session_cookies(force=force)
        heartbeat_sent = False
        comment_page_fetched = False
        kind = int(comment_type)
        root_id = str(root or "0")

        if kind == 1:
            cached = self._recent_video_info(bvid=bvid, oid=oid)
            resolved_bvid = bvid or (cached.get("bvid") if cached else None)
            resolved_cid = cid or (cached.get("cid") if cached else None)
            resolved_duration = duration if duration is not None else (cached.get("duration") if cached else None)
            if not resolved_cid:
                try:
                    info = await self._video(resolved_bvid or f"av{oid}")
                    resolved_bvid = info.get("bvid") or resolved_bvid
                    pages = info.get("pages") or []
                    resolved_cid = info.get("cid") or (pages[0].get("cid") if pages and isinstance(pages[0], dict) else None)
                    resolved_duration = info.get("duration") if resolved_duration is None else resolved_duration
                except (httpx.HTTPError, ValueError):
                    pass
            if resolved_cid:
                played_time = random.randint(15, 45)
                if isinstance(resolved_duration, (int, float)) and resolved_duration >= 2:
                    max_play = max(1, min(45, int(resolved_duration) - 1))
                    min_play = min(15, max_play)
                    played_time = random.randint(min_play, max_play)
                referer = (
                    f"https://www.bilibili.com/video/{resolved_bvid}/"
                    if resolved_bvid and _BV.fullmatch(str(resolved_bvid))
                    else "https://www.bilibili.com/"
                )
                hb_data = {
                    "aid": str(oid),
                    "cid": str(resolved_cid),
                    **({"bvid": str(resolved_bvid)} if resolved_bvid and _BV.fullmatch(str(resolved_bvid)) else {}),
                    **({"mid": self._uid} if self._uid else {}),
                    **({"csrf": self._csrf} if self._csrf else {}),
                    "played_time": played_time,
                    "realtime": played_time,
                    "start_ts": max(0, int(time.time()) - played_time),
                    "type": 3,
                    "sub_type": 0,
                    "play_type": 0,
                    "dt": 2,
                }
                try:
                    resp = await self.client.post(
                        "/x/click-interface/web/heartbeat",
                        headers={"Origin": "https://www.bilibili.com", "Referer": referer},
                        data=hb_data,
                    )
                    if resp.status_code == 200:
                        heartbeat_sent = True
                except (httpx.HTTPError, ValueError):
                    pass

        if not self._was_comment_recently_read(oid, kind, root_id):
            try:
                if root_id == "0":
                    await self._get_payload("/x/v2/reply", {"oid": oid, "type": kind, "pn": 1, "ps": 20, "sort": 2})
                else:
                    await self._get_payload(
                        "/x/v2/reply/reply", {"oid": oid, "type": kind, "root": root_id, "pn": 1, "ps": 20}
                    )
                self._record_comment_read(oid, kind, root_id)
                comment_page_fetched = True
            except (httpx.HTTPError, ValueError):
                pass

        lo, hi = self._dwell_bounds(force=force)
        dwell_seconds = 0.0
        if hi > 0:
            dwell_seconds = random.uniform(lo, hi)
            if dwell_seconds > 0:
                await asyncio.sleep(dwell_seconds)
        return {
            "engaged": True,
            "heartbeat_sent": heartbeat_sent,
            "comment_page_fetched": comment_page_fetched,
            "dwell_seconds": dwell_seconds,
        }
