"""集成探针独立入口；通过显式命令和开关触发真实调用。"""

import argparse
import asyncio
import logging
import sqlite3
import sys
from pathlib import Path

import uvicorn

from core.models import ChatError

from . import mail
from .adp import ADP
from .cos import COS
from .evidence import CHAT_CASES, FORMATS, WECOM_TYPES, Evidence, ProbeError
from .fixtures import generate
from .net import client
from .settings import CONFIG, STATE, authorized, settings
from .wecom import create_app


def arguments():
    """解析不含任何明文凭据的命令行参数。"""
    parser = argparse.ArgumentParser(description='adp_chat 阶段 0 集成探针')
    parser.add_argument('--run', required=True, help='隔离批次别名')
    parser.add_argument('--config', type=Path, default=CONFIG)
    modes = parser.add_subparsers(dest='command', required=True)
    fixtures = modes.add_parser('fixtures', help='生成本批次的独立合成文件')
    fixtures.add_argument('--format', action='append', choices=FORMATS)
    modes.add_parser('fixtures-cleanup', help='清理本批次的生成文件')
    server = modes.add_parser('serve-wecom', help='运行企微独立探针')
    server.add_argument('--host', default='127.0.0.1')
    server.add_argument('--port', type=int, default=8760)
    server.add_argument('--allow-callback', action='store_true')
    server.add_argument('--allow-media', action='store_true')
    server.add_argument('--simulate', action='store_true', help='标记本机人工构造的回调，禁止下载真实素材')
    start = modes.add_parser('attempt-start', help='开始一次企微人工发送观测')
    start.add_argument('kind', choices=WECOM_TYPES)
    finish = modes.add_parser('attempt-end', help='结束一次企微人工发送观测')
    finish.add_argument('client_result', choices=['sent', 'ui_rejected', 'ui_option_absent', 'unsure'])
    upload = modes.add_parser('cos-upload', help='验证 COS 授权、上传、访问权限和下载')
    upload.add_argument('fixtures', nargs='*', metavar='FIXTURE')
    upload.add_argument('--allow-upload', action='store_true')
    upload.add_argument('--allow-public', action='store_true')
    for cmd in ('cos-check', 'cos-cleanup'):
        sub = modes.add_parser(cmd)
        sub.add_argument('objects', nargs='+', metavar='OBJECT')
        sub.add_argument('--allow-read' if cmd == 'cos-check' else '--allow-delete', action='store_true')
    listing = modes.add_parser('objects', help='查看 COS 对象别名')
    listing.add_argument('--show-private-paths', action='store_true')
    chat = modes.add_parser('adp', help='运行一个 ADP V2 对话验证场景')
    chat.add_argument('case', choices=CHAT_CASES)
    chat.add_argument('--object', action='append', default=[], metavar='OBJECT')
    chat.add_argument('--external', action='append', default=[], metavar='FIXTURE=PROBE_RESOURCE_NAME')
    chat.add_argument('--allow-adp', action='store_true')
    chat.add_argument('--allow-external', action='store_true')
    chat.add_argument('--signed', action='store_true', help='显式允许申请内置 COS 下载凭据')
    email = modes.add_parser('mail', help='默认生成脱敏报单正文')
    email.add_argument('objects', nargs='*', metavar='OBJECT')
    email.add_argument('--allow-mail', action='store_true')
    verify = modes.add_parser('recipient-check', help='记录收件人实测结果')
    verify.add_argument('result', choices=['received_and_opened', 'received_access_denied', 'not_received', 'not_tested'])
    verify.add_argument('objects', nargs='*', metavar='OBJECT')
    modes.add_parser('report', help='重新生成当前批次脱敏报告')
    return parser.parse_args()


def _local(args, evidence):
    """处理完全离线的生成、观测窗口和报告动作。"""
    cmd = args.command
    if cmd == 'fixtures':
        try:
            manifest = generate(evidence.path / 'fixtures', dict.fromkeys(args.format or FORMATS))
        except FileExistsError:
            raise ProbeError('fixtures_already_exist') from None
        for file, item in manifest.items():
            capability = 'cos.' + file.rsplit('.', 1)[-1]
            evidence.add('LOCAL', capability, 'fixture', 'BLOCKED' if 'blocked' in item else 'PASS',
                         fixture=file, **{key: item[key] for key in ('blocked', 'sha256', 'size') if key in item})
        print(f'样本目录 {evidence.path / "fixtures"}')
    elif cmd == 'fixtures-cleanup':
        directory = evidence.path / 'fixtures'
        if directory.is_symlink():
            raise ProbeError('symlink_fixture_directory')
        if directory.exists():
            names = {'manifest.json'} | {f'probe-{n}.{fmt}' for fmt in FORMATS for n in (1, 2)}
            if any(entry.name not in names or not entry.is_file() or entry.is_symlink() for entry in directory.iterdir()):
                raise ProbeError('unexpected_fixture_directory_content')
            for entry in directory.iterdir():
                entry.unlink()
            directory.rmdir()
    elif cmd == 'attempt-start':
        print(evidence.begin_attempt(args.kind))
    elif cmd == 'attempt-end':
        print(evidence.end_attempt(args.client_result))
    elif cmd == 'objects':
        for obj in evidence.objects():
            detail = f'{obj["id"]} {obj["fixture"]} {obj["created"]} upload={obj["write_state"]} delete_ack={bool(obj["deleted"])}'
            if args.show_private_paths:
                detail += f' {obj["bucket"]} {obj["region"]} {obj["object_key"]}'
            print(detail)
    elif cmd == 'recipient-check':
        objects = [evidence.object(alias)['id'] for alias in args.objects]
        evidence.add('MANUAL', 'workflow.recipient-access', 'email_and_links', 'NOT_TESTED' if args.result == 'not_tested'
                     else 'PASS' if args.result == 'received_and_opened' else 'FAILED',
                     result=args.result, objects=objects)
    elif cmd == 'mail' and not args.allow_mail:
        objects = [evidence.object(alias) for alias in args.objects]
        (evidence.path / 'mail-preview.txt').write_text(mail.body(evidence, objects), encoding='utf-8')
        evidence.add('LOCAL', 'workflow.email-body', 'local_preview', 'PASS', attachment_references=len(objects))
    else:
        return cmd == 'report'
    return True


