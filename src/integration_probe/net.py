"""为探针提供独立、单次、限时、限量的 HTTP 传输。"""

import asyncio
import re
import ssl
from contextlib import asynccontextmanager

import httpx

from .evidence import ProbeError


LIMIT = 16 * 1024 * 1024


def client():
    """禁用重试、重定向、环境代理和 TLS 密钥日志。"""
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    ctx.load_default_certs()
    return httpx.AsyncClient(transport=httpx.AsyncHTTPTransport(verify=ctx, retries=0, trust_env=False),
                             timeout=httpx.Timeout(20, connect=8), trust_env=False, follow_redirects=False)


@asynccontextmanager
async def stream(http, method, url, timeout=25, **kwargs):
    """把网络异常映射为固定分类，原始 URL 和请求内容不进日志。"""
    headers = {**kwargs.pop('headers', {}), 'Accept-Encoding': 'identity'}
    try:
        async with asyncio.timeout(timeout), http.stream(method, url, headers=headers, **kwargs) as response:
            if response.headers.get('content-encoding', 'identity').lower() not in {'', 'identity'}:
                raise ProbeError('unexpected_compressed_response', 'UNKNOWN')
            yield response
    except (TimeoutError, httpx.TimeoutException):
        raise ProbeError('timeout', 'UNKNOWN') from None
    except (httpx.HTTPError, OSError):
        raise ProbeError('network_or_stream_error', 'UNKNOWN') from None


async def request(http, method, url, limit=LIMIT, **kwargs):
    """有界读取响应，同时保留非 2xx 状态用于权限验证。"""
    async with stream(http, method, url, **kwargs) as response:
        data = bytearray()
        if method != 'HEAD' and response.status_code < 300:
            async for chunk in response.aiter_bytes():
                if len(data) + len(chunk) > limit:
                    raise ProbeError('response_size_limit')
                data.extend(chunk)
        return response.status_code, response.headers, bytes(data)


def error_code(value):
    """仅将可识别的机器错误码放入报告。"""
    if type(value) in {str, int} and re.fullmatch(r'(?:[0-9]{1,10}|[A-Z][A-Za-z]{1,30}(?:\.[A-Z][A-Za-z0-9]{1,40}){0,2})', str(value)):
        return str(value)
    return None
