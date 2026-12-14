"""已确认企业、应用和员工身份的入站消息。"""

from dataclasses import dataclass
import re


MEDIA_KINDS = frozenset({"image", "voice", "video", "file"})


def is_employee_id(value: object) -> bool:
    """遵守官方成员账号格式，首字符字母数字，排除@all与多人分隔符。"""
    return isinstance(value, str) and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_@.\-]{0,63}", value) is not None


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

    def valid_content(self) -> bool:
        """不同消息类型各有一种持久化输入，拒绝不完整或矛盾的组合。"""
        if self.msg_type in MEDIA_KINDS:
            return self.content is None and valid_media_id(self.media_id)
        if self.msg_type == "unknown":
            return self.content is None and self.media_id is None and self.filename is None
        return (self.msg_type in {"text", "location", "link"} and self.media_id is None
                and self.filename is None and isinstance(self.content, str) and bool(self.content.strip()))


def valid_media_id(value: object) -> bool:
    """匹配由官方素材 API 使用的有界不透明引用。"""
    return isinstance(value, str) and re.fullmatch(r"[A-Za-z0-9_+=/.-]{1,512}", value) is not None