async def _online(args, evidence, data):
    """调用指定平台，确保开关校验发生在首个网络动作之前。"""
    cmd = args.command
    cos_config = data.get('cos', {})
    async with client() as http:
        if cmd == 'adp':
            authorized(args.allow_adp, '--allow-adp')
            if args.external:
                authorized(args.allow_external, '--allow-external')
            external = []
            for entry in args.external:
                name, sep, env = entry.partition('=')
                if not sep:
                    raise ProbeError('expected_fixture_equals_environment')
                external.append((name, env))
            cos = COS(http, evidence, cos_config) if args.signed else None
            adp = ADP(http, evidence, data.get('adp', {}))
            await adp.run(args.case, args.object, external, cos, args.signed)
        elif cmd == 'mail':
            authorized(args.allow_mail, '--allow-mail')
            objects = [evidence.object(alias) for alias in args.objects]
            if any(obj['deleted'] or not obj['etag'] for obj in objects):
                raise ProbeError('cos_upload_unconfirmed_or_deleted', 'BLOCKED')
            config = data.get('mail', {})
            cos = COS(http, evidence, cos_config) if config.get('signed_links') is True and objects else None
            await mail.send(evidence, objects, config, cos)
        else:
            if cmd == 'cos-upload':
                authorized(args.allow_upload, '--allow-upload')
                cos = COS(http, evidence, cos_config)
                names = args.fixtures or [f'probe-1.{fmt}' for fmt in FORMATS]
                if len(names) > 30 or set(names) - {f'probe-{i}.{fmt}' for fmt in FORMATS for i in (1, 2)}:
                    raise ProbeError('invalid_fixture_selection')
                for name in dict.fromkeys(names):
                    alias = await cos.upload(name, args.allow_public)
                    if alias is not None:
                        print(f'{name} {alias}')
            else:
                authorized(args.allow_read if cmd == 'cos-check' else args.allow_delete,
                           '--allow-read' if cmd == 'cos-check' else '--allow-delete')
                objects = [evidence.object(alias) for alias in dict.fromkeys(args.objects)]
                cos = COS(http, evidence, cos_config)
                for obj in objects:
                    if cmd == 'cos-check':
                        await cos.inspect(obj, stage_prefix='retention_')
                    elif not obj['deleted']:
                        await cos.cleanup(obj)


def _failure(args, evidence, exc):
    """以脱敏状态报告可操作失败，并保留具体涉及的能力。"""
    if args.command == 'adp':
        names = ['adp.' + args.case]
    elif args.command == 'serve-wecom':
        names = ['wecom.callback']
    elif args.command == 'mail':
        names = ['workflow.email-send']
    elif args.command == 'cos-upload':
        formats = {name.rpartition('.')[2] for name in args.fixtures} or FORMATS
        names = ['cos.' + fmt for fmt in formats if fmt in FORMATS]
    else:
        names = [args.command]
    for capability in names:
        evidence.add('LIVE', capability, 'preflight_or_setup', exc.status, **exc.detail)
    print(f'{exc.status} {exc.detail}', file=sys.stderr)


def main():
    """安全运行探针并在退出时刷新脱敏报告。"""
    for name in ('httpx', 'httpcore'):
        logging.getLogger(name).setLevel(logging.CRITICAL + 1)
    args = arguments()
    try:
        evidence = Evidence(STATE, args.run)
    except (ProbeError, OSError, sqlite3.Error):
        print('探针批次目录不可用或别名无效。', file=sys.stderr)
        return 2
    code = 0
    try:
        if not _local(args, evidence):
            data = settings(args.config)
            if args.command == 'serve-wecom':
                authorized(args.allow_callback, '--allow-callback')
                if args.simulate and (args.allow_media or args.host not in {'127.0.0.1', '::1'}):
                    raise ProbeError('simulation_requires_loopback_and_no_real_media')
                app = create_app(evidence, data.get('wecom', {}), args.allow_media,
                                 source='SIMULATED' if args.simulate else 'LIVE')
                uvicorn.run(app, host=args.host, port=args.port, workers=1, access_log=False,
                            log_level='critical', limit_concurrency=32, timeout_keep_alive=2,
                            timeout_graceful_shutdown=5, proxy_headers=False)
            else:
                asyncio.run(_online(args, evidence, data))
    except ProbeError as exc:
        _failure(args, evidence, exc)
        code = 2
    except (OSError, ValueError, TypeError, AttributeError, ChatError, sqlite3.Error):
        _failure(args, evidence, ProbeError('probe_input_or_runtime_error'))
        code = 2
    evidence.report()
    print(f'报告 {evidence.path / "report.md"}')
    return code


if __name__ == '__main__':
    raise SystemExit(main())
