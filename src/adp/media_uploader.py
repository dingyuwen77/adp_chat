"""ADP 内置 COS 的凭据申请、单次 PUT 与公开 URL 完整性核验。"""

import asyncio
import hashlib
import json
import os
import re
from dataclasses import dataclass, field
from time import time
from urllib.parse import urlencode, urlsplit, urlunsplit

import httpx

from core.media_errors import MediaError
from core.models import ChatError
from .cos_protocol import HOST, _resource, cos_signature, tc3


def cam_credentials():
    """在打开消息库之前验证必需的 CAM 参数。"""
    secret_id, secret_key, token = (os.environ.get(name, "") for name in (
        "ADP_COS_SECRET_ID", "ADP_COS_SECRET_KEY", "ADP_COS_TOKEN"))
    if not secret_id.strip() or not secret_key.strip():
        raise ChatError("config", "missing_cos_cam_credentials", "启用附件入站需要腾讯云 CAM SecretId 和 SecretKey。")
    return secret_id, secret_key, token


@dataclass(frozen=True)
class UploadGrant:
    """仅当前上传任务持有临时密钥，台账只含 bucket、key 和匿名 URL。"""

    bucket: str
    object_key: str
    url: str = field(repr=False)
    upload_url: str = field(repr=False)
    headers: dict = field(repr=False)


class ADPMediaUploader:
    """只使用 ADP 返回并校验过的内置 COS 域名和对象路径。"""

    def __init__(self, config, http, credentials=None):
        """CAM 授权独立于应用 AppKey，生产凭据只从进程环境加载。"""
        self.config, self.http = config, http
        self.secret_id, self.secret_key, self.token = credentials or cam_credentials()

    async def credential(self, extension, image):
        """按官方对话图片与实时文件场景申请指定后缀的独立授权。"""
        now = int(time())
        body = json.dumps({"BotBizId": self.config.cos_bot_biz_id, "FileType": extension,
                           "IsPublic": image, "TypeKey": "realtime"}, separators=(",", ":")).encode()
        headers = tc3(body, self.secret_id, self.secret_key, self.config.cos_region, now, self.token)
        try:
            async with asyncio.timeout(15), self.http.stream(
                "POST", f"https://{HOST}/", content=body, headers=headers, follow_redirects=False,
            ) as response:
                if response.status_code != 200:
                    raise MediaError("cos_credential_http", provider_code=response.status_code)
                data = bytearray()
                async for chunk in response.aiter_bytes():
                    data.extend(chunk)
                    if len(data) > 65536:
                        raise MediaError("cos_credential_invalid")
            return self._grant(json.loads(data)["Response"])
        except (httpx.HTTPError, TimeoutError):
            raise MediaError("cos_credential_unavailable") from None
        except (ValueError, TypeError, AttributeError, KeyError):
            raise MediaError("cos_credential_invalid") from None

    @staticmethod
    def _grant(value):
        """签名当前分配的对象，拒绝非 COS、过期及跨对象 URL。"""
        if error := value.get("Error"):
            code = error.get("Code")
            if not isinstance(code, str) or not re.fullmatch(r"[A-Za-z][A-Za-z0-9.]{0,100}", code):
                code = None
            raise MediaError("cos_credential_rejected", provider_code=code)
        credentials = value["Credentials"]
        if (value["Type"] != "cos" or not all(
            isinstance(credentials[name], str) and credentials[name] and len(credentials[name]) < 8192
            and credentials[name].isascii() and all(32 < ord(c) < 127 for c in credentials[name])
            for name in ("TmpSecretId", "TmpSecretKey", "Token")
        )):
            raise ValueError("credentials")
        now = int(time())
        start, end = value.get("StartTime", now), value["ExpiredTime"]
        if type(start) is not int or type(end) is not int or not start <= now < end:
            raise ValueError("grant time")
        bucket, key = value["Bucket"], value["UploadPath"]
        upload = _resource(bucket, value["Region"], key, value.get("UploadUrl"))
        address = _resource(bucket, value["Region"], key, value.get("FileUrl") or upload)
        url = urlunsplit(urlsplit(address)._replace(query=""))
        headers = {"x-cos-forbid-overwrite": "true"}
        if not urlsplit(upload).query:
            signature = cos_signature("PUT", upload, credentials, max(start, now - 10), min(end, now + 600))
            headers.update({"Authorization": urlencode(signature, safe=";"),
                            "x-cos-security-token": credentials["Token"]})
        return UploadGrant(bucket, key, url, upload, headers)

    async def upload(self, grant, file, size, mime):
        """PUT 原字节一次。断连保留未知结果，不能盲目分配新对象。"""
        file.seek(0)

        async def chunks():
            """顺序发送限量小块，文件由调用方持续持有到上传结束。"""
            while chunk := file.read(65536):
                yield chunk

        try:
            async with asyncio.timeout(45), self.http.stream(
                "PUT", grant.upload_url, content=chunks(), follow_redirects=False,
                headers={**grant.headers, "Content-Length": str(size), "Content-Type": mime},
            ) as response:
                status = response.status_code
                if status == 200:
                    return
                code = "cos_upload_unknown" if status >= 500 or status in (408, 409) else "cos_upload_rejected"
                raise MediaError(code, provider_code=status)
        except (httpx.HTTPError, TimeoutError, OSError):
            raise MediaError("cos_upload_unknown") from None

    async def verify_public(self, asset):
        """匿名流式 GET 回读原字节，只允许相同大小和摘要。"""
        checksum, size = hashlib.sha256(), 0
        try:
            async with asyncio.timeout(30), self.http.stream(
                "GET", asset["url"], follow_redirects=False, headers={"Accept-Encoding": "identity", "Cookie": ""},
            ) as response:
                if response.status_code != 200 or response.headers.get("Content-Encoding", "identity") != "identity":
                    raise MediaError("cos_public_read_unavailable", provider_code=response.status_code)
                async for chunk in response.aiter_bytes(65536):
                    size += len(chunk)
                    if size > asset["size_bytes"]:
                        raise MediaError("cos_integrity_mismatch")
                    checksum.update(chunk)
        except (httpx.HTTPError, TimeoutError):
            raise MediaError("cos_public_read_unavailable") from None
        if size != asset["size_bytes"] or checksum.hexdigest() != asset["sha256"]:
            raise MediaError("cos_integrity_mismatch")
