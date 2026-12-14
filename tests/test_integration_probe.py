"""探针入口及外部协议的确定性模拟测试。"""

import base64
import json
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

import httpx
from fastapi.testclient import TestClient

# 探针保留独立源码入口，已有正式 wheel 不需要包含该工具。
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))

from integration_probe.adp import ADP, _file_list, workflow_output
from integration_probe.cos import COS, _resource
from integration_probe.evidence import Evidence
from integration_probe.fixtures import fixture, generate
from integration_probe.wecom import create_app
from wecom.crypto import WeComCrypto


class ProbeTests(unittest.IsolatedAsyncioTestCase):
    """以临时目录隔离报告，并阻止任何真实接口调用。"""

    def setUp(self):
        """准备本测试实例专用的证据目录。"""
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.evidence = Evidence(temp.name, 'test')

    def observations(self):
        """从实际落盘的 JSON 报告取回证据。"""
        self.evidence.report()
        return json.loads((self.evidence.path / 'report.json').read_text(encoding='utf8'))

    def test_fixtures_and_default_matrix(self):
        """无平台连接也能生成样本和 NOT_TESTED 矩阵。"""
        directory = self.evidence.path / 'fixtures'
        rows = generate(directory, ('txt', 'pdf', 'zip', 'wav', 'log'))
        self.assertTrue(all('sha256' in value for value in rows.values()))
        self.assertNotEqual(rows['probe-1.txt']['challenge'], rows['probe-2.txt']['challenge'])
        _, data, challenge = fixture(directory, 'probe-1.pdf')
        self.assertIn(challenge.encode(), data)
        self.evidence.add('SIMULATED', 'adp.text', 'http', 'PASS')
        matrix = self.observations()['matrix']
        self.assertEqual(matrix['adp.text']['request.http']['state'], 'NOT_TESTED')

    def test_real_cli_dry_run(self):
        """独立 CLI 无授权时不启动外部请求，报告按缺少授权分类。"""
        from integration_probe import __main__ as cli

        argv = ['probe', '--run', 'dry', '--config', 'tools/integration-probe/probe.example.toml', 'adp', 'text']
        with (patch.object(sys, 'argv', argv), patch.object(cli, 'STATE', self.evidence.path),
              patch.object(cli.ADP, 'run', side_effect=AssertionError('unexpected outbound'))):
            self.assertEqual(cli.main(), 2)
        report = self.evidence.path / 'dry' / 'report.json'
        self.assertIn('authorization_required', report.read_text(encoding='utf8'))

    async def test_wecom_get_post_and_media_redaction(self):
        """通过独立 ASGI 正常入口验证原始 echo、未知类型和真实二进制投影。"""
        key = base64.b64encode(b'z' * 32).decode().rstrip('=')
        corp, token, sender = 'synthetic-corp', 'synthetic-token', 'synthetic-employee'
        crypto = WeComCrypto(token, key, corp)

        def provider(req):
            """模拟令牌、正常媒体和同为 HTTP 200 的错误响应。"""
            if req.url.path.endswith('/gettoken'):
                return httpx.Response(200, json={'errcode': 0, 'access_token': 'synthetic-access', 'expires_in': 7200})
            if req.url.params['media_id'] == 'broken-test-media':
                return httpx.Response(200, json={'errcode': 40007, 'errmsg': 'non-public-error-body'})
            return httpx.Response(200, content=b'GIF89a-test-data', headers={'Content-Type': 'image/gif'})

        def signed(raw):
            """为测试 POST 或 GET 提供独立签名密文。"""
            encrypted = crypto.encrypt(raw.encode())
            timestamp, nonce = str(int(time.time())), 'synthetic_nonce'
            return encrypted, {'timestamp': timestamp, 'nonce': nonce,
                               'msg_signature': crypto.signature(encrypted, timestamp, nonce)}

        def send(test, kind, field=''):
            """从测试端发送符合原生 schema 的加密 XML。"""
            cipher, query = signed(f'<xml><ToUserName>{corp}</ToUserName><FromUserName>{sender}</FromUserName>'
                                   f'<AgentID>1000001</AgentID><MsgType>{kind}</MsgType>{field}</xml>')
            return test.post('/probe/wecom/callback', params=query,
                             content=f'<xml><ToUserName>{corp}</ToUserName><Encrypt>{cipher}</Encrypt></xml>')

        http = httpx.AsyncClient(transport=httpx.MockTransport(provider))
        app = create_app(self.evidence, {'agent_id': 1000001}, True, http=http, source='SIMULATED',
                         credentials=(corp, token, key, sender))
        try:
            with TestClient(app) as test:
                echo, params = signed('合成验证码')
                body = test.get('/probe/wecom/callback', params={**params, 'echostr': echo})
                self.assertEqual(body.content, '合成验证码'.encode())
                self.assertEqual(test.post('/probe/wecom/callback', content=b'bad').status_code, 400)
                self.assertEqual(send(test, 'file', '<MediaId>synthetic-media</MediaId>').content, b'')
                self.assertEqual(send(test, 'image', '<MediaId>broken-test-media</MediaId>').status_code, 200)
                self.assertEqual(send(test, 'future-kind', '<PrivateEmployeeField>raw</PrivateEmployeeField>').status_code, 200)
                for _ in range(20):
                    rows = self.observations()['evidence']
                    if any(r['stage'] == 'media_format' for r in rows) and any(
                            r['stage'] == 'media' and r['state'] == 'FAILED' for r in rows):
                        break
                    time.sleep(.02)
        finally:
            await http.aclose()
        serialized = json.dumps(self.observations(), ensure_ascii=False)
        for raw in (corp, sender, key, token, 'synthetic-access', 'synthetic-media', 'future-kind',
                    'broken-test-media', 'PrivateEmployeeField', 'non-public-error-body', '合成验证码'):
            self.assertNotIn(raw, serialized)
        self.assertIn('image/gif', serialized)
        self.assertIn('40007', serialized)
        self.assertIn('wecom.unknown', serialized)

    def test_attempt_states(self):
        """按单个操作窗口区分无回调、拒收和素材下载失败。"""
        self.evidence.begin_attempt('file')
        self.assertEqual(self.evidence.end_attempt('sent'), 'no_callback_observed')
        self.evidence.begin_attempt('video')
        self.evidence.add('LIVE', 'wecom.callback', 'receive', 'FAILED')
        self.assertEqual(self.evidence.end_attempt('sent'), 'receive_failure_in_window')
        self.evidence.begin_attempt('image')
        ref = self.evidence.add('LIVE', 'wecom.image', 'callback', 'PASS', has_media=True)
        self.evidence.add('LIVE', 'wecom.image', 'media', 'FAILED', callback=ref)
        self.assertEqual(self.evidence.end_attempt('sent'), 'download_failed')
        self.evidence.begin_attempt('image')
        ref = self.evidence.add('LIVE', 'wecom.image', 'callback', 'PASS', has_media=True)
        self.evidence.add('LIVE', 'wecom.image', 'media', 'UNKNOWN', callback=ref)
        self.assertEqual(self.evidence.end_attempt('sent'), 'download_unknown')

    def test_filelist_precedence_and_order(self):
        """优先读取指定节点输出，拒绝一项同时匹配多个提交项。"""
        guessed = [{'Type': 'text', 'Text': '{"FileList":[{"url":"https://example.test/wrong"}]}'}]
        expected = [{"FileUrl": "https://example.test/a"}]
        record = {'Procedures': [{'Workflow': {'RunNodes': [
            {'NodeName': 'Probe 文件收集', 'Output': json.dumps({'FileList': expected})}]}}]}
        self.assertEqual(workflow_output(record, guessed, 'Probe 文件收集'), (expected, False, 'configured_node'))
        self.assertEqual(workflow_output({}, guessed, 'Probe 文件收集'), (None, False, None))
        urls = ['https://example.test/a', 'https://example.test/b']
        malformed = [{'FileUrl': urls[0], 'OriginalUrl': urls[1]}, None]
        self.assertEqual(_file_list(malformed, urls)['exact_url_matches'], 1)
        self.assertEqual(_file_list([{'FileUrl': u} for u in reversed(urls)], urls)['exact_url_matches'], 0)

    async def test_cos_wire_access_and_cleanup(self):
        """验证原始上传路径、凭据范围、匿名拒绝、签名读取及删除拒绝。"""
        generate(self.evidence.path / 'fixtures', ('txt',))
        bucket, region, key = 'fixture-123456789', 'ap-guangzhou', '/corp/test.doc.txt'
        root = f'https://{bucket}.cos.{region}.myqcloud.com'
        put = root + '/%2Fcorp/test.doc.txt'
        payload = None
        marker = None
        seen = []

        def provider(req):
            """模拟腾讯云授权接口和同一对象的 COS ACL 行为。"""
            nonlocal payload, marker
            if req.url.host == 'lke.tencentcloudapi.com':
                args = json.loads(req.content)
                seen.append(args)
                self.assertIn('SignedHeaders=content-type;host;x-tc-action', req.headers['authorization'])
                return httpx.Response(200, json={'Response': {
                    'Bucket': bucket, 'Region': region, 'Type': 'cos', 'UploadPath': key, 'UploadUrl': put,
                    'FileUrl': put + '?signed=sensitive-link', 'StartTime': int(time.time()) - 1,
                    'ExpiredTime': int(time.time()) + 300, 'Credentials': {
                        'TmpSecretId': 'temporary-id', 'TmpSecretKey': 'temporary-key', 'Token': 'temporary-token'}}})
            self.assertTrue(req.url.raw_path.startswith(b'/%2Fcorp/test.doc.txt'))
            if req.method == 'PUT':
                if payload is not None:
                    return httpx.Response(409)
                payload = req.content
                marker = req.headers['x-cos-meta-integration-probe']
                self.assertEqual(req.headers['x-cos-security-token'], 'temporary-token')
                self.assertEqual(req.headers['x-cos-forbid-overwrite'], 'true')
                return httpx.Response(200, headers={'ETag': '"' + 'a' * 32 + '"', 'x-cos-hash-crc64ecma': '123'})
            if req.method == 'DELETE' or not req.url.query:
                return httpx.Response(403)
            return httpx.Response(200, content=payload, headers={'x-cos-meta-integration-probe': marker})

        async with httpx.AsyncClient(transport=httpx.MockTransport(provider)) as http:
            cos = COS(http, self.evidence, {'bot_biz_id': '12345', 'region': region},
                      credentials=('cam-id', 'cam-key'), source='SIMULATED')
            obj = await cos.upload('probe-1.txt', False)
            await cos.cleanup(self.evidence.object(obj))
            conflict = await cos.upload('probe-1.txt', False)
            prior_calls = len(seen)
            await cos.cleanup(self.evidence.object(conflict))
            self.assertEqual(len(seen), prior_calls)
        self.assertEqual(_resource(bucket, region, key), root + key)
        self.assertEqual(seen[0]['FileType'], 'txt')
        self.assertNotIn('FileType', seen[1])
        rows = self.observations()['evidence']
        self.assertEqual([(r['stage'], r['state']) for r in rows[:6]],
                         [('credential', 'PASS'), ('upload', 'PASS'), ('anonymous', 'PASS'), ('issued_signed', 'PASS'),
                          ('probe_signed', 'PASS'), ('delete', 'BLOCKED')])
        self.assertEqual(rows[-1]['detail']['reason'], 'upload_rejected_object_not_owned')
        self.assertNotIn('sensitive-link', json.dumps(rows))
        self.assertNotIn(key, json.dumps(rows))

    async def test_adp_unknown_never_replays_or_advances(self):
        """HTTP 200 与受理后断流不能证明成功或触发恢复轮。"""
        calls = []

        def provider(req):
            """只确认第一轮受理，随后截断 SSE。"""
            payload = json.loads(req.content)
            calls.append(payload)
            return sse(('request_ack', {'RequestAck': {'ConversationId': payload['ConversationId'], 'Status': 'success'}}))

        async with httpx.AsyncClient(transport=httpx.MockTransport(provider)) as http:
            adp = ADP(http, self.evidence, {}, credentials=('fake-key', 'fake-user'), source='SIMULATED')
            await adp.run('resume', [], [])
        self.assertEqual(len(calls), 1)
        states = {r['stage']: r['state'] for r in self.observations()['evidence']}
        self.assertEqual(states['seed.http'], 'PASS')
        self.assertEqual(states['seed.accepted'], 'PASS')
        self.assertEqual(states['seed.sse'], 'UNKNOWN')

    async def test_collection_exact_urls_and_same_conversation(self):
        """模拟双附件顺序提交，检查节点结构和 URL 原样比较。"""
        generate(self.evidence.path / 'fixtures', ('txt',))
        calls = []
        urls = ('https://resources.example/a?token=protected-one', 'https://resources.example/b?token=protected-two')

        def provider(req):
            """模拟收集到第二个附件后继续流程，输出 JSON FileList。"""
            payload = json.loads(req.content)
            calls.append(payload)
            conversation = payload['ConversationId']
            if len(calls) < 3:
                contents = [{'Type': 'file_collection', 'FileCollection': {'MaxFileCount': 2, 'SupportedFileTypes': ['document']}}]
            else:
                listing = [{'FileUrl': u, 'FileSize': 12, 'FileName': 'private-test-name'} for u in urls]
                contents = [{'Type': 'json_text', 'Text': json.dumps(
                    {'Probe': 'integration-probe-stage0', 'FileList': listing, 'EmailBody': 'private-mail-body'})}]
            return sse(('request_ack', {'RequestAck': {'ConversationId': conversation, 'Status': 'success'}}),
                       ('response.completed', {'Response': {'ConversationId': conversation, 'Status': 'success',
                       'Messages': [{'Type': 'reply', 'Contents': contents}]}}))

        async with httpx.AsyncClient(transport=httpx.MockTransport(provider)) as http:
            adp = ADP(http, self.evidence, {}, credentials=('fake-key', 'fake-user'), source='SIMULATED')
            with patch.dict(os.environ, dict(zip(('PROBE_RESOURCE_1', 'PROBE_RESOURCE_2'), urls))):
                await adp.run('collection-sequential', [], [('probe-1.txt', 'PROBE_RESOURCE_1'), ('probe-2.txt', 'PROBE_RESOURCE_2')])
        self.assertEqual(len(calls), 3)
        self.assertEqual(len({call['ConversationId'] for call in calls}), 1)
        self.assertEqual(len({call['RequestId'] for call in calls}), 3)
        self.assertEqual([calls[i]['Contents'][0]['File']['FileUrl'] for i in (1, 2)], list(urls))
        rows = self.observations()['evidence']
        self.assertTrue(any(r['capability'] == 'workflow.sequential' and r['state'] == 'PASS' for r in rows))
        self.assertTrue(any(r['capability'] == 'workflow.url-preserved' and r['detail']['matches'] == 2 for r in rows))
        self.assertNotIn('protected-one', json.dumps(rows))
        self.assertNotIn('private-test-name', json.dumps(rows))


def sse(*events):
    """构造模拟 HTTP SSE 事件，不使用真实服务数据。"""
    return httpx.Response(200, headers={'Content-Type': 'text/event-stream'}, content=''.join(
        f'event: {name}\ndata: {json.dumps(dict(value, Type=name))}\n\n' for name, value in events))
