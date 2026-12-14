"""通过可信合成回调验证新增入站、持久化和 ADP 协议行为。"""

import asyncio
import base64
import json
import sqlite3
import tempfile
import time
import unittest
from contextlib import closing
from dataclasses import replace
from hashlib import sha256
from pathlib import Path
from unittest.mock import patch

import httpx
from fastapi.testclient import TestClient

from adp.async_client import AsyncADPClient
from api.app import create_app
from application.media_prepare import MediaPreparation
from core.config import ChatConfig
from core.models import ChatError
from storage.messages import message_key
from storage.maintenance import check_database
from storage.schema import DDL_V1, SCHEMA_VERSION
from storage.sqlite_store import MessageStore
from wecom.crypto import WeComCrypto
from wecom.media import WeComMedia
from wecom.models import InboundMessage
from wecom.reply_plan import TextBlock, reply_plan


# 1x1 PNG，文件结构和原始内容与伪装的 PNG 刻意区分。
PNG = base64.b64decode("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+aH9sAAAAASUVORK5CYII=")
COS_URL = "https://fixture-123456789.cos.ap-guangzhou.myqcloud.com/%2Fpublic/probe-object"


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
        self.media_bodies = {"fixture-image": (PNG, "image/png"), "fixture-file": (b"%PDF-1.4\n%%EOF\n", "application/pdf")}

    def provider(self, request):
        """交付正式 V2 SSE 结构并检查调用仅命中期望的 API。"""
        self.assertEqual(request.url.path, "/adp/v2/chat")
        payload = json.loads(request.content)
        self.requests.append(payload)
        result = {"Type": "response.completed", "Response": {"Status": "success",
            "ConversationId": payload["ConversationId"], "Messages": [
                {"Type": "reply", "Contents": [{"Type": "text", "Text": "收到"}]}]}}
        return httpx.Response(200, content=f"event: response.completed\ndata: {json.dumps(result)}\n\n",
                              headers={"Content-Type": "text/event-stream"})

    def start(self):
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
        return self.enterContext(TestClient(self.app))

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
