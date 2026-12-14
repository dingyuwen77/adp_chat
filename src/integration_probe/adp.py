"""ADP V2 单次出站、原生消息构造与分层取证。"""

import json
import re
import time
from urllib.parse import urlsplit
from uuid import uuid4

from adp.client import _payload
from adp.sse import CHAT_URL, SSEDecoder, decode_event
from core.config import ChatConfig
from core.models import ChatError

from .cos import object_url
from .evidence import ProbeError, digest
from .fixtures import fixture
from .net import error_code, stream
from .settings import require_env


PARSE_URL = 'https://wss.lke.cloud.tencent.com/v1/qbot/chat/docParse'
SSE_LIMIT = 4 * 1024 * 1024
STANDARD_PARSE = {'txt', 'docx', 'pdf', 'pptx'}
IMAGE = {'jpg', 'png', 'gif'}
AUDIO = {'amr', 'wav', 'mp3'}
EVENTS = ('request_ack response.created response.processing response.completed message.added '
          'message.processing message.done content.added text.delta text.replace error').split()
FILE_FIELDS = ('name filename url fileurl path filepath type filetype size filesize mimetype '
               'createtime fileid docid id originalurl status').split()
COLLECTION_TYPES = set('document doc docx image audio video file pdf ppt pptx xls xlsx txt md log jpg jpeg png gif '
                       'bmp webp heic amr mp3 wav mp4 zip avi mov'.split())
PROBE_MARKER = 'integration-probe-stage0'


def text_part(value):
    """构造 V2 原生文本内容。"""
    return {'Type': 'text', 'Text': value}


async def _frames(response):
    """复用正式 SSE 分帧器并实施探针独立的响应预算。"""
    received = 0
    decoder = SSEDecoder()
    async for chunk in response.aiter_bytes():
        received += len(chunk)
        if received > SSE_LIMIT:
            raise ProbeError('sse_size_limit', 'UNKNOWN')
        for name, value in decoder.feed(chunk):
            yield name, value


def _object(value):
    """将缺失或错误类型的可选事件对象投影为空对象。"""
    return value if isinstance(value, dict) else {}


def _parts(record):
    """读取正式答案内容，排除用户回显、工具、中间推理内容。"""
    for message in record.get('Messages') or []:
        message = _object(message)
        if message.get('Type') == 'reply':
            yield from (_object(part) for part in message.get('Contents') or [])


def _decoded(value):
    """解析工作流透传的 JSON，禁止任意自然语言作为节点证明。"""
    if isinstance(value, str) and len(value) <= 524288:
        try:
            return json.loads(value.strip().removeprefix('```json').removesuffix('```').strip())
        except ValueError:
            return None
    return value


def workflow_output(record, parts, node_name):
    """优先记录指定节点的输出，其次使用配置为确定性输出的探针回复。"""
    outputs = []
    for proc in record.get('Procedures') or []:
        for node in _object(_object(proc).get('Workflow')).get('RunNodes') or []:
            node = _object(node)
            if node.get('NodeName') == node_name and not node.get('FailCode'):
                outputs.append(('configured_node', _decoded(node.get('Output'))))
    for part in parts:
        if part.get('Type') not in {'text', 'json_text'}:
            continue
        value = _decoded(part.get('Text'))
        if isinstance(value, dict) and value.get('Probe') == PROBE_MARKER:
            outputs.append(('deterministic_reply', value))
    for provenance, value in outputs:
        if isinstance(value, dict) and 'FileList' in value:
            entries = _decoded(value['FileList'])
            if isinstance(entries, list):
                email = any(isinstance(item.get('EmailBody'), str) and bool(item['EmailBody'].strip())
                            for _, item in outputs if isinstance(item, dict))
                return entries, email, provenance
    return None, False, None


