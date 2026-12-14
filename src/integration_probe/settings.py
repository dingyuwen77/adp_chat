"""探针专用设置，所有凭据只从专用环境变量读取。"""

import os
import tomllib
from pathlib import Path

from .evidence import ProbeError


ROOT = Path(__file__).resolve().parents[2]
STATE = ROOT / 'runtime' / 'integration-probe'
CONFIG = STATE / 'probe.toml'


def settings(path):
    """仅打开显式指定的 probe.toml 或专用模板。"""
    if path.name not in {'probe.toml', 'probe.example.toml'}:
        raise ProbeError('expected_probe_toml', 'BLOCKED')
    try:
        with path.open('rb') as stream:
            data = tomllib.load(stream)
    except FileNotFoundError:
        raise ProbeError('probe_configuration_missing', 'BLOCKED') from None
    except (OSError, ValueError):
        raise ProbeError('probe_configuration_unreadable') from None
    if type(data.get('integration_probe')) is not dict or data['integration_probe'].get('version') != 1:
        raise ProbeError('invalid_probe_config')
    if any(type(data[k]) is not dict for k in ('wecom', 'cos', 'adp', 'mail') if k in data):
        raise ProbeError('invalid_probe_section')
    return data


def require_env(*names):
    """错误仅列出缺失变量名，不显示任何变量值。"""
    missing = [name for name in names if not os.environ.get(name)]
    if missing:
        raise ProbeError('missing_probe_environment', 'BLOCKED', variables=missing)
    return tuple(os.environ[name] for name in names)


def authorized(enabled, action):
    """真实副作用要求与操作对应的明确开关。"""
    if not enabled:
        raise ProbeError('authorization_required', 'BLOCKED', switch=action)
