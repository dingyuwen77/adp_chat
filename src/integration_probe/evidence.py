"""按测试批次保存脱敏证据和私有的 COS 清理索引。"""

import hashlib
import json
import re
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from uuid import uuid4


WECOM_TYPES = 'text image voice video file location link event unknown'.split()
FORMATS = 'jpg png gif pdf docx xlsx pptx txt log amr mp3 wav mp4 zip'.split()
CHAT_CASES = 'text image file mixed multi-image multi-file custom-variables audio video resume collection collection-batch collection-sequential'.split()
WORKFLOW_CASES = 'filelist url-preserved multiple-attachments sequential upload-complete email-body email-send recipient-access'.split()
TZ = timezone(timedelta(hours=8))


class ProbeError(Exception):
    """只承载由探针生成的固定错误分类。"""

    def __init__(self, code, status='FAILED', **detail):
        """将安全诊断与底层异常正文隔离。"""
        super().__init__(code)
        self.status = status
        self.detail = {'reason': code, **detail}


def digest(value):
    """为合成资源生成 SHA-256，证据中不保存资源 URL。"""
    return hashlib.sha256(value.encode() if isinstance(value, str) else value).hexdigest()


def now():
    """生成以北京时间表示的 ISO 8601 时间。"""
    return datetime.now(TZ).isoformat(timespec='milliseconds')