def _file_list(entries, urls):
    """按原字段大小写记录值类型，用内存中的精确对比验证 URL 保留。"""
    items, returned = [], []
    for entry in entries[:20]:
        shape = {}
        entry_urls = set()
        if isinstance(entry, dict):
            for key, value in entry.items():
                normalized = re.sub(r'[_-]', '', key).lower()
                if normalized in FILE_FIELDS and re.fullmatch(r'[A-Za-z_][A-Za-z0-9_-]{0,39}', key):
                    shape[key] = type(value).__name__
                    if normalized in {'url', 'fileurl', 'originalurl', 'path', 'filepath'} and isinstance(value, str):
                        entry_urls.add(value)
            items.append({'fields': shape, 'other_fields': len(entry) - len(shape)})
        else:
            items.append({'type': type(entry).__name__})
        returned.append(entry_urls)
    return {'items': items, 'count': len(entries), 'https_values': sum(
            u.startswith('https://') for item in returned for u in item),
            'exact_url_matches': sum(u in item for item, u in zip(returned, urls)),
            'submitted_urls': len(urls), 'valid_url_entries': sum(bool(item) for item in returned)}


class ADP:
    """以隔离测试身份和每轮唯一 RequestId 发送原生内容。"""

    def __init__(self, http, evidence, config, credentials=None, *, source='LIVE'):
        """只载入专用测试 AppKey，凭据与消息原文均不进入报告。"""
        self.http, self.evidence, self.source = http, evidence, source
        key, user = credentials or require_env('PROBE_ADP_APP_KEY', 'PROBE_ADP_USER_ID')
        self.chat = ChatConfig(app_key=key, user_id=user)
        self.timeout = config.get('timeout_seconds', 120)
        self.mode = config.get('mode', 'multi-agent')
        self.collection_prompt = config.get('collection_prompt', '启动集成探针文件收集')
        self.collection_node = config.get('collection_node_name', 'Probe 文件收集')
        if (self.mode not in {'multi-agent', 'standard', 'workflow'} or type(self.timeout) is not int
                or not 1 <= self.timeout <= 300 or not isinstance(self.collection_prompt, str)
                or not 1 <= len(self.collection_prompt) <= 256 or not isinstance(self.collection_node, str)
                or not 1 <= len(self.collection_node) <= 128):
            raise ProbeError('invalid_adp_probe_settings')

    def note(self, case, stage, state, **fields):
        """对话证据仅记录各层观察结果及探针生成的关联标识。"""
        self.evidence.add(self.source, 'adp.' + case, stage, state, **fields)

    async def parse(self, obj, case, conversation):
        """标准模式先解析已上传文档，使用返回的同会话 DocId。"""
        if obj['format'] not in STANDARD_PARSE or not obj['crc64'] or not obj['etag']:
            raise ProbeError('doc_parse_requires_cos_checksum_and_supported_format', 'BLOCKED')
        params = {'session_id': conversation, 'bot_app_key': self.chat.app_key, 'request_id': uuid4().hex,
                  'cos_bucket': obj['bucket'], 'file_type': obj['format'], 'file_name': obj['fixture'],
                  'cos_url': obj['object_key'], 'cos_hash': obj['crc64'], 'e_tag': obj['etag'], 'size': str(obj['size'])}
        async with stream(self.http, 'POST', PARSE_URL, timeout=self.timeout, json=params,
                          headers={'Accept': 'text/event-stream'}) as response:
            if response.status_code != 200:
                raise ProbeError('doc_parse_http', http_status=response.status_code)
            async for _, raw in _frames(response):
                value = _object(json.loads(raw))
                result = _object(value.get('payload'))
                if value.get('type') != 'parsing' or result.get('session_id') != conversation:
                    continue
                if result.get('is_final') is True:
                    doc_id = result.get('doc_id')
                    if (result.get('process') == 100 and result.get('status') == 'SUCCESS'
                            and isinstance(doc_id, str) and doc_id.strip() not in {'', '0'}):
                        self.note(case, 'doc_parse', 'PASS')
                        return doc_id
                    raise ProbeError('doc_parse_rejected')
        raise ProbeError('doc_parse_terminal_event_missing', 'UNKNOWN')

    async def turn(self, case, step, conversation, contents):
        """每轮单次提交，仅明确完成后允许场景执行下一轮。"""
        request_id = uuid4().hex
        payload = _payload(self.chat, request_id, conversation, contents)
        stage = step + '.http'
        ack = False
        observed = set()
        self.note(case, step + '.submitted', 'OBSERVED', request_id=request_id,
                  conversation_id=conversation, types=[part['Type'] for part in contents])
        try:
            async with stream(self.http, 'POST', CHAT_URL, timeout=self.timeout, json=payload,
                              headers={'Accept': 'text/event-stream'}) as response:
                self.note(case, stage, 'PASS' if response.status_code == 200 else 'FAILED', status=response.status_code)
                if response.status_code != 200:
                    raise ProbeError('adp_http_rejected', 'UNKNOWN' if response.status_code >= 500 else 'FAILED')
                stage = step + '.sse'
                if response.headers.get('content-type', '').partition(';')[0].strip().lower() != 'text/event-stream':
                    raise ProbeError('adp_missing_sse_content_type', 'UNKNOWN')
                async for name, raw in _frames(response):
                    decoded = decode_event(name, raw)
                    if decoded is None:
                        break
                    kind, event = decoded
                    if kind in EVENTS:
                        observed.add(kind)
                    if kind == 'request_ack':
                        received = _object(event.get('RequestAck'))
                        if received.get('ConversationId') != conversation:
                            raise ProbeError('adp_ack_conversation_mismatch', 'UNKNOWN')
                        ack = received.get('Status') == 'success'
                        self.note(case, step + '.accepted', 'PASS' if ack else 'FAILED')
                        if not ack:
                            raise ProbeError('adp_ack_rejected')
                    elif kind == 'error':
                        err = _object(event.get('Error'))
                        raise ProbeError('adp_error_event', 'UNKNOWN', provider_code=error_code(err.get('Code')))
                    elif kind == 'response.completed':
                        record = _object(event.get('Response'))
                        if record.get('ConversationId') != conversation or record.get('Status') != 'success':
                            raise ProbeError('adp_unexpected_terminal_response', 'UNKNOWN')
                        reply_method = _object(record.get('ExtraInfo')).get('ReplyMethod')
                        if reply_method == 7:
                            raise ProbeError('adp_reply_concurrency_limit', 'UNKNOWN')
                        if not ack:
                            self.note(case, step + '.accepted', 'NOT_TESTED', reason='no_success_ack_observed')
                        self.note(case, step + '.completed', 'PASS', events=sorted(observed),
                                  reply_method=reply_method if type(reply_method) is int else None)
                        return record
            raise ProbeError('adp_terminal_event_missing', 'UNKNOWN')
        except (json.JSONDecodeError, UnicodeError, ChatError, TypeError, ValueError):
            self.note(case, stage, 'UNKNOWN', reason='invalid_sse_frame', events=sorted(observed))
        except ProbeError as exc:
            target = stage if stage != step + '.http' else step + '.outcome'
            self.note(case, target, exc.status, events=sorted(observed), **exc.detail)
        return None

    async def _resource(self, case, conversation, resource):
        """生成原生 Image 或 File，文件信息取自同一批次样本。"""
        obj, url, fmt, size, name, challenge = resource
        if fmt in IMAGE:
            return {'Type': 'image', 'Image': {'Url': url}}, url, challenge
        file = {'FileName': name, 'FileSize': str(size), 'FileType': fmt,
                'FileUrl': url, 'CreateTime': int(time.time() * 1000)}
        if self.mode == 'standard':
            if obj is None:
                raise ProbeError('standard_mode_requires_cos_object', 'BLOCKED')
            file['DocId'] = await self.parse(obj, case, conversation)
        return {'Type': 'file', 'File': file}, url, challenge

    async def run(self, case, objects, external, cos=None, signed=False):
        """运行单个场景，并在任一轮执行状态未知时停止。"""
        conversation = uuid4().hex
        expected_count = {'image': 1, 'file': 1, 'mixed': 1, 'multi-image': 2, 'multi-file': 2, 'audio': 1,
                          'video': 1, 'collection': 1, 'collection-batch': 2, 'collection-sequential': 2}.get(case, 0)
        if len(objects) + len(external) != expected_count:
            raise ProbeError('unexpected_number_of_resources', expected=expected_count)
        content, urls, challenges = [], [], []
        resources = []
        for alias in objects:
            obj = self.evidence.object(alias)
            if obj['deleted'] or not obj['etag']:
                raise ProbeError('cos_upload_unconfirmed_or_deleted', 'BLOCKED')
            fmt, data, answer = fixture(self.evidence.path / 'fixtures', obj['fixture'])
            if digest(data) != obj['sha256']:
                raise ProbeError('cos_fixture_changed')
            url = object_url(obj)
            if signed:
                url = cos.signed_url(url, await cos.credential())
            resources.append((obj, url, fmt, len(data), obj['fixture'], answer))
        for name, env_key in external:
            if not re.fullmatch(r'PROBE_RESOURCE_[A-Z0-9_]{1,32}', env_key):
                raise ProbeError('expected_probe_resource_variable')
            url, = require_env(env_key)
            parts = urlsplit(url)
            if (len(url) > 8192 or parts.scheme != 'https' or not parts.hostname or parts.username is not None
                    or parts.password is not None or parts.fragment or not re.fullmatch(
                        r'(?:[A-Za-z0-9-]+\.)+[A-Za-z]{2,24}', parts.hostname)):
                raise ProbeError('external_resource_requires_https')
            fmt, data, answer = fixture(self.evidence.path / 'fixtures', name)
            resources.append((None, url, fmt, len(data), name, answer))
        if case in {'image', 'mixed', 'multi-image', 'audio', 'video', 'file', 'multi-file'}:
            formats = {res[2] for res in resources}
            allowed = (IMAGE if case in {'image', 'mixed', 'multi-image'} else AUDIO if case == 'audio'
                       else {'mp4'} if case == 'video' else set(STANDARD_PARSE) | {'log', 'xlsx', 'zip'})
            if not formats <= allowed:
                raise ProbeError('resource_type_does_not_match_case')
        if len({r[1] for r in resources}) != len(resources) or len({r[5] for r in resources}) != len(resources):
            raise ProbeError('multiple_resources_require_distinct_urls_and_challenges')
        try:
            for resource in resources:
                part, url, challenge = await self._resource(case, conversation, resource)
                content.append(part)
                urls.append(url)
                challenges.append(challenge)
        except (ValueError, TypeError):
            raise ProbeError('invalid_resource_or_doc_parse_response', 'UNKNOWN') from None
        if case.startswith('collection'):
            await self._collection(case, conversation, content, urls)
            return
        token = uuid4().hex[:12].upper()
        if case == 'resume':
            first = await self.turn(case, 'seed', conversation, [text_part(f'记住随机码 {token}，只回答“已记录”。')])
            if first is None:
                return
            result = await self.turn(case, 'recall', conversation, [text_part('请只回复上一轮我给你的随机码。')])
            self._challenge(case, result, [token], 'resume')
            return
        if case == 'custom-variables':
            content = [text_part('请只回复测试应用配置的 probe_nonce API 参数。'),
                       {'Type': 'custom_variables', 'CustomVariables': {'probe_nonce': token}}]
            challenges = [token]
        elif case == 'text':
            content = [text_part(f'请只回复这个文本随机码 {token}。')]
            challenges = [token]
        elif case == 'mixed':
            content.insert(0, text_part(f'请读取图片内的随机码，并同时原样返回此文本随机码 {token}。'))
            challenges.append(token)
        result = await self.turn(case, 'request', conversation, content)
        self._challenge(case, result, challenges, 'content' if case != 'custom-variables' else 'variable_echo')

    def _challenge(self, case, result, expected, stage):
        """仅验证正式回复，不以请求 ACK 中的内容回显充当模型理解。"""
        if result is None:
            return
        replies = '\n'.join(part['Text'] for part in _parts(result)
                            if part.get('Type') in {'text', 'json_text'} and isinstance(part.get('Text'), str))
        matches = (int(replies.strip() == expected[0]) if case == 'audio' else sum(bool(
            re.search(r'(?<![A-F0-9])' + re.escape(challenge) + r'(?![A-F0-9])', replies.upper()))
            for challenge in expected))
        state = ('OBSERVED' if case == 'audio' else 'PASS') if matches == len(expected) else 'FAILED'
        self.note(case, stage, state, matched=matches,
                  expected=len(expected), proof='audio_count_single_trial' if case == 'audio' else 'random_challenge')

    def _collection_evidence(self, case, step, record, urls):
        """记录收集提示、工作流实际输入和脱敏 FileList。"""
        replies = list(_parts(record))
        prompts = []
        for part in replies:
            if part.get('Type') == 'file_collection':
                meta = _object(part.get('FileCollection'))
                options = meta.get('SupportedFileTypes')
                known = [t for t in options[:64] if isinstance(t, str) and t.lower() in COLLECTION_TYPES] if isinstance(options, list) else []
                maximum = meta.get('MaxFileCount')
                prompts.append({'maximum': maximum if type(maximum) is int else None, 'recognized_types': known,
                                'other_type_count': len(options) - len(known) if isinstance(options, list) else None})
        self.note(case, step + '.collection_prompt', 'OBSERVED' if prompts else 'NOT_TESTED', prompts=prompts)
        entries, email, provenance = workflow_output(record, replies, self.collection_node)
        if entries is None:
            return bool(prompts), None
        details = _file_list(entries, urls)
        state = 'PASS' if entries and details['valid_url_entries'] == len(entries) else 'FAILED'
        self.evidence.add(self.source, 'workflow.filelist', case + '.' + step, state, provenance=provenance, **details)
        if urls:
            self.evidence.add(self.source, 'workflow.url-preserved', case + '.' + step,
                              'PASS' if details['exact_url_matches'] == len(urls) else 'FAILED',
                              matches=details['exact_url_matches'], expected=len(urls))
        if len(urls) > 1:
            self.evidence.add(self.source, 'workflow.multiple-attachments', case + '.' + step,
                              'PASS' if len(entries) == len(urls) == details['exact_url_matches'] else 'FAILED',
                              expected=len(urls), count=len(entries))
        if email:
            self.evidence.add(self.source, 'workflow.email-body', case + '.' + step, 'OBSERVED', body_field_present=True)
        return bool(prompts), details

    async def _collection(self, case, conversation, content, urls):
        """在同会话先等待收集提示，再验证批量或逐次上传及完成文本。"""
        record = await self.turn(case, 'start', conversation, [text_part(self.collection_prompt)])
        if record is None:
            return
        active, _ = self._collection_evidence(case, 'start', record, [])
        if not active:
            self.note(case, 'attachments', 'BLOCKED', reason='file_collection_prompt_missing')
            return
        batches = [[item] for item in content] if case == 'collection-sequential' else [content]
        seen = 0
        for index, batch in enumerate(batches, 1):
            step = f'attach-{index}'
            record = await self.turn(case, step, conversation, batch)
            if record is None:
                return
            seen += len(batch)
            active, details = self._collection_evidence(case, step, record, urls[:seen])
            if details is not None and not active:
                count = details['count']
                self.evidence.add(self.source, 'workflow.upload-complete', case, 'OBSERVED',
                                  transition='after_attachment', attachments_submitted=seen, collected=count)
                if case == 'collection-sequential':
                    self.evidence.add(self.source, 'workflow.sequential', case,
                                      'PASS' if seen == count == details['exact_url_matches'] == len(content) else 'FAILED',
                                      reason='collection_closed', attachments_submitted=seen, collected=count)
                return
            if not active:
                self.note(case, step + '.next_turn', 'BLOCKED', reason='workflow_state_unconfirmed')
                return
        record = await self.turn(case, 'finish', conversation, [text_part('上传完成')])
        if record is not None:
            active, details = self._collection_evidence(case, 'finish', record, urls)
            count = details['count'] if details is not None else None
            self.evidence.add(self.source, 'workflow.upload-complete', case, 'OBSERVED',
                              transition='after_text', collection_still_prompting=active, collected=count)
            if case == 'collection-sequential':
                passed = details is not None and not active and count == details['exact_url_matches'] == len(content)
                self.evidence.add(self.source, 'workflow.sequential', case, 'PASS' if passed else 'FAILED',
                                  attachments_submitted=seen, collected=count)
