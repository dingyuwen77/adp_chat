"""为验证生成小型、具有随机内容的真实格式文件。"""

import io
import json
import math
import secrets
import shutil
import struct
import subprocess
import tempfile
import wave
from pathlib import Path
from zipfile import BadZipFile, ZipFile

from .evidence import FORMATS, ProbeError, digest
from .net import LIMIT


MIME = {
    'jpg': 'image/jpeg', 'png': 'image/png', 'gif': 'image/gif', 'pdf': 'application/pdf',
    'docx': 'application/vnd.openxmlformats-officedocument.wordprocessingml.document',
    'xlsx': 'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
    'pptx': 'application/vnd.openxmlformats-officedocument.presentationml.presentation',
    'txt': 'text/plain', 'log': 'text/plain', 'amr': 'audio/amr', 'mp3': 'audio/mpeg',
    'wav': 'audio/wav', 'mp4': 'video/mp4', 'zip': 'application/zip',
}
OFFICE = {'docx': 'word/document.xml', 'xlsx': 'xl/workbook.xml', 'pptx': 'ppt/presentation.xml'}


def sniff(data):
    """按字节签名和 ZIP 容器条目识别格式，未知时保持未知。"""
    signatures = {b'\xff\xd8\xff': 'jpg', b'\x89PNG\r\n\x1a\n': 'png', b'GIF87a': 'gif',
                  b'GIF89a': 'gif', b'%PDF-': 'pdf', b'#!AMR': 'amr', b'ID3': 'mp3',
                  b'\x89SILK_V3': 'silk', b'#!SILK_V3': 'silk', b'\x02#!SILK_V3': 'silk',
                  b'BM': 'bmp', b'%!PS': 'eps', b'\x1f\x8b': 'gzip', b'OggS': 'ogg'}
    for prefix, fmt in signatures.items():
        if data.startswith(prefix):
            return fmt
    if data[4:8] == b'ftyp':
        return 'mp4'
    if data.startswith(b'RIFF'):
        return {b'WAVE': 'wav', b'WEBP': 'webp', b'AVI ': 'avi'}.get(data[8:12], 'unknown')
    if len(data) > 3 and data[0] == 255 and data[1] & 0xe0 == 0xe0 and data[2] & 0xf0 not in {0, 0xf0}:
        return 'mp3'
    if data.startswith(b'PK'):
        try:
            with ZipFile(io.BytesIO(data)) as package:
                names = set(package.namelist())
            return next((fmt for fmt, name in OFFICE.items() if name in names), 'zip')
        except BadZipFile:
            return 'unknown'
    try:
        decoded = data.decode('utf-8')
        if decoded and all(c.isprintable() or c in '\r\n\t' for c in decoded):
            return 'txt'
    except UnicodeError:
        pass
    return 'unknown'


def _picture(path, token):
    """生成高对比度内容识别卡，随机值只出现在像素。"""
    from PIL import Image, ImageDraw, ImageFont

    card = Image.new('RGB', (680, 240), 'white')
    pen = ImageDraw.Draw(card)
    pen.text((24, 26), 'INTEGRATION PROBE', font=ImageFont.load_default(size=28), fill='black')
    pen.text((24, 90), token, font=ImageFont.load_default(size=64), fill='black')
    card.save(path)


def _pdf(path, token):
    """写入带正确对象偏移的单页 PDF，便于验证文本解析。"""
    content = f'BT /F1 24 Tf 40 110 Td (Integration probe {token}) Tj ET'.encode('ascii')
    objects = [
        b'<< /Type /Catalog /Pages 2 0 R >>',
        b'<< /Type /Pages /Kids [3 0 R] /Count 1 >>',
        b'<< /Type /Page /Parent 2 0 R /MediaBox [0 0 640 180] /Resources << /Font << /F1 4 0 R >> >> /Contents 5 0 R >>',
        b'<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>',
        f'<< /Length {len(content)} >>\nstream\n'.encode() + content + b'\nendstream',
    ]
    data = bytearray(b'%PDF-1.4\n')
    offsets = []
    for index, obj in enumerate(objects, 1):
        offsets.append(len(data))
        data.extend(f'{index} 0 obj\n'.encode() + obj + b'\nendobj\n')
    start = len(data)
    data.extend(b'xref\n0 6\n0000000000 65535 f \n')
    for offset in offsets:
        data.extend(f'{offset:010d} 00000 n \n'.encode())
    data.extend(f'trailer\n<< /Size 6 /Root 1 0 R >>\nstartxref\n{start}\n%%EOF\n'.encode())
    path.write_bytes(data)


