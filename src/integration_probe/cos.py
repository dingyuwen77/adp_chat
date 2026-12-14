"""验证 ADP 内置 COS 的临时授权、对象完整性、访问权限与删除。"""

import json
import re
import time
from email.utils import parsedate_to_datetime
from os import environ
from urllib.parse import urlencode, urlsplit

from adp.cos_protocol import HOST, tc3, cos_signature, _host, _resource as object_resource

from .evidence import ProbeError, digest
from .fixtures import MIME, fixture
from .net import error_code, request
from .settings import require_env


OBJECT_MARKER = 'x-cos-meta-integration-probe'


def _resource(bucket, region, key, supplied=None):
    """为探针报告保留 COS 地址的失败分类。"""
    try:
        # 探针与网关共用凭据、签名及平台返回 URL 的校验。
        if not supplied:
            canonical = object_resource(bucket, region, key)
            return canonical.replace('/%2F', '/', 1)
        return object_resource(bucket, region, key, supplied)
    except ValueError as error:
        raise ProbeError(str(error)) from None


class COS:
    """仅操作测试生成并已在当前批次登记的对象。"""

    def __init__(self, http, evidence, config, credentials=None, *, source='LIVE'):
        """生产 CAM 凭据与探针隔离，模拟测试可注入专用假值。"""
        self.http, self.evidence, self.config, self.source = http, evidence, config, source
        self.secret_id, self.secret_key = credentials or require_env('PROBE_CAM_SECRET_ID', 'PROBE_CAM_SECRET_KEY')
        if not re.fullmatch(r'[0-9]{5,30}', str(config.get('bot_biz_id', ''))) or not re.fullmatch(
                r'[a-z]+-[a-z0-9-]{2,26}', str(config.get('region', ''))):
            raise ProbeError('missing_cos_app_or_region', 'BLOCKED')

    async def credential(self, fmt=None, public=False):
        """每个写入对象申请独立凭据，读取申请省略 FileType。"""
        params = {'BotBizId': str(self.config['bot_biz_id']), 'IsPublic': public}
        if fmt:
            params.update(FileType=fmt, TypeKey='realtime')
        body = json.dumps(params, separators=(',', ':')).encode()
        headers = tc3(body, self.secret_id, self.secret_key, self.config['region'], int(time.time()),
                      environ.get('PROBE_CAM_TOKEN') if self.source == 'LIVE' else None)
        status, _, response = await request(self.http, 'POST', f'https://{HOST}/', limit=65536,
                                            content=body, headers=headers)
        if status != 200:
            raise ProbeError('credential_http_error', http_status=status)
        try:
            out = json.loads(response)['Response']
            if out.get('Error') is not None:
                raise ProbeError('credential_rejected', provider_code=error_code(out['Error'].get('Code')))
            creds = out['Credentials']
            if not all(isinstance(creds.get(name), str) and creds[name] for name in
                       ('TmpSecretId', 'TmpSecretKey', 'Token')):
                raise ValueError
            if type(out['ExpiredTime']) is not int or out['ExpiredTime'] <= time.time():
                raise ValueError
            if out.get('Type') != 'cos':
                raise ValueError
            return out
        except (KeyError, TypeError, AttributeError, ValueError):
            raise ProbeError('invalid_credential_response') from None

    def _signature(self, method, resource, grant):
        """签名限制在临时令牌有效期内。"""
        now = int(time.time())
        start = grant.get('StartTime', now)
        if type(start) is not int or start > now or grant['ExpiredTime'] <= now:
            raise ProbeError('cos_credential_outside_validity')
        return cos_signature(method, resource, grant['Credentials'], max(start, now - 10),
                             min(now + 600, grant['ExpiredTime']))

    async def _transfer(self, method, resource, grant, **kwargs):
        """使用带临时 Token 的 Header 签名或官方已签名写入 URL。"""
        headers = kwargs.pop('headers', {})
        if grant is not None and not urlsplit(resource).query:
            headers['Authorization'] = urlencode(self._signature(method, resource, grant), safe=';')
            headers['x-cos-security-token'] = grant['Credentials']['Token']
        return await request(self.http, method, resource, headers=headers, **kwargs)

    def signed_url(self, resource, grant):
        """构造只在内存传递的短期 GET URL。"""
        query = self._signature('GET', resource, grant)
        query['x-cos-security-token'] = grant['Credentials']['Token']
        return resource + '?' + urlencode(query)

    def _note(self, fmt, stage, state, **info):
        """COS 报告使用别名与哈希，完整对象名仅进私有清理索引。"""
        self.evidence.add(self.source, 'cos.' + fmt, stage, state, **info)

    async def upload(self, name, allow_public):
        """上传本批次的真实格式，记录匿名和签名读权限及完整性。"""
        fmt = name.rpartition('.')[2]
        stage = 'fixture'
        alias = None
        try:
            fmt, data, _ = fixture(self.evidence.path / 'fixtures', name)
            public = fmt in {'jpg', 'png', 'gif'}
            if public and not allow_public:
                raise ProbeError('public_upload_not_authorized', 'BLOCKED')
            stage = 'credential'
            grant = await self.credential(fmt, public)
            key = grant.get('UploadPath')
            url = _resource(grant['Bucket'], grant['Region'], key, grant.get('UploadUrl'))
            self._note(fmt, stage, 'PASS', public_requested=public, expires_unix=grant['ExpiredTime'])
            stage = 'upload'
            alias = self.evidence.remember_object(fmt, grant['Bucket'], grant['Region'], key, digest(data),
                                                  len(data), name, urlsplit(url).path)
            status, headers, _ = await self._transfer('PUT', url, grant, content=data,
                                                      headers={'Content-Type': MIME[fmt], 'x-cos-forbid-overwrite': 'true',
                                                               OBJECT_MARKER: alias})
            if status not in {200, 201, 204}:
                uncertain = status >= 500 or status == 408
                if not uncertain:
                    self.evidence.reject_upload(alias)
                raise ProbeError('cos_upload_rejected', 'UNKNOWN' if uncertain else 'FAILED', http_status=status)
            etag = headers.get('etag')
            crc = headers.get('x-cos-hash-crc64ecma')
            self.evidence.commit_upload(alias, crc if crc and re.fullmatch(r'[0-9]{1,20}', crc) else None,
                                        etag if etag and re.fullmatch(r'"[a-fA-F0-9]{32}"', etag) else None)
            self._note(fmt, stage, 'PASS', object=alias, http_status=status, bytes=len(data), sha256=digest(data))
            await self.inspect(self.evidence.object(alias), grant.get('FileUrl'), public_expected=public)
        except ProbeError as exc:
            self._note(fmt, stage, exc.status, object=alias, **exc.detail)
        return alias

    async def inspect(self, obj, supplied=None, *, public_expected=None, stage_prefix=''):
        """分别观察匿名、平台预签名和探针签名访问，核对实际下载字节。"""
        alias = obj['id']
        fmt = obj['format']
        resource = object_url(obj)
        retained = False
        absent = False
        for mode in ('anonymous', 'issued_signed', 'probe_signed'):
            stage = stage_prefix + mode
            try:
                if mode == 'probe_signed':
                    grant = await self.credential()
                    url = self.signed_url(resource, grant)
                elif mode == 'issued_signed':
                    if not supplied or not urlsplit(supplied).query:
                        self._note(fmt, stage, 'NOT_TESTED', object=alias, reason='signed_file_url_absent')
                        continue
                    url = _resource(obj['bucket'], obj['region'], obj['object_key'], supplied)
                else:
                    url = resource
                status, headers, data = await request(self.http, 'GET', url)
                readable = status == 200
                integrity = len(data) == obj['size'] and digest(data) == obj['sha256'] if readable else None
                access = (public_expected is None or readable == public_expected) if mode == 'anonymous' else readable
                state = ('PASS' if access and integrity is not False else 'FAILED') if status in {200, 401, 403} else 'UNKNOWN'
                if mode != 'anonymous' and status in {401, 403}:
                    state = 'BLOCKED'
                retained = retained or integrity is True
                absent = absent or (mode == 'probe_signed' and status == 404)
                self._note(fmt, stage, state, object=alias, http_status=status, readable=readable,
                           integrity=integrity, created=obj['created'])
                expiry = re.search(r'expiry-date="([^"]{1,64})"', headers.get('x-cos-expiration', ''))
                if expiry:
                    try:
                        expiry_time = int(parsedate_to_datetime(expiry[1]).timestamp())
                        self._note(fmt, 'expiry_header', 'OBSERVED', object=alias, expiry_unix=expiry_time)
                    except (ValueError, TypeError, OverflowError):
                        pass
            except ProbeError as exc:
                self._note(fmt, stage, exc.status, object=alias, **exc.detail)
        if stage_prefix == 'retention_':
            self._note(fmt, 'retention_presence', 'OBSERVED' if retained or absent else 'BLOCKED',
                       object=alias, present=True if retained else False if absent else None, created=obj['created'])

    async def cleanup(self, obj):
        """只删除台账登记对象，403 记录为当前凭据下无法清理。"""
        fmt, alias = obj['format'], obj['id']
        try:
            if obj['write_state'] == 'FAILED':
                raise ProbeError('upload_rejected_object_not_owned', 'BLOCKED')
            grant = await self.credential()
            resource = object_url(obj)
            private_url = self.signed_url(resource, grant)
            before, headers, contents = await request(self.http, 'GET', private_url)
            if before == 404:
                self._note(fmt, 'delete', 'OBSERVED', object=alias, reason='object_already_absent', http_status=before)
                return
            if (before != 200 or headers.get(OBJECT_MARKER) != alias or len(contents) != obj['size']
                    or digest(contents) != obj['sha256']):
                raise ProbeError('cannot_confirm_object_before_delete', 'BLOCKED', http_status=before)
            status, _, _ = await self._transfer('DELETE', resource, grant)
            if status != 204:
                raise ProbeError('delete_not_confirmed', 'BLOCKED' if status in {401, 403} else 'UNKNOWN',
                                 http_status=status)
            self.evidence.mark_deleted(alias)
            self._note(fmt, 'delete', 'PASS', object=alias, http_status=status)
            for mode in ('anonymous', 'signed'):
                url = resource if mode == 'anonymous' else private_url
                try:
                    status, _, _ = await request(self.http, 'GET', url)
                    state = 'PASS' if status == 404 else 'FAILED' if status == 200 else 'BLOCKED'
                    self._note(fmt, 'post_delete_' + mode, state, object=alias, http_status=status)
                except ProbeError as exc:
                    self._note(fmt, 'post_delete_' + mode, exc.status, object=alias, **exc.detail)
        except ProbeError as exc:
            self._note(fmt, 'delete', exc.status, object=alias, **exc.detail)


def object_url(obj):
    """恢复本批次上传时的对象路径，忽略所有临时签名参数。"""
    url = 'https://' + _host(obj['bucket'], obj['region']) + obj['url_path']
    return _resource(obj['bucket'], obj['region'], obj['object_key'], url)
