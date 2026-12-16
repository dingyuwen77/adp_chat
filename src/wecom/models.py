"""已确认企业、应用和员工身份的入站消息。"""

import re
from dataclasses import dataclass, field
from urllib.parse import urlsplit


MEDIA_KINDS = frozenset({"image", "voice", "video", "file"})
_DNS_LABEL = r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?"
_PIC_AUTHORITY = re.compile(rf"((?:{_DNS_LABEL}\.)+[a-z](?:[a-z0-9-]{{0,61}}[a-z0-9])?)(?::443)?", re.I | re.ASCII)
_LOCAL_SUFFIXES = (".localhost", ".localdomain", ".local", ".internal", ".lan", ".home.arpa", ".onion")


def is_employee_id(value: object) -> bool:
    """遵守官方成员账号格式，首字符字母数字，排除@all与多人分隔符。"""
    return isinstance(value, str) and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_@.\-]{0,63}", value) is not None


def valid_pic_url(value: object) -> bool:
    """接受 HTTPS DNS 地址与默认端口，校验时不解析 DNS 或重写签名地址。"""
    if not isinstance(value, str) or not 1 <= len(value) <= 4096:
        return False
    if (not re.fullmatch(r"[A-Za-z0-9:/?\[\]@!$&'()*+,;=_.~%\-]+", value)
            or re.search(r"%(?![0-9a-f]{2})|%(?:[01][0-9a-f]|7f)", value, re.I)):
        return False
    try:
        url = urlsplit(value)
    except ValueError:
        return False
    authority = _PIC_AUTHORITY.fullmatch(url.netloc)
    if url.scheme != "https" or authority is None:
        return False
    host = authority[1].lower()
    return len(host) <= 253 and not host.endswith(_LOCAL_SUFFIXES) and host != "home.arpa"


@dataclass(frozen=True, slots=True)
class InboundMessage:
    """单条可信入站；模拟密钥产生的身份仅代表测试输入。"""

    corp_id: str
    agent_id: int
    user_id: str
    msg_id: str
    content: str | None
    create_time: int
    msg_type: str = "text"
    media_id: str | None = None
    filename: str | None = None
    pic_url_invalid: bool = field(default=False, kw_only=True)
    pic_url: str | None = field(default=None, repr=False)

    def valid_content(self) -> bool:
        """不同消息类型各有一种持久化输入，拒绝不完整或矛盾的组合。"""
        if self.msg_type == "image":
            # 即使缺少可用来源，也交给 Worker 可靠保存失败并通知员工。
            return (self.content is None and (self.media_id is None or valid_media_id(self.media_id))
                    and (self.pic_url is None or (not self.pic_url_invalid and valid_pic_url(self.pic_url))))
        if self.pic_url is not None or self.pic_url_invalid:
            return False
        if self.msg_type in MEDIA_KINDS:
            return self.content is None and valid_media_id(self.media_id)
        if self.msg_type == "unknown":
            return self.content is None and self.media_id is None and self.filename is None
        return (self.msg_type in {"text", "location", "link"} and self.media_id is None
                and self.filename is None and isinstance(self.content, str) and bool(self.content.strip()))


def valid_media_id(value: object) -> bool:
    """匹配由官方素材 API 使用的有界不透明引用。"""
    return isinstance(value, str) and re.fullmatch(r"[A-Za-z0-9_+=/.-]{1,512}", value) is not None
