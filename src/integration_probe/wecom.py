"""独立企业微信回调入口，只采集证据和下载隔离测试素材。"""

import asyncio
import binascii
import json
import re
from contextlib import asynccontextmanager
from time import monotonic

from fastapi import FastAPI, Request, Response
from starlette.requests import ClientDisconnect

from api.wecom_routes import _parameters
from core.models import ChatError
from wecom.crypto import WeComCrypto, invalid_callback, parse_xml, xml_field

from .evidence import WECOM_TYPES, ProbeError, digest
from .fixtures import MIME, sniff
from .net import LIMIT, client, request
from .settings import require_env


BASE = 'https://qyapi.weixin.qq.com/cgi-bin'
CALLBACK_LIMIT = 65536
MEDIA_QUEUE_LIMIT = 8
KNOWN_FIELDS = set(('ToUserName FromUserName CreateTime MsgType MsgId AgentID Content PicUrl MediaId '
                    'ThumbMediaId Format Location_X Location_Y Scale Label AppType Title Description Url Event '
                    'EventKey ChangeType Latitude Longitude Precision ScanCodeInfo SendPicsInfo '
                    'SendLocationInfo MenuId FileName FileSize').split())


class Media:
    """一个应用的令牌缓存及只读临时素材下载。"""

    def __init__(self, http, corp, secret):
        """令牌只驻留内存。"""
        self.http, self.corp, self.secret = http, corp, secret
        self.cached = None
        self.expires = 0
        self.lock = asyncio.Lock()

    async def token(self, rejected=None):
        """仅在令牌错误或过期时刷新，限制并发申请。"""
        async with self.lock:
            if self.cached and monotonic() < self.expires and self.cached != rejected:
                return self.cached
            status, _, body = await request(self.http, 'GET', BASE + '/gettoken', limit=65536,
                                            params={'corpid': self.corp, 'corpsecret': self.secret})
            if status != 200:
                raise ProbeError('wecom_token_http', http_status=status)
            try:
                info = json.loads(body)
                if not isinstance(info, dict) or type(info.get('errcode')) is not int:
                    raise ValueError
                if info['errcode']:
                    raise ProbeError('wecom_token_rejected', provider_code=info['errcode'])
                token, valid = info['access_token'], info['expires_in']
                if not isinstance(token, str) or not 0 < len(token) <= 512 or type(valid) is not int or not 0 < valid <= 86400:
                    raise ValueError
            except (ValueError, KeyError):
                raise ProbeError('wecom_invalid_token_response') from None
            self.cached, self.expires = token, monotonic() + valid - min(30, valid / 10)
            return token

    async def get(self, media_id):
        """识别 200 JSON 错误与文件，下载完只保留长度、格式和哈希。"""
        token = await self.token()
        for attempt in range(2):
            status, headers, body = await request(self.http, 'GET', BASE + '/media/get', limit=LIMIT,
                                                  params={'access_token': token, 'media_id': media_id})
            if status != 200:
                raise ProbeError('wecom_media_http', http_status=status)
            declared = headers.get('content-type', '').partition(';')[0].strip().lower()
            if 'attachment' not in headers.get('content-disposition', '').lower() and body.lstrip().startswith(b'{') and len(body) <= 65536:
                try:
                    value = json.loads(body)
                except ValueError:
                    value = None
                if isinstance(value, dict) and type(value.get('errcode')) is int:
                    if value['errcode'] in {40014, 42001} and attempt == 0:
                        token = await self.token(rejected=token)
                        continue
                    raise ProbeError('wecom_media_rejected', provider_code=value['errcode'])
            if not body:
                raise ProbeError('wecom_media_empty')
            actual = sniff(body)
            mime = {**MIME, 'silk': 'audio/silk', 'bmp': 'image/bmp', 'webp': 'image/webp',
                    'avi': 'video/x-msvideo', 'ogg': 'application/ogg', 'gzip': 'application/gzip',
                    'eps': 'application/postscript'}.get(actual)
            response_mime = declared if re.fullmatch(r'[a-z0-9.+-]{1,32}/[a-z0-9.+-]{1,70}', declared) else None
            return {'bytes': len(body), 'format': actual, 'detected_mime': mime, 'declared_mime': response_mime,
                    'sha256': digest(body), 'format_identified': mime is not None,
                    'mime_consistent': None if response_mime in {None, 'application/octet-stream'} or not mime
                    else response_mime == mime}
        raise ProbeError('wecom_media_rejected')


