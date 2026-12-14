import os
import base64
import binascii
import re
import tomllib
from dataclasses import dataclass, field, replace
from pathlib import Path
from threading import TIMEOUT_MAX
from urllib.parse import urlsplit

from .models import ChatError


ADP_CHAT_URL = "https://wss.lke.cloud.tencent.com/adp/v2/chat"
DEFAULT_CALLBACK_PATH = "/wecom/callback"


@dataclass(frozen=True, slots=True)
class ChatConfig:
    """从一份 TOML 读取的不可变配置，可用于多次对话。"""

    app_key: str = field(repr=False)
    user_id: str
    visitor_id: str = ""
    user_name: str = ""
    chat_timeout_seconds: float = 180
    stream: bool = False
    streaming_throttle: int = 0
    system_role: str = field(default="", repr=False)
    search_network: str = ""
    workflow_status: str = ""
    enable_multi_intent: bool | None = None
    log_enabled: bool = True
    log_level: str = "INFO"
    log_file: str = "logs/adp_chat.log"
    log_max_bytes: int = 5_242_880
    log_backup_count: int = 3
    log_answer_chars: int = 0
    log_question: bool = True
    log_answer: bool = True
    events_retention_days: int = 14
    session_file: str = "runtime/session.json"
    corp_id: str = ""
    agent_id: int = 0
    adp_application: str = ""
    gateway_enabled: bool = False
    callback_token: str = field(default="", repr=False)
    encoding_aes_key: str = field(default="", repr=False)
    messages_dir: str = "runtime/messages"
    database_file: str = ""
    callback_max_bytes: int = 65536
    max_unfinished_messages: int = 2000
    max_active_requests: int = 1000
    max_send_tasks: int = 128
    database_write_queue: int = 2048
    adp_url: str = ADP_CHAT_URL
    adp_response_max_bytes: int = 1_048_576
    notification_mode: str = "disabled"
    gateway_environment: str = "test"
    wecom_app_secret: str = field(default="", repr=False)
    send_timeout_seconds: float = 15
    image_allowed_hosts: list[str] = field(default_factory=lambda: ["*"])
    image_prepare_timeout_seconds: float = 30
    image_prepare_budget_mib: int = 256
    callback_url: str = ""
    mixed_message_delay_seconds: float = 2
    diagnostics_enabled: bool = False
    diagnostic_adp_user_id: str = ""
    inbound_media_enabled: bool = False
    inbound_media_max_mib: int = 20
    inbound_media_tasks: int = 2
    inbound_media_timeout_seconds: float = 90
    cos_bot_biz_id: str = ""
    cos_region: str = ""
    cos_allow_public_read: bool = False
    cos_retention_days: int = 30
    adp_attachment_mode: str = "url_text"

    def __post_init__(self) -> None:
        """统一校验文件加载和 Python 直接构造的配置。"""
        for section, fields in _SECTIONS.items():
            for key, allowed in fields.items():
                value = getattr(self, key)
                if key == "enable_multi_intent" and value is None:
                    continue
                types = allowed if isinstance(allowed, tuple) else (allowed,)
                if type(value) not in types:
                    raise ChatError("config", "invalid_type", f"配置字段 [{section}].{key} 类型错误。")
        if not self.app_key.strip() or not self.user_id.strip():
            raise ChatError("config", "missing_identity", "请填写 [adp] 的 app_key 和 user_id。")
        if (not 1 <= self.inbound_media_max_mib <= 50 or not 1 <= self.inbound_media_tasks <= 8
                or not 5 <= self.inbound_media_timeout_seconds <= 300 or not 1 <= self.cos_retention_days <= 365
                or self.adp_attachment_mode not in {"url_text", "native_file", "custom_variables"}):
            raise ChatError("config", "invalid_inbound_media_limits", "附件处理的资源限制或 ADP 映射模式无效。")
        if self.inbound_media_enabled and (
                not self.gateway_enabled or not self.wecom_app_secret.strip() or not self.cos_allow_public_read
                or not re.fullmatch(r"[0-9]{5,30}", self.cos_bot_biz_id)
                or not re.fullmatch(r"[a-z]+-[a-z0-9-]{2,26}", self.cos_region)):
            raise ChatError("config", "invalid_inbound_media_config",
                            "附件入站需要启用企微网关、配置应用 Secret 与 ADP BotBizId、地域，并授权公开读取。")
        if not 0 < self.chat_timeout_seconds <= TIMEOUT_MAX:
            raise ChatError("config", "invalid_timeout", "配置字段 chat_timeout_seconds 超出系统支持的超时范围。")
        if self.streaming_throttle < 0:
            raise ChatError("config", "invalid_range", "流式节流超出有效范围。")
        for key in ("search_network", "workflow_status"):
            if getattr(self, key) not in ("", "enable", "disable"):
                raise ChatError("config", "invalid_option", f"配置字段 {key} 的取值无效。")
        if self.log_level not in ("DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"):
            raise ChatError("config", "invalid_option", "日志级别必须是 DEBUG、INFO、WARNING、ERROR 或 CRITICAL。")
        if not self.log_file.strip() or self.log_max_bytes <= 0 or self.log_backup_count < 1 or self.log_answer_chars < 0:
            raise ChatError("config", "invalid_logging", "日志路径、轮转参数和旧日志配置必须有效。")
        if not 1 <= self.events_retention_days <= 3650:
            raise ChatError("config", "invalid_logging", "网关事件保留天数必须在1至3650之间。")
        if not self.session_file.strip() or "\0" in self.session_file:
            raise ChatError("config", "invalid_session_path", "会话文件路径不能为空或含有空字符。")
        scope = (self.corp_id, self.agent_id, self.adp_application)
        if any(scope) and (
            not self.corp_id or not self.adp_application or self.agent_id <= 0
            or any(value != value.strip() or any(ord(c) < 32 for c in value)
                   for value in (self.corp_id, self.adp_application))
        ):
            raise ChatError("config", "invalid_wecom_scope", "[wecom] 的企业、应用 ID 和固定 ADP 逻辑应用名必须完整有效。")
        if (not self.messages_dir.strip() or "\0" in self.messages_dir
                or self.database_file and (not self.database_file.strip() or "\0" in self.database_file)
                or not 1024 <= self.callback_max_bytes <= 1_048_576 or self.max_unfinished_messages < 1
                or not 1 <= self.max_active_requests <= 10_000 or not 1 <= self.max_send_tasks <= 1000
                or not 1 <= self.database_write_queue <= 20_000):
            raise ChatError("config", "invalid_gateway_resources", "网关数据库路径或资源保护配置无效。")
        if self.gateway_enabled:
            database = self.gateway_database_path.resolve()
            database_paths = {database, *(database.with_name(database.name + suffix)
                                           for suffix in ("-wal", "-shm", ".lock"))}
            if database_paths & {Path(self.session_file).resolve(), Path(self.log_file).resolve()}:
                raise ChatError("config", "invalid_gateway_resources", "消息数据库、会话文件及日志必须使用独立路径。")
            try:
                valid_key = len(self.encoding_aes_key) == 43 and len(base64.b64decode(self.encoding_aes_key + "=", validate=True)) == 32
            except (ValueError, binascii.Error):
                valid_key = False
            if (not all(scope) or not valid_key or not self.callback_token.isascii()
                    or not self.callback_token.isalnum() or len(self.callback_token) > 32):
                raise ChatError("config", "invalid_gateway_credentials", "启用网关需要完整身份作用域和有效的回调测试 Token/AES 密钥。")
        if self.callback_url:
            try:
                callback = urlsplit(self.callback_url)
                callback_port = callback.port
                valid_callback = (
                    self.callback_url.isascii() and not any(c.isspace() or ord(c) < 32 for c in self.callback_url)
                    and callback.scheme in ("http", "https") and bool(callback.hostname)
                    and re.fullmatch(r"[A-Za-z0-9.-]+|[0-9A-Fa-f:]+", callback.hostname or "") is not None
                    and (callback_port is None or 1 <= callback_port <= 65535)
                    and callback.username is None and callback.password is None
                    and not callback.query and not callback.fragment and not callback.netloc.endswith(":")
                    and re.fullmatch(r"/[A-Za-z0-9_./-]*", callback.path) is not None
                    and "//" not in callback.path
                    and not any(part in (".", "..") for part in callback.path.split("/"))
                    and not any(callback.path == reserved or callback.path.startswith(reserved + "/")
                                for reserved in ("/api", "/healthz", "/docs", "/redoc", "/openapi.json"))
                )
            except ValueError:
                valid_callback = False
            if not valid_callback:
                raise ChatError("config", "invalid_callback_url", "回调地址须为无凭据、查询或片段的HTTP(S) URL，且使用独立的静态接收路径。")
        try:
            target = urlsplit(self.adp_url)
            port = target.port
        except ValueError:
            raise ChatError("config", "invalid_adp_url", "网关 ADP 地址格式无效。") from None
        if (self.adp_url != ADP_CHAT_URL and (target.scheme not in ("http", "https")
                or target.hostname not in ("127.0.0.1", "localhost", "::1")
                or target.path != "/adp/v2/chat" or target.query or target.fragment
                or target.username is not None or target.password is not None or port == 0)):
            raise ChatError("config", "invalid_adp_url", "网关 ADP 地址只允许正式 HTTPS 端点或本机 Fake 端点。")
        if not 16_384 <= self.adp_response_max_bytes <= 1_048_576:
            raise ChatError("config", "invalid_gateway_resources", "ADP 流物理大小保护须在16KiB至1MiB之间。")
        if (self.notification_mode not in {"disabled", "simulated", "wecom"}
                or self.gateway_environment not in {"test", "production"}
                or (self.notification_mode == "simulated" and self.gateway_environment != "test")
                or not 0 < self.send_timeout_seconds <= TIMEOUT_MAX):
            raise ChatError("config", "invalid_notification", "通知模式、环境或超时配置无效。")
        if not 0 <= self.mixed_message_delay_seconds <= TIMEOUT_MAX:
            raise ChatError("config", "invalid_notification", "图文消息间隔必须在0至系统支持的秒数范围之间。")
        if (not 0 < self.image_prepare_timeout_seconds <= 300 or not 20 <= self.image_prepare_budget_mib <= 3072
                or len(self.image_allowed_hosts) > 32
                or any(not isinstance(host, str) or len(host) > 253
                       or (host != "*" and re.fullmatch(r"[a-z0-9](?:[a-z0-9-]*[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]*[a-z0-9])?)+", host) is None)
                       for host in self.image_allowed_hosts)):
            raise ChatError("config", "invalid_image_limits", "图片来源、准备超时或内存预算无效；空列表禁用下载。")

    @property
    def gateway_database_path(self) -> Path:
        """旧目录配置只定位旁边的新库。默认 messages 对应同级 gateway.sqlite3。"""
        if self.database_file:
            return Path(self.database_file)
        legacy = Path(self.messages_dir)
        name = "gateway" if legacy.name == "messages" else legacy.name or "gateway"
        return legacy.parent / f"{name}.sqlite3"

    @property
    def callback_path(self) -> str:
        """从已校验的对外URL取得接收路径；主机/端口不接管部署监听或触发出站。"""
        return urlsplit(self.callback_url).path if self.callback_url else DEFAULT_CALLBACK_PATH


