"""映射前准备媒体，隔离物理资源并持久保存外部写入意图。"""

import asyncio
import logging
import re
import ssl
from dataclasses import asdict
from tempfile import TemporaryFile
from time import time

import httpx

from adp.media_uploader import ADPMediaUploader
from core.logging import HTTPQueryFilter
from core.media_errors import MediaError
from wecom.api_client import WeComAPI
from wecom.media import WeComMedia
from wecom.sender import WeComSender


class MediaRequestFilter(HTTPQueryFilter):
    """隐藏企微查询及内置 COS 对象地址，保留可排查的主机。"""

    def filter(self, record):
        super().filter(record)
        record.msg = re.sub(r"(https://[a-z0-9.-]+\.cos\.[a-z0-9-]+\.myqcloud\.com)/[^\s\"]+",
                            r"\1/[REDACTED]", record.msg, flags=re.I)
        return True


class MediaPreparation:
    """维护单应用资源边界，数据库提交与外部 PUT 使用明确的先后顺序。"""

    def __init__(self, gateway, sender, *, http=None, credentials=None):
        """独立连接池与资源额度，出站传输可在测试中注入。"""
        self.config, self.store, self.events = gateway.config, gateway.store, gateway.events
        self._capacity = asyncio.Semaphore(self.config.inbound_media_tasks)
        self._owned = http is None
        # 先校验 CAM 再分配连接。官方素材地址与 COS 地址都禁止跟随重定向。
        self.uploader = ADPMediaUploader(self.config, http, credentials)
        if self._owned:
            context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
            context.load_default_certs()
            limits = httpx.Limits(max_connections=self.config.inbound_media_tasks,
                                  max_keepalive_connections=self.config.inbound_media_tasks)
            http = httpx.AsyncClient(trust_env=False, follow_redirects=False, timeout=15,
                                    transport=httpx.AsyncHTTPTransport(verify=context, retries=0, limits=limits))
            self.uploader.http = http
        self.http = http
        self.wecom = WeComMedia(http, sender.api if isinstance(sender, WeComSender) else WeComAPI(self.config, http),
                                self.config.inbound_media_max_mib * 1024 * 1024)
        self._filter = MediaRequestFilter()
        logging.getLogger("httpx").addFilter(self._filter)

    async def aclose(self):
        """所有调度任务退出后，释放连接及日志过滤器。"""
        try:
            if self._owned:
                await self.http.aclose()
        finally:
            logging.getLogger("httpx").removeFilter(self._filter)

    async def prepare(self, record):
        """文件只在有界准备窗口内存活，重启从本地台账重新确认原对象。"""
        try:
            async with asyncio.timeout(self.config.inbound_media_timeout_seconds), self._capacity:
                asset = await self.store.asset(record["message_key"])
                if asset is not None:
                    return await self._recover(record, asset)
                with TemporaryFile(mode="w+b") as file:
                    return await self._upload(record, file)
        except TimeoutError:
            raise MediaError("media_prepare_timeout") from None
        except OSError:
            raise MediaError("media_temp_unavailable") from None

    async def _recover(self, record, asset):
        """只检查已登记的对象，任何无法确认的恢复均不执行新的 PUT。"""
        if asset["state"] not in {"UPLOAD_INTENT", "READY"} or asset["expires_at"] <= int(time()):
            raise MediaError("media_resource_unavailable")
        try:
            await self.uploader.verify_public(asset)
        except MediaError as exc:
            if asset["state"] == "UPLOAD_INTENT":
                raise MediaError("cos_upload_unknown", provider_code=exc.provider_code) from None
            raise
        if asset["state"] == "UPLOAD_INTENT":
            await self.store.complete_asset(record["message_key"], ready=True)
        return asset

    async def _upload(self, record, file):
        """下载并校验后先登记对象，再 PUT、匿名回读并标记可用。"""
        self.events.emit("media.download.started", record)
        media = await self.wecom.download(record, file)
        self.events.emit("media.download.completed", record, attributes={"size_bytes": media.size_bytes})
        grant = await self.uploader.credential(media.extension, record["msg_type"] == "image")
        asset = {**asdict(media), "bucket": grant.bucket, "object_key": grant.object_key, "url": grant.url,
                 "expires_at": int(time()) + self.config.cos_retention_days * 86400}
        await self.store.insert_asset(record, asset)
        self.events.emit("media.upload.started", record)
        try:
            await self.uploader.upload(grant, file, media.size_bytes, media.mime_type)
        except MediaError as error:
            if error.code == "cos_upload_rejected":
                await self.store.complete_asset(record["message_key"], ready=False)
            raise
        await self.uploader.verify_public(asset)
        await self.store.complete_asset(record["message_key"], ready=True)
        self.events.emit("media.upload.completed", record, attributes={"size_bytes": media.size_bytes})
        return asset
