"""生成 IT 报单样例，并可向固定测试收件人投递一次。"""

import re
import smtplib
import ssl
from email.message import EmailMessage

from .cos import object_url
from .evidence import ProbeError
from .settings import require_env


ADDRESS = re.compile(r"[A-Za-z0-9.!#$%&'*+/=?^_`{|}~-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,24}")


def body(evidence, objects, urls=None):
    """生成只含合成描述和资源引用的邮件骨架。"""
    lines = ['集成探针测试报单', f'测试批次 {evidence.path.name}',
             '故障描述：合成环境中的演示故障。', '附件引用']
    for index, obj in enumerate(objects):
        ref = urls[index] if urls is not None else f'资源别名 {obj["id"]}'
        lines.append(f'- {obj["fixture"]} — {ref}')
    return '\n'.join(lines) + '\n'


async def send(evidence, objects, config, cos):
    """明确授权后只向预设测试收件人发送，保留发送结果未知的边界。"""
    sender, recipient, password = require_env('PROBE_SMTP_USERNAME', 'PROBE_SMTP_TEST_RECIPIENT', 'PROBE_SMTP_PASSWORD')
    host, port = config.get('host', ''), config.get('port', 465)
    if (not isinstance(host, str) or not re.fullmatch(r'[A-Za-z0-9.-]{1,253}', host)
            or type(port) is not int or not 1 <= port <= 65535
            or not ADDRESS.fullmatch(sender) or not ADDRESS.fullmatch(recipient)):
        raise ProbeError('invalid_smtp_test_configuration', 'BLOCKED')
    signed = config.get('signed_links', False) is True
    urls = []
    for obj in objects:
        url = object_url(obj)
        if signed:
            url = cos.signed_url(url, await cos.credential())
        urls.append(url)
    message = EmailMessage()
    message['Subject'] = f'[测试] 集成探针 {evidence.path.name}'
    message['From'] = sender
    message['To'] = recipient
    message.set_content(body(evidence, objects, urls))
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    context.load_default_certs()
    phase = 'login'
    try:
        with smtplib.SMTP_SSL(host, port, timeout=10, context=context) as server:
            server.login(sender, password)
            phase = 'submit'
            server.send_message(message, from_addr=sender, to_addrs=[recipient])
            phase = 'accepted'
    except (smtplib.SMTPException, OSError):
        if phase != 'accepted':
            raise ProbeError('smtp_' + phase + '_error', 'UNKNOWN' if phase == 'submit' else 'FAILED') from None
    evidence.add('LIVE', 'workflow.email-send', 'smtp_acceptance', 'PASS', attachment_links=len(urls), signed=signed)
