"""腾讯云 API TC3 与对象存储 REST 签名和对象地址约束。"""

import hashlib
import hmac
import re
from datetime import datetime, timezone
from urllib.parse import quote, unquote, urlsplit

HOST = 'lke.tencentcloudapi.com'
ACTION = 'DescribeStorageCredential'


def _hmac(key, value, algorithm='sha256'):
    """按腾讯签名算法计算原始 HMAC 字节。"""
    return hmac.digest(key, value.encode(), algorithm)


def tc3(body, secret_id, secret_key, region, timestamp, token=None):
    """按 TC3-HMAC-SHA256 签名实际发出的 UTF-8 JSON 字节。"""
    day = datetime.fromtimestamp(timestamp, timezone.utc).strftime('%Y-%m-%d')
    scope = f'{day}/lke/tc3_request'
    signed = 'content-type;host;x-tc-action'
    content_type = 'application/json; charset=utf-8'
    canonical = (f'POST\n/\n\ncontent-type:{content_type}\nhost:{HOST}\nx-tc-action:{ACTION.lower()}\n\n'
                 f'{signed}\n{hashlib.sha256(body).hexdigest()}')
    signing = f'TC3-HMAC-SHA256\n{timestamp}\n{scope}\n{hashlib.sha256(canonical.encode()).hexdigest()}'
    signing_key = _hmac(_hmac(_hmac(('TC3' + secret_key).encode(), day), 'lke'), 'tc3_request')
    signature = _hmac(signing_key, signing).hex()
    headers = {'Content-Type': content_type, 'Host': HOST, 'X-TC-Action': ACTION, 'X-TC-Version': '2023-11-30',
               'X-TC-Region': region, 'X-TC-Timestamp': str(timestamp),
               'Authorization': f'TC3-HMAC-SHA256 Credential={secret_id}/{scope}, SignedHeaders={signed}, Signature={signature}'}
    if token:
        headers['X-TC-Token'] = token
    return headers


def _host(bucket, region):
    """只允许官方内置 COS 标准桶域名。"""
    if (not isinstance(bucket, str) or not re.fullmatch(r'[a-z0-9][a-z0-9-]{0,62}-[0-9]{5,20}', bucket)
            or not isinstance(region, str) or not re.fullmatch(r'[a-z]+-[a-z0-9-]{2,26}', region)):
        raise ValueError('invalid_cos_bucket_or_region')
    return f'{bucket}.cos.{region}.myqcloud.com'


def _resource(bucket, region, key, supplied=None):
    """优先保留平台返回的编码。无 URL 时沿用 COS SDK 的单前导斜杠规则。"""
    host = _host(bucket, region)
    if not isinstance(key, str) or not re.fullmatch(r'/[A-Za-z0-9._/-]{5,1000}', key) or any(
            part in {'.', '..', ''} for part in key[1:].split('/')):
        raise ValueError('invalid_cos_upload_path')
    if supplied:
        if not isinstance(supplied, str) or len(supplied) > 8192:
            raise ValueError('unexpected_cos_url')
        parts = urlsplit(supplied)
        if (parts.scheme != 'https' or parts.netloc != host or parts.fragment
                or (unquote(parts.path) != key and unquote(parts.path[1:]) != key)):
            raise ValueError('unexpected_cos_url')
        return supplied
    return 'https://' + host + '/' + '%2F' + quote(key[1:], safe='/')


def cos_signature(method, url, credentials, start, end):
    """按 COS REST 签名协议绑定 HTTP 方法、已解码路径和 Host。"""
    parts = urlsplit(url)
    period = f'{start};{end}'
    key = _hmac(credentials['TmpSecretKey'].encode(), period, 'sha1').hex()
    http_string = f'{method.lower()}\n{unquote(parts.path)}\n\nhost={parts.netloc}\n'
    signing = f'sha1\n{period}\n{hashlib.sha1(http_string.encode()).hexdigest()}\n'
    return {'q-sign-algorithm': 'sha1', 'q-ak': credentials['TmpSecretId'], 'q-sign-time': period,
            'q-key-time': period, 'q-header-list': 'host', 'q-url-param-list': '',
            'q-signature': _hmac(key.encode(), signing, 'sha1').hex()}
