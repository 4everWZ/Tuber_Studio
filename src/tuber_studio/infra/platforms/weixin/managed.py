"""Operator-initiated pairing over a private, deployment-owned Unix socket."""

import re

import httpx

from tuber_studio.core.social import Login, SessionExpired

from ..social_http import SocialHTTP, TransportError, required


class ManagedWechaty:
    def __init__(self, socket: str):
        self.socket = socket

    def client(self):
        return SocialHTTP(httpx.AsyncHTTPTransport(uds=self.socket, trust_env=False))

    async def control(self, action: str, session: dict):
        fields = {k: session[k] for k in ("ticket", "confirm") if k in session}
        status, body = await self.client().request("POST", f"http://localhost/{action}", data=fields)
        if status in (409, 410):
            raise SessionExpired
        if status != 200:
            raise TransportError("微信宿主暂不可用")
        return body

    async def pair(self, previous: dict) -> Login | dict:
        if previous and not previous.get("managed"):
            raise SessionExpired
        body = await self.control("pair", previous)
        ticket = required(body, "ticket")
        if previous and previous.get("ticket") != ticket:
            raise SessionExpired
        local = {"managed": True, "ticket": ticket}
        if body.get("account_id"):
            if not previous.get("confirm"):
                raise SessionExpired
            return {**local, "account_id": required(body, "account_id"), "token": required(body, "token")}
        if body.get("confirm"):
            local["confirm"] = required(body, "confirm")
            name = str(body.get("name") or "未设置昵称")[:64]
            return Login(
                state="pending", session=local,
                reason=f"手机已登录「{name}」。确认是专用普通微信号后再点「检查验证状态」完成连接，账号不对请取消。",
            )
        qr = body.get("qr", "")
        if qr and (len(qr) > 1024 or not re.fullmatch(r"https://login\.(?:weixin\.qq\.com|wechat\.com)/l/[\w=.-]+", qr)):
            raise TransportError("微信登录地址无效")
        return Login(
            state="pending", session=local, qr_url=qr,
            reason="用专用微信扫码并在手机确认，再检查验证状态。" if qr else "宿主正在获取二维码，请稍后检查验证状态。",
        )