_SECTIONS = {
    "adp": {
        "app_key": str, "user_id": str, "visitor_id": str, "user_name": str,
    },
    "chat": {
        "chat_timeout_seconds": (int, float), "stream": bool,
        "streaming_throttle": int, "system_role": str, "search_network": str,
        "workflow_status": str, "enable_multi_intent": bool,
    },
    "session": {"session_file": str},
    "inbound_media": {
        "inbound_media_enabled": bool, "inbound_media_max_mib": int, "inbound_media_tasks": int,
        "inbound_media_timeout_seconds": (int, float), "adp_attachment_mode": str,
    },
    "adp_cos": {"cos_bot_biz_id": str, "cos_region": str, "cos_allow_public_read": bool, "cos_retention_days": int},
    "diagnostics": {
        "diagnostics_enabled": bool, "diagnostic_adp_user_id": str,
    },
    "wecom": {
        "corp_id": str, "agent_id": int, "adp_application": str, "gateway_enabled": bool,
        "callback_url": str, "callback_token": str, "encoding_aes_key": str, "messages_dir": str,
        "database_file": str, "database_write_queue": int,
        "callback_max_bytes": int, "max_unfinished_messages": int, "max_active_requests": int, "max_send_tasks": int,
        "adp_url": str, "adp_response_max_bytes": int,
        "notification_mode": str, "gateway_environment": str, "wecom_app_secret": str,
        "send_timeout_seconds": (int, float),
        "mixed_message_delay_seconds": (int, float),
        "image_allowed_hosts": list, "image_prepare_timeout_seconds": (int, float), "image_prepare_budget_mib": int,
    },
    "logging": {
        "log_enabled": bool, "log_level": str, "log_file": str,
        "log_max_bytes": int, "log_backup_count": int,
        "log_answer_chars": int, "log_question": bool, "log_answer": bool,
        "events_retention_days": int,
    },
}


