"""企业微信 API JSON 协议及应用级 Token 共用缓存。"""

import asyncio
import json
from time import monotonic


WECOM_API = "https://qyapi.weixin.qq.com"


class WeComProtocolError(Exception):
    """仅传递安全原因，不包含URL、凭据或供应方原始正文。"""

    def __init__(self, code, *, http_status=None):
        """保留HTTP状态供逐图诊断使用，不附带响应正文。"""
        self.code = code
        self.http_status = http_status
        super().__init__(code)


class WeComAPI:
    """共享一个应用的发送、素材下载和 Token 刷新协调。"""

    def __init__(self, config, http):
        """调用方持有 HTTP 客户端，缓存的有效期以单调时钟计算。"""
        self.config, self.http = config, http
        self._token = None
        self._expires = 0.0
        self._token_lock = asyncio.Lock()

    async def json(self, method, path, *, params, payload=None, files=None):
        """有界消费官方JSON响应；HTTP非200或畸形正文不当成功。"""
        async with self.http.stream(method, WECOM_API + path, params=params, json=payload, files=files,
                                    follow_redirects=False) as response:
            if response.status_code != 200:
                raise WeComProtocolError("http_error", http_status=response.status_code)
            body = bytearray()
            async for chunk in response.aiter_bytes():
                if len(body) + len(chunk) > 65536:
                    raise WeComProtocolError("response_resource_limit")
                body.extend(chunk)
            try:
                data = json.loads(body)
            except (ValueError, UnicodeError):
                raise WeComProtocolError("invalid_response") from None
            # 官方素材成功响应可仅含 type/media_id/created_at，错误才保证 errcode。
            if isinstance(data, dict) and path == "/cgi-bin/media/upload" and "errcode" not in data:
                if data.get("type") == "image" and isinstance(data.get("media_id"), str) and data["media_id"]:
                    data["errcode"] = 0
            if not isinstance(data, dict) or type(data.get("errcode")) is not int:
                raise WeComProtocolError("invalid_response")
            return data

    async def access_token(self, *, rejected_token=None):
        """按应用缓存Token；并发发现旧Token失效时只由一个任务刷新。"""
        async with self._token_lock:
            if self._token and monotonic() < self._expires and (rejected_token is None or self._token != rejected_token):
                return self._token
            if rejected_token == self._token:
                self._token, self._expires = None, 0.0
            data = await self.json("GET", "/cgi-bin/gettoken",
                                    params={"corpid": self.config.corp_id, "corpsecret": self.config.wecom_app_secret})
            if data["errcode"] != 0:
                return None, data["errcode"]
            token, seconds = data.get("access_token"), data.get("expires_in")
            if (not isinstance(token, str) or not token or len(token.encode("utf-8")) > 512
                    or any(ord(c) < 32 for c in token) or type(seconds) is not int or not 0 < seconds <= 86400):
                raise WeComProtocolError("invalid_token_response")
            self._token = token
            self._expires = monotonic() + seconds - min(30, seconds / 10)
            return token