class Evidence:
    """单批次独立 SQLite 台账，CLI 和回调进程可同时使用。"""

    def __init__(self, root, run):
        """验证批次别名，并阻止复用链接目录或正式数据库。"""
        if not re.fullmatch(r'[a-z0-9][a-z0-9_-]{0,47}', run):
            raise ProbeError('invalid_run_name')
        root = Path(root)
        root.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.path = root / run
        self.path.mkdir(exist_ok=True, mode=0o700)
        self.db = self.path / 'probe.sqlite3'
        if self.path.is_symlink() or self.db.is_symlink():
            raise ProbeError('symlink_run_storage')
        with self.connect() as db:
            db.executescript('''
                CREATE TABLE IF NOT EXISTS observations (
                    seq INTEGER PRIMARY KEY, at TEXT, source TEXT, capability TEXT,
                    stage TEXT, state TEXT, detail TEXT);
                CREATE TABLE IF NOT EXISTS attempts (
                    id TEXT PRIMARY KEY, kind TEXT, first_seq INTEGER, last_seq INTEGER);
                CREATE UNIQUE INDEX IF NOT EXISTS single_attempt ON attempts ((1)) WHERE last_seq IS NULL;
                CREATE TABLE IF NOT EXISTS objects (
                    id TEXT PRIMARY KEY, format TEXT, bucket TEXT, region TEXT, object_key TEXT,
                    sha256 TEXT, created TEXT, deleted INTEGER DEFAULT 0,
                    size INTEGER, fixture TEXT, url_path TEXT, crc64 TEXT, etag TEXT, write_state TEXT);
            ''')

    @contextmanager
    def connect(self):
        """独立事务，退出时可靠关闭连接。"""
        db = sqlite3.connect(self.db, timeout=1)
        db.row_factory = sqlite3.Row
        try:
            with db:
                yield db
        finally:
            db.close()

    def add(self, source, capability, stage, state, **detail):
        """调用方仅传入明确投影的结构、计数、布尔值和诊断分类。"""
        with self.connect() as db:
            return db.execute('INSERT INTO observations VALUES (NULL,?,?,?,?,?,?)',
                              (now(), source, capability, stage, state, json.dumps(detail, ensure_ascii=False))).lastrowid

    def begin_attempt(self, kind):
        """将下一次人工发送和此时之后的接收事件关联。"""
        attempt = uuid4().hex[:12]
        try:
            with self.connect() as db:
                db.execute('BEGIN IMMEDIATE')
                db.execute('INSERT INTO attempts VALUES (?,?,(SELECT COALESCE(MAX(seq),0) FROM observations),NULL)',
                           (attempt, kind))
        except sqlite3.IntegrityError:
            raise ProbeError('another_attempt_open') from None
        return attempt

    def end_attempt(self, client_result):
        """按一次发送的观测窗口区分零回调、接收失败和素材下载状态。"""
        with self.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            attempt = db.execute('SELECT * FROM attempts WHERE last_seq IS NULL').fetchone()
            if attempt is None:
                raise ProbeError('no_open_attempt')
            rows = db.execute('SELECT * FROM observations WHERE seq>? AND source=?',
                              (attempt['first_seq'], 'LIVE')).fetchall()
            db.execute('UPDATE attempts SET last_seq=(SELECT COALESCE(MAX(seq),0) FROM observations) WHERE id=?',
                       (attempt['id'],))
        capability = 'wecom.' + attempt['kind']
        matches = [r for r in rows if r['capability'] == capability and r['stage'] == 'callback']
        receive_failed = any(r['capability'] == 'wecom.callback' and r['state'] == 'FAILED' for r in rows)
        related = {r['seq'] for r in matches}
        media = [r['state'] for r in rows if r['stage'] == 'media' and json.loads(r['detail']).get('callback') in related]
        needed = sum(json.loads(r['detail'])['has_media'] for r in matches)
        classification = ('download_failed' if 'FAILED' in media else 'download_blocked' if 'BLOCKED' in media
                          else 'download_unknown' if 'UNKNOWN' in media
                          else 'download_passed' if needed and media.count('PASS') == needed
                          else 'media_pending' if needed else 'received')
        if not matches:
            classification = 'receive_failure_in_window' if receive_failed else 'no_callback_observed'
        self.add('MANUAL', capability, 'send_attempt', 'OBSERVED', attempt=attempt['id'],
                 client_result=client_result, outcome=classification, matching_callbacks=len(matches))
        return classification

    def remember_object(self, fmt, bucket, region, key, sha256, size, fixture, url_path):
        """发起 PUT 前记下唯一目标，因此超时和中断后仍可定位。"""
        alias = uuid4().hex[:16]
        with self.connect() as db:
            db.execute('INSERT INTO objects VALUES (?,?,?,?,?,?,?,0,?,?,?,NULL,NULL,?)',
                       (alias, fmt, bucket, region, key, sha256, now(), size, fixture, url_path, 'UNKNOWN'))
        return alias

    def commit_upload(self, alias, crc64, etag):
        """保存标准模式文档解析所需的 COS 校验字段。"""
        with self.connect() as db:
            db.execute('UPDATE objects SET crc64=?,etag=?,write_state=? WHERE id=?', (crc64, etag, 'PASS', alias))

    def reject_upload(self, alias):
        """将明确拒绝的 PUT 排除出可删除对象。"""
        with self.connect() as db:
            db.execute('UPDATE objects SET write_state=? WHERE id=?', ('FAILED', alias))

    def object(self, alias):
        """按探针生成的别名读取资源，不接受任意远程清理目标。"""
        with self.connect() as db:
            row = db.execute('SELECT * FROM objects WHERE id=?', (alias,)).fetchone()
        if row is None:
            raise ProbeError('unknown_object_alias', 'BLOCKED')
        return row

    def objects(self):
        """返回私有清理索引中的对象记录。"""
        with self.connect() as db:
            return db.execute('SELECT * FROM objects ORDER BY created').fetchall()

    def mark_deleted(self, alias):
        """将已获 COS 删除响应的对象标记为已请求删除。"""
        with self.connect() as db:
            db.execute('UPDATE objects SET deleted=1 WHERE id=?', (alias,))

    def report(self):
        """用实际观测生成 JSON 与 Markdown，保留生产平台证据等级。"""
        capabilities = ['wecom.callback', 'wecom.url'] + ['wecom.' + t for t in WECOM_TYPES]
        capabilities += ['cos.' + fmt for fmt in FORMATS] + ['adp.' + case for case in CHAT_CASES]
        capabilities += ['workflow.' + case for case in WORKFLOW_CASES]
        with self.connect() as db:
            rows = [dict(r, detail=json.loads(r['detail'])) for r in db.execute('SELECT * FROM observations ORDER BY seq')]
        matrix = {}
        for name in capabilities:
            if name.startswith('cos.'):
                expected = ('credential', 'upload', 'anonymous', 'issued_signed', 'probe_signed',
                            'retention_presence', 'delete', 'post_delete_signed')
            elif name.startswith('adp.'):
                expected = (('start.http', 'start.accepted', 'start.completed', 'start.collection_prompt')
                            if name.startswith('adp.collection') else
                            ('seed.http', 'seed.accepted', 'seed.completed', 'recall.completed', 'resume')
                            if name == 'adp.resume' else
                            ('request.http', 'request.accepted', 'request.completed',
                             'variable_echo' if name == 'adp.custom-variables' else 'content'))
            elif name in {'wecom.image', 'wecom.voice', 'wecom.video', 'wecom.file'}:
                expected = ('callback', 'media', 'media_format', 'send_attempt')
            elif name == 'wecom.callback':
                expected = ('receive',)
            elif name == 'wecom.url':
                expected = ('verify_url',)
            elif name.startswith('wecom.'):
                expected = ('callback', 'send_attempt')
            else:
                expected = ()
            stages = {stage: {'state': 'NOT_TESTED'} for stage in expected}
            for r in rows:
                if r['capability'] == name and r['source'] in {'LIVE', 'MANUAL'}:
                    stages[r['stage']] = {'state': r['state'], 'source': r['source'], 'evidence': r['seq']}
            matrix[name] = stages or {'overall': {'state': 'NOT_TESTED'}}
        data = {'run': self.path.name, 'generated_at': now(), 'matrix': matrix, 'evidence': rows}
        lines = ['# 集成探针报告', '', f'批次 `{self.path.name}` · {data["generated_at"]}', '',
                 '矩阵列出各阶段最近一条真实运行或人工观测。LOCAL 和 SIMULATED 仅列在证据区。', '',
                 '| 能力 | 阶段 | 状态 | 证据 |', '| --- | --- | --- | --- |']
        for name, stages in matrix.items():
            for stage, entry in stages.items():
                lines.append(f'| `{name}` | `{stage}` | {entry["state"]} | {entry.get("source", "")} {entry.get("evidence", "")} |')
        lines.extend(['', '## 脱敏证据', ''])
        for row in rows:
            detail = json.dumps(row['detail'], ensure_ascii=False)
            lines.append(f'- `{row["seq"]}` {row["at"]} `{row["source"]}` `{row["capability"]}` '
                         f'`{row["stage"]}` **{row["state"]}** `{detail}`')
        for file, content in (('report.json', json.dumps(data, ensure_ascii=False, indent=2)),
                              ('report.md', '\n'.join(lines))):
            temp = self.path / (uuid4().hex + '.tmp')
            try:
                temp.write_text(content + '\n', encoding='utf-8')
                temp.replace(self.path / file)
            finally:
                temp.unlink(missing_ok=True)