def create_app(evidence, config, allow_media, *, source='LIVE', http=None, credentials=None):
    """用独立 ASGI 实例接收测试应用回调，测试可注入模拟 HTTP。"""
    corp, token, aes, sender = credentials or require_env(
        'PROBE_WECOM_CORP_ID', 'PROBE_WECOM_TOKEN', 'PROBE_WECOM_AES_KEY', 'PROBE_WECOM_TEST_SENDER')
    agent = str(config.get('agent_id', ''))
    if not re.fullmatch(r'[1-9][0-9]{0,11}', agent) or len(aes) != 43 or len(token) > 128:
        raise ProbeError('invalid_wecom_configuration')
    secret = (require_env('PROBE_WECOM_SECRET')[0] if allow_media and http is None else 'synthetic')
    try:
        crypto = WeComCrypto(token, aes, corp)
    except (ValueError, binascii.Error):
        raise ProbeError('invalid_wecom_aes_key') from None
    tasks = set()

    @asynccontextmanager
    async def lifespan(app):
        """保持单个有界下载客户端，关闭时取消仍待处理的样本。"""
        app.state.media = Media(http or client(), corp, secret)
        try:
            yield
        finally:
            pending = list(tasks)
            for task in pending:
                task.cancel()
            await asyncio.gather(*pending, return_exceptions=True)
            if http is None:
                await app.state.media.http.aclose()

    app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)

    async def download(capability, callback, media_id, stage):
        """异步取回一个 MediaId，不阻塞平台 ACK。"""
        try:
            info = await app.state.media.get(media_id)
            evidence.add(source, capability, stage, 'PASS', callback=callback, **info)
            evidence.add(source, capability, stage + '_format', 'PASS' if info['format_identified'] else 'NOT_TESTED',
                         callback=callback, format=info['format'])
            if info['mime_consistent'] is not None:
                evidence.add(source, capability, stage + '_mime', 'PASS' if info['mime_consistent'] else 'FAILED',
                             callback=callback)
        except ProbeError as exc:
            evidence.add(source, capability, stage, 'FAILED', callback=callback, **exc.detail)
        except asyncio.CancelledError:
            evidence.add(source, capability, stage, 'UNKNOWN', callback=callback, reason='probe_stopped')
            raise

    @app.get('/healthz')
    async def health():
        """只报告本地进程状态。"""
        return {'status': 'ok'}

    @app.api_route('/probe/wecom/callback', methods=['GET', 'POST'])
    async def callback(req: Request):
        """复用平台验签与解密，独立投影所有消息类型的结构。"""
        stage = 'wecom.url' if req.method == 'GET' else 'wecom.callback'
        try:
            timestamp, nonce, signature = _parameters(req)
            if req.method == 'GET':
                echo = req.query_params.getlist('echostr')
                if len(echo) != 1 or len(echo[0]) > CALLBACK_LIMIT:
                    raise invalid_callback()
                raw = crypto.decrypt(echo[0], timestamp, nonce, signature)
                evidence.add(source, stage, 'verify_url', 'PASS')
                return Response(raw, media_type='text/plain')
            body = bytearray()
            async with asyncio.timeout(3):
                async for part in req.stream():
                    if len(body) + len(part) > CALLBACK_LIMIT:
                        raise ProbeError('callback_size_limit', http_status=413)
                    body.extend(part)
            outer = parse_xml(bytes(body))
            if xml_field(outer, 'ToUserName') != corp:
                raise invalid_callback()
            outer_agent = outer.find('AgentID')
            if outer_agent is not None and xml_field(outer, 'AgentID') != agent:
                raise invalid_callback()
            inner = parse_xml(crypto.decrypt(xml_field(outer, 'Encrypt'), timestamp, nonce, signature))
            if xml_field(inner, 'ToUserName') != corp or xml_field(inner, 'AgentID') != agent:
                raise invalid_callback()
            if xml_field(inner, 'FromUserName') != sender:
                evidence.add(source, stage, 'scope', 'OBSERVED', reason='non_test_sender_ignored')
                return Response(b'', media_type='text/plain')
            kind = xml_field(inner, 'MsgType')
        except (ChatError, ProbeError, TimeoutError, ClientDisconnect) as exc:
            detail = exc.detail if isinstance(exc, ProbeError) else {
                'reason': 'callback_body_timeout' if isinstance(exc, TimeoutError) else 'client_disconnected'
                if isinstance(exc, ClientDisconnect) else 'authentication_or_xml_failed'}
            evidence.add(source, stage, 'receive' if req.method == 'POST' else 'verify_url', 'FAILED', **detail)
            return Response(status_code=detail.get('http_status', 400))
        cap = 'wecom.' + (kind if kind in WECOM_TYPES else 'unknown')
        fields = [el.tag for el in inner]
        media = inner.find('.//MediaId')
        thumbnail = inner.find('.//ThumbMediaId')
        has_media = media is not None
        ref = evidence.add(source, cap, 'callback', 'PASS', fields=sorted(set(fields) & KNOWN_FIELDS),
                           unrecognized_fields=len(set(fields) - KNOWN_FIELDS), has_media=has_media,
                           has_thumbnail=thumbnail is not None)
        evidence.add(source, stage, 'receive', 'PASS', callback=ref)
        for field, media_stage in ((media, 'media'), (thumbnail, 'thumbnail')):
            if field is None:
                continue
            if not allow_media:
                evidence.add(source, cap, media_stage, 'BLOCKED', callback=ref, reason='allow_media_required')
            elif not field.text or len(field) or len(field.text) > 1024:
                evidence.add(source, cap, media_stage, 'FAILED', callback=ref, reason='invalid_media_id')
            elif len(tasks) >= MEDIA_QUEUE_LIMIT:
                evidence.add(source, cap, media_stage, 'FAILED', callback=ref, reason='download_queue_full')
            else:
                task = asyncio.create_task(download(cap, ref, field.text, media_stage))
                tasks.add(task)
                task.add_done_callback(tasks.discard)
        return Response(b'', media_type='text/plain')

    return app
