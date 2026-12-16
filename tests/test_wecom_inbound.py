"""通过可信合成回调验证新增入站、持久化和 ADP 协议行为。"""

import asyncio
import base64
import json
import sqlite3
import tempfile
import time
import unittest
from contextlib import ExitStack, closing
from dataclasses import replace
from hashlib import sha256
from pathlib import Path
from unittest.mock import patch
from xml.sax.saxutils import escape

import httpx
from fastapi.testclient import TestClient

from adp.async_client import AsyncADPClient
from adp.media_uploader import ADPMediaUploader
from api.app import create_app
from application.media_prepare import MediaPreparation
from application.wecom_worker import GatewayWorker
from core.config import ChatConfig
from core.models import ChatError
from storage.messages import message_key
from storage.maintenance import check_database, has_message_history
from storage.schema import DDL_V1, DDL_V2, SCHEMA_VERSION, initialize_schema
from storage.sqlite_store import MessageStore, read_messages
from wecom.crypto import WeComCrypto
from wecom.media import WeComMedia
from wecom.models import InboundMessage
from wecom.reply_plan import TextBlock, reply_plan


# 1x1 PNG，文件结构和原始内容与伪装的 PNG 刻意区分。
PNG = base64.b64decode("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+aH9sAAAAASUVORK5CYII=")
COS_URL = "https://fixture-123456789.cos.ap-guangzhou.myqcloud.com/%2Fpublic/probe-object"
PIC_URL = "https://images.example.test/original%2Fimage.png?sig=synthetic%2Bproof&order=A%2Fb"