def default_config_path() -> Path:
    """开发时定位源码根配置，安装部署时通过显式环境变量绑定外置配置。"""
    configured = os.environ.get("ADP_CONFIG_FILE")
    return Path(configured) if configured else Path(__file__).resolve().parents[2] / "config.toml"


def load_config(path: str | Path | None = None) -> ChatConfig:
    """读取当前应用配置；服务器专用部署表由部署脚本独立校验。"""
    path = Path(path) if path is not None else default_config_path()
    try:
        with path.open("rb") as source:
            data = tomllib.load(source)
    except (UnicodeError, tomllib.TOMLDecodeError):
        raise ChatError("config", "invalid_toml", "配置文件必须是有效的 UTF-8 TOML。") from None
    except (OSError, TypeError, ValueError):
        raise ChatError("config", "unreadable", "无法读取配置文件，请检查路径和权限。") from None

    values = {}
    for name, group in data.items():
        # 部署 IP/端口只由服务器脚本校验，不影响本地入口或进入 ADP 配置。
        if name == "deployment" and isinstance(group, dict):
            continue
        if name not in _SECTIONS or not isinstance(group, dict):
            raise ChatError("config", "unknown_section", "配置包含未知分组或分组格式错误。")
        for key, value in group.items():
            if name == "diagnostics" and key in (
                "diagnostic_token", "diagnostic_adp_app_key", "diagnostic_wecom_user_id",
            ):
                # 兼容升级前的配置。旧选项不参与启用、AppKey 选择或收件人选择。
                continue
            if key not in _SECTIONS[name]:
                raise ChatError("config", "unknown_key", f"配置分组 [{name}] 包含未知字段。")
            values[key] = value

    values.setdefault("app_key", "")
    values.setdefault("user_id", "")
    if "log_answer_chars" in values:
        # 显式旧零值保留关正文的意图，正值开启完整回答。新字段优先。
        values.setdefault("log_answer", values["log_answer_chars"] != 0)
    config = ChatConfig(**values)
    log_path = Path(config.log_file)
    if not log_path.is_absolute():
        config = replace(config, log_file=str(Path(path).absolute().parent / log_path))
    session_path = Path(config.session_file)
    if not session_path.is_absolute():
        config = replace(config, session_file=str(Path(path).absolute().parent / session_path))
    messages_path = Path(config.messages_dir)
    if not messages_path.is_absolute():
        config = replace(config, messages_dir=str(Path(path).absolute().parent / messages_path))
    if config.database_file and not Path(config.database_file).is_absolute():
        config = replace(config, database_file=str(Path(path).absolute().parent / config.database_file))
    return config
