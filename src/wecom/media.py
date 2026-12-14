"""使用官方临时素材下载接口流式获取企微入站附件。"""

import asyncio
import hashlib
import json
from dataclasses import dataclass
from email.message import Message
from threading import Event

import httpx

from core.media_errors import MediaError
from .api_client import WECOM_API, WeComProtocolError
from .media_format import identify
from .models import valid_media_id


_TOKEN_REJECTED = {40014, 42001}
_GONE = {40007, 41006}


@dataclass(frozen=True)
class DownloadedMedia:
    """摘要基于原始附件的实际字节，扩展名和 MIME 经本地检查。"""

    extension: str
    mime_type: str
    filename: str
    size_bytes: int
    sha256: str


class WeComMedia:
    """下载使用单独的连接额度，发送与下载复用同一应用 Token。"""

    def __init__(self, http, api, max_bytes):
        self.http, self.api, self.max_bytes = http, api, max_bytes

    async def download(self, record, file):
        """仅明确 Token 失效时重新读取一次，其他失败通知用户处理。"""
        media_id = record["media_id"]
        if not valid_media_id(media_id):
            raise MediaError("missing_media_reference")
        rejected = None
        try:
            async with asyncio.timeout(30):
                for _ in range(2):
                    token = await self.api.access_token(rejected_token=rejected)
                    if isinstance(token, tuple):
                        raise MediaError("media_token_failed", provider_code=token[1])
                    async with self.http.stream(
                        "GET", WECOM_API + "/cgi-bin/media/get",
                        params={"access_token": token, "media_id": media_id},
                        follow_redirects=False, headers={"Accept-Encoding": "identity"},
                    ) as response:
                        result = await self._receive(response, file, record)
                    if isinstance(result, DownloadedMedia):
                        return result
                    if result not in _TOKEN_REJECTED:
                        raise MediaError("media_expired" if result in _GONE else "media_download_rejected",
                                         provider_code=result)
                    rejected = token
        except (httpx.HTTPError, TimeoutError, WeComProtocolError):
            raise MediaError("media_download_failed") from None
        raise MediaError("media_token_failed")

    async def _receive(self, response, file, record):
        """限量读取，先识别企微错误响应，再校验素材字节和内容类型。"""
        if response.status_code != 200 or response.headers.get("Content-Encoding", "identity") != "identity":
            raise MediaError("media_download_failed", provider_code=response.status_code)
        mime = response.headers.get("Content-Type", "").partition(";")[0].strip().lower()
        disposition = Message()
        disposition["Content-Disposition"] = response.headers.get("Content-Disposition", "")
        is_attachment = disposition.get_content_disposition() == "attachment" and bool(disposition.get_filename())
        json_response = mime in {"application/json", "application/problem+json"} and not is_attachment
        maximum = 65536 if json_response else self.max_bytes
        declared = response.headers.get("Content-Length")
        if declared and (not declared.isascii() or not declared.isdecimal() or len(declared) > 12
                         or int(declared) > maximum):
            raise MediaError("media_size_limit")
        checksum, size = hashlib.sha256(), 0
        async for chunk in response.aiter_bytes(65536):
            size += len(chunk)
            if size > maximum:
                raise MediaError("media_size_limit")
            file.write(chunk)
            checksum.update(chunk)
        if not size or declared and size != int(declared):
            raise MediaError("media_download_failed")
        file.seek(0)
        head = file.read(64)
        if json_response or not is_attachment and head.lstrip().startswith(b"{") and size <= 65536:
            file.seek(0)
            try:
                data = json.loads(file.read(65536))
                if isinstance(data, dict) and type(data.get("errcode")) is int:
                    file.seek(0)
                    file.truncate()
                    return data["errcode"]
            except (UnicodeError, ValueError):
                pass
            if json_response:
                raise MediaError("media_download_rejected")
        name = (record["filename"] or disposition.get_filename() or "").replace("\\", "/").rsplit("/", 1)[-1]
        # 格式识别可能扫描整份文本。取消时必须等待扫描释放文件，资源名额由外层持有。
        stop = Event()
        check = asyncio.create_task(asyncio.to_thread(identify, file, size, record["msg_type"], name, mime, stop.is_set))
        try:
            extension, actual, filename = await asyncio.shield(check)
        except asyncio.CancelledError:
            stop.set()
            # 内外两层总超时可先后取消；在扫描释放文件和工作位前屏蔽再次取消。
            while not check.done():
                try:
                    await asyncio.shield(check)
                except asyncio.CancelledError:
                    continue
                except MediaError:
                    break
            if not check.cancelled():
                check.exception()
            raise
        return DownloadedMedia(extension, actual, filename, size, checksum.hexdigest())