class InboundTests(unittest.TestCase):
    """使用正式路由、工作线程与 SQLite，只隔离外部 HTTP。"""

    def setUp(self):
        """准备应用和完全合成的密钥与平台地址。"""
        temporary = self.enterContext(tempfile.TemporaryDirectory())
        root = Path(temporary)
        self.config = ChatConfig("fake-key", "local", gateway_enabled=True, corp_id="wwfixture",
            agent_id=1, callback_token="fixturetoken", adp_application="inbound-fixture",
            encoding_aes_key=base64.b64encode(b"z" * 32).decode().rstrip("="),
            notification_mode="simulated", log_enabled=False, database_file=str(root / "gateway.sqlite3"),
            session_file=str(root / "session.json"))
        self.app = create_app()
        self.requests = []
        self.media_steps = []
        self.captured = {}
        self.captured_mimes = {}
        self.file_access = 200
        self.hold_download = None
        self.download_entered = None
        self.adp_check = None
        self.echo_pic_url = False
        self.adp_reply_image = None
        self.adp_reply_text = "收到"
        self.adp_failure = None
        self.media_bodies = {"fixture-image": (PNG, "image/png"), "fixture-file": (b"%PDF-1.4\n%%EOF\n", "application/pdf")}

    def provider(self, request):
        """交付正式 V2 SSE 结构并检查调用仅命中期望的 API。"""
        self.assertEqual(request.url.path, "/adp/v2/chat")
        payload = json.loads(request.content)
        self.requests.append(payload)
        if self.adp_check is not None:
            self.adp_check()
        if self.adp_failure == "unknown":
            return httpx.Response(502)
        if self.adp_failure == "rejected":
            event = {"Type": "error", "Error": {"Code": 400, "Message": PIC_URL}}
            return httpx.Response(200, content=f"event: error\ndata: {json.dumps(event)}\n\n",
                                  headers={"Content-Type": "text/event-stream"})
        reply = [{"Type": "text", "Text": self.adp_reply_text}]
        if self.echo_pic_url:
            reply = [{"Type": "text", "Text": f"收到图片 {PIC_URL}"},
                     {"Type": "image", "Image": {"Url": PIC_URL}}]
        elif self.adp_reply_image:
            reply.append({"Type": "image", "Image": {"Url": self.adp_reply_image}})
        result = {"Type": "response.completed", "Response": {"Status": "success",
            "ConversationId": payload["ConversationId"], "Messages": [{"Type": "reply", "Contents": reply}]}}
        return httpx.Response(200, content=f"event: response.completed\ndata: {json.dumps(result)}\n\n",
                              headers={"Content-Type": "text/event-stream"})

    def start(self, *, lifespan=None):
        """启动现有整条网关，所有外部访问使用测试传输。"""
        client = httpx.AsyncClient(transport=httpx.MockTransport(self.provider))
        self.addCleanup(lambda: asyncio.run(client.aclose()))
        self.enterContext(patch("api.app.load_config", return_value=self.config))
        self.enterContext(patch("api.app.AsyncADPClient", side_effect=lambda c: AsyncADPClient(c, http_client=client)))
        if self.config.inbound_media_enabled:
            self.enterContext(patch("api.app.cam_credentials", return_value=("cam-id", "cam-key", "")))
            media_http = httpx.AsyncClient(transport=httpx.MockTransport(self.media_provider))
            self.addCleanup(lambda: asyncio.run(media_http.aclose()))
            self.enterContext(patch("api.app.MediaPreparation", side_effect=lambda gateway, sender, credentials:
                MediaPreparation(gateway, sender, http=media_http, credentials=credentials)))
        test_client = TestClient(self.app)
        return self.enterContext(test_client) if lifespan is None else lifespan.enter_context(test_client)

    def enable_media(self, **changes):
        """使用有限额和假授权的完整入站模式。"""
        self.config = replace(self.config, wecom_app_secret="fake-wecom-secret",
            inbound_media_enabled=True, cos_allow_public_read=True, cos_bot_biz_id="12345",
            cos_region="ap-guangzhou", **changes)

    async def media_provider(self, request):
        """模拟官方企微、临时凭据及匿名 COS GET，断言各请求的实际线路。"""
        path = request.url.path
        if path == "/cgi-bin/gettoken":
            self.media_steps.append(("token", None))
            return httpx.Response(200, json={"errcode": 0, "access_token": "synthetic-token", "expires_in": 7200})
        if path == "/cgi-bin/media/get":
            self.assertEqual(request.url.params["access_token"], "synthetic-token")
            media_id = request.url.params["media_id"]
            self.media_steps.append(("download", media_id))
            if self.hold_download is not None:
                self.download_entered.set()
                await self.hold_download.wait()
            data, mime = self.media_bodies[media_id]
            return httpx.Response(200, content=data, headers={"Content-Type": mime})
        if request.url.host == "lke.tencentcloudapi.com":
            credentials = json.loads(request.content)
            self.media_steps.append(("credential", credentials))
            extension = credentials["FileType"]
            suffix = f"-{len(self.media_steps)}.{extension}"
            now = int(time.time())
            return httpx.Response(200, json={"Response": {
                "Bucket": "fixture-123456789", "Region": "ap-guangzhou", "Type": "cos",
                "UploadPath": f"/public/probe-object{suffix}", "UploadUrl": COS_URL + suffix,
                "FileUrl": COS_URL + suffix + "?q-signature=secret-example", "StartTime": now - 1,
                "ExpiredTime": now + 100, "Credentials": {
                    "TmpSecretId": "temporary-id", "TmpSecretKey": "temporary-key", "Token": "temporary-token"}}})
        self.assertEqual(request.url.host, "fixture-123456789.cos.ap-guangzhou.myqcloud.com")
        if request.method == "PUT":
            self.media_steps.append(("put", path))
            self.assertEqual(request.headers["x-cos-forbid-overwrite"], "true")
            self.assertEqual(request.headers["x-cos-security-token"], "temporary-token")
            self.captured[path] = await request.aread()
            self.captured_mimes[path] = request.headers["content-type"]
            return httpx.Response(200)
        self.media_steps.append(("public", path))
        self.assertNotIn("authorization", request.headers)
        self.assertFalse(request.url.query)
        return httpx.Response(self.file_access, content=self.captured.get(path, b""))

    def post(self, client, kind, fields, msg_id="42", sender="fixture"):
        """发送现有回调协议的合成加密请求。"""
        crypto = WeComCrypto(self.config.callback_token, self.config.encoding_aes_key, self.config.corp_id)
        ts = str(int(time.time()))
        scope = f"<ToUserName>{self.config.corp_id}</ToUserName><AgentID>1</AgentID>"
        inner = (f"<xml>{scope}<FromUserName>{sender}</FromUserName><MsgType>{kind}</MsgType>"
                 f"<MsgId>{msg_id}</MsgId><CreateTime>{ts}</CreateTime>{fields}</xml>")
        enc = crypto.encrypt(inner.encode())
        query = {"timestamp": ts, "nonce": "fixture", "msg_signature": crypto.signature(enc, ts, "fixture")}
        return client.post("/wecom/callback", params=query, content=f"<xml>{scope}<Encrypt>{enc}</Encrypt></xml>")

    async def terminal(self, msg_id="42"):
        """等待真正的通知终态，避免用固定睡眠代替状态断言。"""
        key = message_key(self.config.corp_id, self.config.agent_id, msg_id)
        async with asyncio.timeout(2):
            while True:
                row = await self.app.state.wecom_gateway.store.get_async(key)
                if row and row["send_state"] in {"SEND_SIMULATED", "SEND_FAILED"}:
                    return row
                await asyncio.sleep(.01)

    def saved_pic_url(self, msg_id="42"):
        """直接核对私有列，避免诊断接口为测试暴露临时地址。"""
        with closing(sqlite3.connect(self.config.gateway_database_path)) as db:
            return db.execute("SELECT adp_state, pic_url, pic_url_invalid FROM gateway_messages WHERE msg_id = ?",
                              (msg_id,)).fetchone()

    def assert_pic_url_cleared(self, state, msg_id="42"):
        """只在失败输出状态和存在性，不回显 SQLite 中的敏感值。"""
        actual, url, invalid = self.saved_pic_url(msg_id)
        self.assertEqual((actual, url is None, invalid), (state, True, 0))

    def test_location_and_link_reach_adp_once(self):
        """位置和链接走正式回调，转交关键值且不主动请求分享地址。"""
        client = self.start()
        cases = (("location", "<Location_X>31.22</Location_X><Location_Y>121.42</Location_Y><Label>上海</Label>",
                  "31.22"), ("link", "<Title>样例</Title><Url>https://example.test/share</Url>",
                              "https://example.test/share"))
        for i, (kind, fields, expected) in enumerate(cases, 42):
            self.assertEqual(self.post(client, kind, fields, str(i)).status_code, 200)
            row = client.portal.call(self.terminal, str(i))
            self.assertEqual((row["msg_type"], row["adp_state"]), (kind, "ADP_SUCCEEDED"))
            self.assertIn(expected, self.requests[-1]["Contents"][0]["Text"])
            self.assertEqual(self.post(client, kind, fields, str(i)).status_code, 200)
        self.assertEqual(len(self.requests), 2)

    def test_pic_url_only_reaches_adp_without_legacy_resources(self):
        """默认应用通过正式回调与 V2 协议转交签名 URL，无需旧媒体资源。"""
        cam = self.enterContext(patch("api.app.cam_credentials", side_effect=AssertionError("CAM initialization")))
        media = self.enterContext(patch("api.app.MediaPreparation", side_effect=AssertionError("media initialization")))
        download = self.enterContext(patch.object(WeComMedia, "download", side_effect=AssertionError("material download")))
        upload = self.enterContext(patch.object(ADPMediaUploader, "upload", side_effect=AssertionError("COS upload")))
        credential = self.enterContext(patch.object(ADPMediaUploader, "credential", side_effect=AssertionError("COS credential")))
        self.enterContext(patch.dict("os.environ", {"ADP_COS_SECRET_ID": "", "ADP_COS_SECRET_KEY": "", "ADP_COS_TOKEN": ""}))
        self.enterContext(patch("socket.getaddrinfo", side_effect=AssertionError("unexpected DNS resolution")))
        fields = f"<PicUrl>{escape(PIC_URL)}</PicUrl>"
        with patch.object(GatewayWorker, "_schedule_adp", return_value=None):
            client = self.start()
            response = self.post(client, "image", fields)
            self.assertEqual(response.status_code, 200)
            self.assertTrue(response.content == b"", "callback must return an empty ACK")
            state, saved, invalid = self.saved_pic_url()
            self.assertTrue(saved == PIC_URL, "ACK must follow persistence of the original signed URL")
            self.assertEqual((state, invalid), ("RECEIVED", 0))
            self.assertEqual(check_database(self.config.gateway_database_path)["schema_version"], 3)
            self.assertTrue(PIC_URL not in json.dumps(read_messages(self.config)), "inspection exposed a pending URL")
            self.assertEqual(self.post(client, "image", fields, "43").status_code, 200)
            self.assert_pic_url_cleared("REJECTED_USER_BUSY", "43")

        def check_armed():
            """验证网络开始时脱敏和 ADP 出站状态均已持久提交。"""
            self.assert_pic_url_cleared("ADP_SEND_ARMED")

        self.adp_check = check_armed
        self.app.state.wecom_gateway.worker.wake()
        row = client.portal.call(self.terminal)
        self.assertEqual(row["adp_state"], "ADP_SUCCEEDED")
        self.assertEqual(row["send_state"], "SEND_SIMULATED")
        self.assertEqual((row["send_result"]["accepted_parts"], row["send_result"]["total_parts"]), (2, 2))
        self.assert_pic_url_cleared("ADP_SUCCEEDED")
        contents = self.requests[0]["Contents"]
        self.assertEqual([part["Type"] for part in contents], ["image", "custom_variables"])
        self.assertTrue(contents[0]["Image"]["Url"] == PIC_URL, "Image URL must preserve the input bytes")
        variables = dict(contents[1]["CustomVariables"])
        self.assertTrue(variables.pop("media_url") == PIC_URL, "workflow URL must preserve the input bytes")
        self.assertTrue(variables == {"media_kind": "image", "wecom_message_id": "42"}, "unexpected workflow metadata")
        self.assertTrue(reply_plan(row) == [TextBlock("收到"), TextBlock(row["completion_notice"])],
                        "unexpected image reply sequence")
        self.assertEqual(self.post(client, "image", fields).status_code, 200)
        self.assertEqual(len(self.requests), 1)
        cam.assert_not_called()
        media.assert_not_called()
        download.assert_not_called()
        upload.assert_not_called()
        credential.assert_not_called()
        self.assertEqual(self.media_steps, [])
        self.assertFalse(list(self.config.gateway_database_path.parent.rglob("*.png")))

    def test_pic_url_wins_with_legacy_media_enabled(self):
        """即使旧资源已初始化且消息有 MediaId，也不下载或访问 COS。"""
        self.enable_media(adp_attachment_mode="native_file")
        client = self.start()
        fields = f"<MediaId>fixture-image</MediaId><PicUrl>{escape(PIC_URL)}</PicUrl>"
        self.assertEqual(self.post(client, "image", fields).status_code, 200)
        row = client.portal.call(self.terminal)
        self.assertEqual((row["adp_state"], row["media_id"]), ("ADP_SUCCEEDED", "fixture-image"))
        contents = self.requests[0]["Contents"]
        self.assertTrue(contents[0]["Image"]["Url"] == PIC_URL, "legacy path overrode the PicUrl")
        self.assertTrue(contents[1]["CustomVariables"]["media_url"] == PIC_URL, "workflow URL was changed")
        self.assertEqual(self.media_steps, [])
        self.assertIsNone(client.portal.call(self.app.state.wecom_gateway.store.asset, row["message_key"]))

    def test_invalid_pic_url_uses_only_media_id_fallback(self):
        """不合法的 URL 被丢弃，完整的旧素材路径仍可转交图片。"""
        self.enable_media()
        client = self.start()
        fields = "<MediaId>fixture-image</MediaId><PicUrl>https://images.example.test:8443/image</PicUrl>"
        self.assertEqual(self.post(client, "image", fields).status_code, 200)
        row = client.portal.call(self.terminal)
        asset = client.portal.call(self.app.state.wecom_gateway.store.asset, row["message_key"])
        self.assertEqual(row["adp_state"], "ADP_SUCCEEDED")
        self.assertTrue(self.requests[0]["Contents"] == [{"Type": "image", "Image": {"Url": asset["url"]}}],
                        "fallback must only use the verified COS address")
        self.assertEqual([step for step, _ in self.media_steps], ["token", "download", "credential", "put", "public"])
        self.assert_pic_url_cleared("ADP_SUCCEEDED")

    def test_missing_and_rejected_pic_url_never_reach_adp(self):
        """区分缺失和非法值，不能由协议、端口或主机变体触发访问。"""
        client = self.start()
        cases = (
            ("absent", None), ("empty", ""), ("plain_http", "http://images.example.test/a"),
            ("file", "file:///etc/passwd"), ("userinfo", "https://viewer@images.example.test/a"),
            ("invalid_port", "https://images.example.test:no/a"), ("alternate_port", "https://images.example.test:444/a"),
            ("local_ipv4", "https://127.0.0.1/a"), ("local_ipv6", "https://[::1]/a"),
            ("obscure_ipv4", "https://127.0.0.0x01/a"), ("single_label", "https://localhost/a"),
            ("internal_dns", "https://service.cluster.local/a"), ("encoded_host", "https://service%2elocal/a"),
            ("fragment", "https://images.example.test/a#"), ("backslash", "https://images.example.test\\a"),
            ("control", "https://images.example.test/a\tb"), ("encoded_control", "https://images.example.test/%0Aimage"),
            ("long", f"https://images.example.test/{'a' * 4096}"),
        )
        for index, (label, url) in enumerate(cases, 100):
            with self.subTest(label=label):
                fields = "" if url is None else f"<PicUrl>{escape(url)}</PicUrl>"
                msg_id = str(index)
                response = self.post(client, "image", fields, msg_id)
                self.assertEqual(response.status_code, 200)
                row = client.portal.call(self.terminal, msg_id)
                code = "image_pic_url_missing" if url is None else "image_pic_url_invalid"
                self.assertEqual((row["adp_state"], row["adp_error"]["code"], row["request_id"]),
                                 ("PREPARE_FAILED", code, None))
                self.assert_pic_url_cleared("PREPARE_FAILED", msg_id)
                self.assertEqual(self.post(client, "image", fields, msg_id).status_code, 200)
        self.assertEqual(len(self.requests), 0)
        self.assertEqual(self.media_steps, [])

    def test_non_image_never_carries_pic_url(self):
        """文本只转交 Content，模型也拒绝其它类型携带图片地址。"""
        self.assertFalse(InboundMessage("wwfixture", 1, "fixture", "42", "文字", 123, pic_url=PIC_URL).valid_content())
        client = self.start()
        self.assertEqual(self.post(client, "text", f"<Content>文字</Content><PicUrl>{escape(PIC_URL)}</PicUrl>").status_code, 200)
        self.assertEqual(client.portal.call(self.terminal)["adp_state"], "ADP_SUCCEEDED")
        self.assertTrue(self.requests[0]["Contents"] == [{"Type": "text", "Text": "文字"}],
                        "text callback must only forward its text content")
        self.assert_pic_url_cleared("ADP_SUCCEEDED")

    def test_pending_pic_url_recovers_after_restart(self):
        """重启后的正式 Worker 从旧进程已提交行首次发出图片。"""
        fields = f"<PicUrl>{escape(PIC_URL)}</PicUrl>"
        with patch.object(GatewayWorker, "_schedule_adp", return_value=None), ExitStack() as lifespan:
            client = self.start(lifespan=lifespan)
            self.assertEqual(self.post(client, "image", fields).status_code, 200)
            self.assertEqual(self.post(client, "image", fields, "43", "other").status_code, 200)
            row = read_messages(self.config)[1]
            self.app.state.wecom_gateway.store.update(row["message_key"], expected_version=row["record_version"],
                adp_state="ADP_SEND_ARMED", request_id="d81f0a1b-8154-4527-9878-4625fe850838")
            self.assert_pic_url_cleared("ADP_SEND_ARMED", "43")
        self.app = create_app()
        client = self.start()
        self.assertEqual(client.portal.call(self.terminal)["adp_state"], "ADP_SUCCEEDED")
        self.assertEqual(client.portal.call(self.terminal, "43")["adp_state"], "ADP_UNKNOWN")
        self.assertEqual(len(self.requests), 1)
        self.assertTrue(self.requests[0]["Contents"][0]["Image"]["Url"] == PIC_URL, "restart lost the pending URL")

    def test_pic_url_echo_is_removed_before_notification_and_logs(self):
        """拦截供应方回显的文字和原图，避免日志、状态和企微通知泄露。"""
        path = self.config.gateway_database_path.with_name("test-gateway.log")
        self.config = replace(self.config, log_enabled=True, log_file=str(path), log_answer=True)
        self.echo_pic_url = True
        with ExitStack() as lifespan:
            client = self.start(lifespan=lifespan)
            self.assertEqual(self.post(client, "image", f"<PicUrl>{escape(PIC_URL)}</PicUrl>").status_code, 200)
            row = client.portal.call(self.terminal)
            self.assertEqual(row["adp_state"], "ADP_SUCCEEDED")
            self.assertTrue(all(isinstance(part, TextBlock) for part in reply_plan(row)))
            self.assertTrue(PIC_URL not in client.get("/healthz").text, "health check exposed a URL")
            self.assertTrue(PIC_URL not in json.dumps(read_messages(self.config)), "inspection exposed an echoed URL")
        logged = path.read_text(encoding="utf-8")
        self.assertTrue("reply.persisted" in logged, "reply persistence event was not logged")
        for output in (logged, json.dumps(row), str(reply_plan(row))):
            self.assertTrue(PIC_URL not in output and "synthetic%2Bproof" not in output, "echoed credentials leaked")

    def test_short_pic_url_signature_is_hidden_without_matching_ordinary_parameters(self):
        """孤立签名值也受保护，普通查询选项碰巧出现在回复中时可以正常展示。"""
        client = self.start()
        fields = "<PicUrl>https://images.example.test/photo?q-sign=s7&amp;format=png</PicUrl>"
        self.adp_reply_text = "图片处理完成，签名值 s7。"
        self.assertEqual(self.post(client, "image", fields).status_code, 200)
        row = client.portal.call(self.terminal)
        self.assertEqual(row["adp_state"], "ADP_SUCCEEDED")
        self.assertTrue("s7" not in json.dumps(row), "short signature value was persisted")

        self.adp_reply_text = "图片属性 format=png。"
        self.assertEqual(self.post(client, "image", fields, "43").status_code, 200)
        row = client.portal.call(self.terminal, "43")
        self.assertTrue(row["adp_result"]["text"] == self.adp_reply_text, "ordinary query option altered the reply")

    def test_normalized_adp_image_echo_never_becomes_a_reply_image(self):
        """默认端口去掉、主机改为小写的同一资源也不得触发本机图片下载。"""
        self.adp_reply_image = "https://images.example.test/PrivateImage"
        client = self.start()
        fields = "<PicUrl>https://IMAGES.example.test:443/PrivateImage</PicUrl>"
        self.assertEqual(self.post(client, "image", fields).status_code, 200)
        row = client.portal.call(self.terminal)
        self.assertEqual((row["adp_state"], row["send_state"]), ("ADP_SUCCEEDED", "SEND_SIMULATED"))
        self.assertTrue(all(isinstance(part, TextBlock) for part in reply_plan(row)))
        self.assertTrue(self.adp_reply_image not in json.dumps(row), "normalized image address was persisted")

    def test_pathless_pic_url_echo_followed_by_punctuation_is_hidden(self):
        """句末标点不应使只含地址主机的回显绕过脱敏。"""
        url = "https://images.example.test"
        client = self.start()
        self.adp_reply_text = f"图片来自 {url}."
        self.assertEqual(self.post(client, "image", f"<PicUrl>{url}</PicUrl>").status_code, 200)
        row = client.portal.call(self.terminal)
        self.assertTrue(url not in json.dumps(row), "a pathless URL was persisted")

    def test_direct_adp_rejected_or_unknown_never_falls_back(self):
        """直接路径已提交后，无论拒绝或未知都不能再走 COS 提交一次。"""
        self.enable_media()
        client = self.start()
        fields = f"<MediaId>fixture-image</MediaId><PicUrl>{escape(PIC_URL)}</PicUrl>"
        results = []
        for msg_id, failure, state in (("42", "rejected", "ADP_REJECTED"), ("43", "unknown", "ADP_UNKNOWN")):
            self.adp_failure = failure
            self.assertEqual(self.post(client, "image", fields, msg_id).status_code, 200)
            row = client.portal.call(self.terminal, msg_id)
            self.assertEqual(row["adp_state"], state)
            self.assert_pic_url_cleared(state, msg_id)
            self.assertTrue(PIC_URL not in json.dumps(row), "ADP failure exposed a URL")
            self.assertEqual(self.post(client, "image", fields, msg_id).status_code, 200)
            results.append(row["notification"])
        self.assertTrue(results[0] != results[1], "rejected and unknown require distinct notices")
        self.assertEqual(len(self.requests), 2)
        self.assertEqual(self.media_steps, [])

    def test_image_and_document_forward_via_real_protocol_and_preserve_notice(self):
        """真实网关、原字节、数据库、ADP Image、文档 URL 和末尾提示。"""
        self.enable_media()
        client = self.start()
        fixtures = (("image", "<MediaId>fixture-image</MediaId>"),
                    ("file", "<MediaId>fixture-file</MediaId><FileName>文档.pdf</FileName>"))
        for index, (kind, xml) in enumerate(fixtures, 42):
            key = str(index)
            self.assertEqual(self.post(client, kind, xml, key).status_code, 200)
            row = client.portal.call(self.terminal, key)
            self.assertEqual(row["adp_state"], "ADP_SUCCEEDED", row["adp_error"])
            asset = client.portal.call(self.app.state.wecom_gateway.store.asset, row["message_key"])
            self.assertEqual(asset["state"], "READY")
            self.assertNotIn("?", asset["url"])
            expected = self.media_bodies[f"fixture-{kind}"]
            self.assertEqual(self.captured[httpx.URL(asset["url"]).path], expected[0])
            self.assertEqual(self.captured_mimes[httpx.URL(asset["url"]).path], expected[1])
            if kind == "image":
                self.assertEqual(self.requests[-1]["Contents"], [{"Type": "image", "Image": {"Url": asset["url"]}}])
            else:
                message = self.requests[-1]["Contents"][0]["Text"]
                self.assertEqual(json.loads(message.split("\n", 1)[1])["media_url"], asset["url"])
            self.assertEqual(row["adp_result"]["text"], "收到")
            self.assertEqual(reply_plan(row), [TextBlock("收到"), TextBlock(row["completion_notice"])])
            self.assertEqual(self.post(client, kind, xml, key).status_code, 200)
        self.assertEqual([data["IsPublic"] for step, data in self.media_steps if step == "credential"], [True, False])
        self.assertEqual([step for step, _ in self.media_steps].count("token"), 1)
        self.assertEqual(len(self.requests), 2)

    def test_random_bytes_and_private_object_never_reach_adp(self):
        """伪装格式及必须登录的对象各自失败，未产生 ADP RequestId。"""
        self.enable_media()
        self.media_bodies["fake-image"] = (b"not an image", "image/png")
        self.file_access = 403
        client = self.start()
        for msg_id, media, expected in (("42", "fake-image", "invalid_media_format"),
                                        ("43", "fixture-image", "cos_public_read_unavailable")):
            self.assertEqual(self.post(client, "image", f"<MediaId>{media}</MediaId>", msg_id).status_code, 200)
            row = client.portal.call(self.terminal, msg_id)
            self.assertEqual(row["adp_state"], "PREPARE_FAILED")
            self.assertIsNone(row["request_id"])
            self.assertEqual(row["adp_error"]["code"], expected)
        self.assertEqual(self.requests, [])
        self.assertEqual([step for step, _ in self.media_steps].count("put"), 1)

    def test_voice_and_video_keep_legacy_mapping_even_with_pic_url_field(self):
        """语音和视频按原素材流程和配置转交，忽略混入的图片字段。"""
        self.enable_media(adp_attachment_mode="custom_variables")
        self.media_bodies.update({"fixture-voice": (b"#!AMR\n\x00", "audio/amr"),
                                  "fixture-video": (b"\x00\x00\x00\x10ftypisom\x00\x00\x00\x00", "video/mp4")})
        client = self.start()
        for msg_id, kind, adp_kind in (("42", "voice", "audio"), ("43", "video", "video")):
            fields = f"<MediaId>fixture-{kind}</MediaId><PicUrl>{escape(PIC_URL)}</PicUrl>"
            self.assertEqual(self.post(client, kind, fields, msg_id).status_code, 200)
            row = client.portal.call(self.terminal, msg_id)
            self.assertEqual(row["adp_state"], "ADP_SUCCEEDED")
            asset = client.portal.call(self.app.state.wecom_gateway.store.asset, row["message_key"])
            contents = self.requests[-1]["Contents"]
            self.assertEqual([part["Type"] for part in contents], ["text", "custom_variables"])
            variables = contents[1]["CustomVariables"]
            self.assertTrue((variables["media_kind"], variables["media_url"]) == (adp_kind, asset["url"]),
                            "the legacy attachment must use its verified COS address")
            self.assert_pic_url_cleared("ADP_SUCCEEDED", msg_id)
        self.assertEqual([item[1] for item in self.media_steps if item[0] == "download"], ["fixture-voice", "fixture-video"])

    def test_disabled_media_and_event(self):
        """合法媒体在未启用时收到明确反馈，系统事件没有业务任务。"""
        client = self.start()
        self.assertEqual(self.post(client, "event", "<Event>enter_agent</Event>", "41").status_code, 200)
        self.assertEqual(self.post(client, "image", "<MediaId>fixture-image</MediaId>").status_code, 200)
        row = client.portal.call(self.terminal)
        self.assertEqual((row["adp_state"], row["adp_error"]["code"]), ("PREPARE_FAILED", "media_disabled"))
        self.assertFalse(self.requests)
        self.assertIsNone(self.app.state.wecom_gateway.store.get(message_key("wwfixture", 1, "41")))

    def test_busy_while_media_prepares_and_other_employee_keeps_going(self):
        """首份素材仍在下载时拒绝同员工附件，第二位员工文本正常完成。"""
        self.enable_media(inbound_media_tasks=1)
        self.hold_download, self.download_entered = asyncio.Event(), asyncio.Event()
        client = self.start()
        first = "<MediaId>fixture-image</MediaId>"
        self.assertEqual(self.post(client, "image", first).status_code, 200)
        client.portal.call(self.download_entered.wait)
        self.assertEqual(self.post(client, "image", first, "43").status_code, 200)
        self.assertEqual(self.post(client, "image", first).status_code, 200)
        self.assertEqual(self.post(client, "text", "<Content>并发对照</Content>", "44", "another").status_code, 200)
        self.assertEqual(client.portal.call(self.terminal, "44")["adp_state"], "ADP_SUCCEEDED")
        busy = client.portal.call(self.terminal, "43")
        self.assertEqual((busy["adp_state"], busy["media_id"]), ("REJECTED_USER_BUSY", None))
        self.assertEqual(self.media_steps, [("token", None), ("download", "fixture-image")])
        client.portal.call(self.hold_download.set)
        self.assertEqual(client.portal.call(self.terminal)["adp_state"], "ADP_SUCCEEDED")
        self.assertEqual(len(self.requests), 2)

    def test_restart_recovers_upload_intent_without_new_put(self):
        """模拟 COS 已写入但未提交本地结果，重启只核查已分配对象。"""
        self.enable_media()
        url = COS_URL + "-recovery.png"
        self.captured[httpx.URL(url).path] = PNG
        with MessageStore(self.config) as store:
            record, _ = store.put_if_absent(InboundMessage("wwfixture", 1, "fixture", "42", None,
                                                           int(time.time()), "image", "fixture-image"))
            asyncio.run(store.insert_asset(record, {
                "bucket": "fixture-123456789", "object_key": "/public/probe-object-recovery.png",
                "url": url, "extension": "png", "mime_type": "image/png", "filename": "image.png",
                "size_bytes": len(PNG), "sha256": sha256(PNG).hexdigest(), "expires_at": int(time.time()) + 86400,
            }))
        client = self.start()
        self.assertEqual(client.portal.call(self.terminal)["adp_state"], "ADP_SUCCEEDED")
        self.assertEqual(self.media_steps, [("public", httpx.URL(url).path)])
        self.assertEqual(self.requests[0]["Contents"], [{"Type": "image", "Image": {"Url": url}}])

    def test_v1_migration_keeps_pending_message_and_sequence(self):
        """从正式 v1 结构升级，备份可读且自增高水位、旧标识与状态保留。"""
        path = self.config.gateway_database_path
        with closing(sqlite3.connect(path)) as db, db:
            for statement in DDL_V1:
                db.execute(statement)
            db.execute("PRAGMA user_version = 1")
            db.execute("INSERT INTO gateway_owner VALUES (1, 'wwfixture', 1, 'inbound-fixture', 'test')")
            db.execute("""INSERT INTO gateway_messages (
                id, message_key, corp_id, agent_id, user_id, send_user, conversation_id, msg_id, create_time,
                content, adp_state, send_state, admission_decision, environment, received_at, updated_at
                ) VALUES (7, 'original-key', 'wwfixture', 1, 'fixture', 'fixture', 'original-conversation',
                '7', '123', '旧消息', 'RECEIVED', 'NONE', 'ACCEPTED', 'test', 'old', 'old')""")
            db.execute("UPDATE sqlite_sequence SET seq = 19 WHERE name = 'gateway_messages'")
        for _ in range(2):
            with MessageStore(self.config) as store:
                migrated = store.get("original-key")
                self.assertEqual((migrated["msg_type"], migrated["adp_state"], migrated["content"],
                                  migrated["conversation_id"], migrated["receive_sequence"]),
                                 ("text", "RECEIVED", "旧消息", "original-conversation", 7))
        self.assertEqual(check_database(path)["schema_version"], SCHEMA_VERSION)
        (backup,) = path.parent.glob("*.v1-*.bak")
        self.assertEqual(check_database(backup)["schema_version"], 1)
        with closing(sqlite3.connect(path)) as db:
            self.assertEqual(db.execute("SELECT seq FROM sqlite_sequence WHERE name = 'gateway_messages'").fetchone(), (19,))
            self.assertEqual(db.execute("SELECT pic_url, pic_url_invalid FROM gateway_messages").fetchone(), (None, 0))

    def create_legacy_database(self, version):
        """创建正式旧结构与确定性的历史消息、自增高水位。"""
        path = self.config.gateway_database_path
        with closing(sqlite3.connect(path)) as db, db:
            for statement in {1: DDL_V1, 2: DDL_V2}[version]:
                db.execute(statement)
            db.execute(f"PRAGMA user_version = {version}")
            db.execute("INSERT INTO gateway_owner VALUES (1, 'wwfixture', 1, 'inbound-fixture', 'test')")
            db.execute("""INSERT INTO gateway_messages (
                id, message_key, corp_id, agent_id, user_id, send_user, conversation_id, msg_id, create_time,
                content, adp_state, send_state, request_id, admission_decision, environment, received_at, updated_at
                ) VALUES (7, 'old-key', 'wwfixture', 1, 'fixture', 'fixture', 'old-conversation',
                '7', '123', '旧消息', 'ADP_SEND_ARMED', 'NONE', 'd81f0a1b-8154-4527-9878-4625fe850838',
                'ACCEPTED', 'test', 'old', 'old')""")
            db.execute("UPDATE sqlite_sequence SET seq = 19 WHERE name = 'gateway_messages'")
            if version == 2:
                db.execute("UPDATE gateway_messages SET msg_type = 'image', media_id = 'fixture-image', content = NULL")
                db.execute("""INSERT INTO gateway_media_assets (message_key, bucket, object_key, url, extension,
                    mime_type, filename, size_bytes, sha256, state, uploaded_at, expires_at)
                    VALUES ('old-key', 'fixture-bucket', 'object', ?, 'png', 'image/png', 'legacy.png',
                    10, 'checksum', 'READY', 123, 456)""", (COS_URL,))
        return path

    def test_v2_migration_preserves_rows_owner_indexes_and_sequence(self):
        """原格式备份可单独查验，v3 继续使用同一资产、索引和自增高水位。"""
        path = self.create_legacy_database(2)
        old_rows = read_messages(self.config)
        with closing(sqlite3.connect(path)) as db:
            queries = ("SELECT * FROM gateway_owner", "SELECT * FROM gateway_media_assets", "PRAGMA index_list(gateway_messages)")
            original = [db.execute(query).fetchall() for query in queries]
        self.assertTrue(has_message_history(path))
        with MessageStore(self.config) as store:
            self.assertEqual(store.get("old-key"), old_rows[0])
            added, new = store.put_if_absent(InboundMessage("wwfixture", 1, "other", "42", "新消息", 123))
            self.assertTrue(new)
            self.assertEqual(added["receive_sequence"], 20)
        self.assertEqual(check_database(path)["schema_version"], 3)
        (backup,) = path.parent.glob("*.v2-*.bak")
        self.assertEqual(check_database(backup)["schema_version"], 2)
        for source in (path, backup):
            with closing(sqlite3.connect(source)) as db:
                self.assertEqual([db.execute(query).fetchall() for query in queries], original)
        self.assertEqual(read_messages(replace(self.config, database_file=str(backup))), old_rows)
        with self.assertRaises(ChatError):
            MessageStore(replace(self.config, adp_application="other-scope"))

    def test_legacy_backup_failure_leaves_database_unchanged(self):
        """两个旧版本均须先成功备份，失败时连原数据库文件头都保持不变。"""
        for version in (1, 2):
            with self.subTest(version=version):
                path = self.config.gateway_database_path.with_name(f"migration-v{version}.sqlite3")
                self.config = replace(self.config, database_file=str(path))
                path = self.create_legacy_database(version)
                before = path.read_bytes()
                with patch("storage.maintenance.os.link", side_effect=OSError("simulated backup publish failure")):
                    with self.assertRaises(ChatError) as error:
                        MessageStore(self.config)
                self.assertEqual(error.exception.code, "initialization_failed")
                self.assertTrue(path.read_bytes() == before, "failed backup modified the legacy database")
                self.assertEqual(check_database(path)["schema_version"], version)
                self.assertEqual(list(path.parent.glob("*.bak")), [])

    def test_v2_schema_change_rolls_back_if_transaction_fails(self):
        """迁移语句执行后出错时，版本和新列一起回滚，旧备份仍可用。"""
        path = self.create_legacy_database(2)

        def fail_before_commit(connection, settings):
            """注入发生在更新 user_version 之后的事务失败。"""
            initialize_schema(connection, settings)
            raise sqlite3.OperationalError("simulated failure before commit")

        with patch("storage.sqlite_store.initialize_schema", side_effect=fail_before_commit):
            with self.assertRaises(ChatError):
                MessageStore(self.config)
        self.assertEqual(check_database(path)["schema_version"], 2)
        with closing(sqlite3.connect(path)) as db:
            self.assertNotIn("pic_url", [column[1] for column in db.execute("PRAGMA table_info(gateway_messages)")])
        (backup,) = path.parent.glob("*.v2-*.bak")
        self.assertEqual(check_database(backup)["schema_version"], 2)

    def test_missing_cam_stops_before_touching_v1_database(self):
        """附件配置缺密钥时，旧数据库和自动备份目录保持原状态。"""
        self.enable_media()
        path = self.config.gateway_database_path
        with closing(sqlite3.connect(path)) as db, db:
            for statement in DDL_V1:
                db.execute(statement)
            db.execute("PRAGMA user_version = 1")
            db.execute("INSERT INTO gateway_owner VALUES (1, 'wwfixture', 1, 'inbound-fixture', 'test')")
        with patch("api.app.load_config", return_value=self.config), patch.dict(
            "os.environ", {"ADP_COS_SECRET_ID": "", "ADP_COS_SECRET_KEY": ""},
        ), self.assertRaises(ChatError) as raised:
            with TestClient(self.app):
                self.fail("missing CAM credentials should prevent startup")
        self.assertEqual(raised.exception.code, "missing_cos_cam_credentials")
        self.assertEqual(check_database(path)["schema_version"], 1)
        self.assertEqual(list(path.parent.glob("*.v1-*.bak")), [])

    def test_json_shaped_log_is_downloaded_without_treating_it_as_a_token_error(self):
        """相同字节在 API 错误与有明确附件声明的日志文件中含义不同。"""
        raw = b'{"errcode":42001,"errmsg":"worker outcome"}'
        downloader = WeComMedia(None, None, 1048576)

        async def receive(mime, disposition=""):
            """启动给定下载响应，不获取真实令牌。"""
            response = httpx.Response(200, content=raw, headers={
                "Content-Type": mime, "Content-Disposition": disposition})
            with tempfile.TemporaryFile() as file:
                result = await downloader._receive(response, file, {"msg_type": "file", "filename": None})
                file.seek(0)
                return result, file.read()

        err, written = asyncio.run(receive("application/json"))
        self.assertEqual((err, written), (42001, b""))
        log, written = asyncio.run(receive("text/plain", 'attachment; filename="report.log"'))
        self.assertEqual((log.extension, log.sha256, written), ("log", sha256(raw).hexdigest(), raw))