def _office(path, fmt, token):
    """用对应格式的作者库生成可编辑且可回读的文件。"""
    if fmt == 'docx':
        from docx import Document
        doc = Document()
        doc.add_paragraph('Integration probe ' + token)
        doc.save(path)
    elif fmt == 'xlsx':
        from openpyxl import Workbook
        workbook = Workbook()
        workbook.active.append(['Integration probe', token])
        workbook.save(path)
    else:
        from pptx import Presentation
        deck = Presentation()
        slide = deck.slides.add_slide(deck.slide_layouts[5])
        slide.shapes.title.text = 'Integration probe ' + token
        deck.save(path)


def _wav(path, count):
    """生成可数的随机短音，音频验证只检验实际听辨结果。"""
    rate = 8000
    tone = b''.join(struct.pack('<h', int(10000 * math.sin(i * math.tau * 650 / rate))) for i in range(rate // 4))
    silence = b'\0\0' * (rate // 3)
    with wave.open(str(path), 'wb') as audio:
        audio.setparams((1, 2, rate, 0, 'NONE', 'not compressed'))
        audio.writeframes(silence + (tone + silence) * count)


def _convert(path, fmt, token):
    """使用本机 FFmpeg 编码，不进行扩展名伪装。"""
    ffmpeg = shutil.which('ffmpeg')
    if not ffmpeg:
        raise ProbeError('ffmpeg_missing', 'BLOCKED')
    with tempfile.TemporaryDirectory(dir=path.parent) as temp:
        if fmt == 'mp4':
            source = Path(temp) / 'frame.png'
            _picture(source, token)
            args = ['-loop', '1', '-i', str(source), '-t', '2', '-c:v', 'libx264', '-pix_fmt', 'yuv420p']
        else:
            source = Path(temp) / 'audio.wav'
            _wav(source, int(token))
            codec = 'libopencore_amrnb' if fmt == 'amr' else 'libmp3lame'
            args = ['-i', str(source), '-c:a', codec]
        proc = subprocess.run([ffmpeg, '-nostdin', '-loglevel', 'error', '-y', *args, str(path)],
                              stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=30, check=False)
        if proc.returncode:
            raise ProbeError('ffmpeg_encode_failed', 'BLOCKED')


def generate(directory, formats):
    """生成本批次文件供人工上传与 COS、SSE 验证，保留挑战答案。"""
    directory.mkdir(exist_ok=False, mode=0o700)
    manifest = {}
    for fmt in formats:
        for index in range(1, 3 if fmt in {'jpg', 'png', 'pdf', 'txt'} else 2):
            name = f'probe-{index}.{fmt}'
            path = directory / name
            token = str(3 + secrets.randbelow(6)) if fmt in {'amr', 'mp3', 'wav'} else secrets.token_hex(5).upper()
            if token == manifest.get(f'probe-1.{fmt}', {}).get('challenge'):
                token = secrets.token_hex(6).upper()
            try:
                if fmt in {'jpg', 'png', 'gif'}:
                    _picture(path, token)
                elif fmt == 'pdf':
                    _pdf(path, token)
                elif fmt in OFFICE:
                    _office(path, fmt, token)
                elif fmt == 'wav':
                    _wav(path, int(token))
                elif fmt in {'amr', 'mp3', 'mp4'}:
                    _convert(path, fmt, token)
                elif fmt == 'zip':
                    with ZipFile(path, 'w') as package:
                        package.writestr('probe.txt', 'Integration probe ' + token)
                else:
                    path.write_text('Integration probe ' + token + '\n', encoding='utf-8')
                data = path.read_bytes()
                if not data or len(data) > LIMIT or sniff(data) != ('txt' if fmt == 'log' else fmt):
                    raise ProbeError('generated_format_mismatch')
                manifest[name] = {'sha256': digest(data), 'size': len(data), 'challenge': token}
            except (ImportError, ProbeError, subprocess.TimeoutExpired) as exc:
                path.unlink(missing_ok=True)
                manifest[name] = {'blocked': str(exc) if isinstance(exc, ProbeError) else 'fixture_dependency_unavailable'}
    (directory / 'manifest.json').write_text(json.dumps(manifest, indent=2) + '\n', encoding='utf-8')
    return manifest


def fixture(directory, name):
    """只解析本批次规定命名且哈希匹配的生成文件。"""
    if name not in {f'probe-{n}.{fmt}' for n in (1, 2) for fmt in FORMATS}:
        raise ProbeError('invalid_fixture_name')
    try:
        info = json.loads((directory / 'manifest.json').read_text(encoding='utf-8'))[name]
        path = directory / name
        if 'blocked' in info or path.is_symlink() or path.stat().st_size > LIMIT:
            raise ProbeError('fixture_unavailable', 'BLOCKED')
        data = path.read_bytes()
    except (OSError, KeyError, ValueError):
        raise ProbeError('fixture_unavailable', 'BLOCKED') from None
    fmt = path.suffix[1:]
    if info['sha256'] != digest(data) or sniff(data) != ('txt' if fmt == 'log' else fmt):
        raise ProbeError('fixture_integrity_mismatch')
    return fmt, data, info['challenge']
