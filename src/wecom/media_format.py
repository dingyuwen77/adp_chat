"""有界二进制格式检查，不执行、解压或渲染员工附件。"""

import codecs
import mimetypes
import re
import struct
from pathlib import PurePosixPath
from zipfile import BadZipFile, ZipFile

from core.media_errors import MediaError


PICTURES = {"jpg", "png", "gif", "webp", "bmp"}
FORMATS = {
    "jpg": "image/jpeg", "png": "image/png", "gif": "image/gif", "webp": "image/webp", "bmp": "image/bmp",
    "pdf": "application/pdf", "mp4": "video/mp4", "amr": "audio/amr", "mp3": "audio/mpeg",
    "wav": "audio/wav", "silk": "audio/silk", "ogg": "audio/ogg",
    "doc": "application/msword", "xls": "application/vnd.ms-excel", "ppt": "application/vnd.ms-powerpoint",
    "docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    "xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    "pptx": "application/vnd.openxmlformats-officedocument.presentationml.presentation",
    "txt": "text/plain", "log": "text/plain", "zip": "application/zip",
}
_AUDIO = {"amr", "mp3", "wav", "silk", "ogg"}
_OFFICE = {"word/document.xml": "docx", "xl/workbook.xml": "xlsx", "ppt/presentation.xml": "pptx"}
_OLE = {"WordDocument": "doc", "Workbook": "xls", "Book": "xls", "PowerPoint Document": "ppt"}
_ALIASES = {"jpeg": "jpg", "x-wav": "wav"}


def _zip(file, tail, size):
    """先限制中央目录，再核对安全元数据，始终不解压文件内容。"""
    end = tail.rfind(b"PK\x05\x06")
    if end < 0 or end + 22 > len(tail):
        raise MediaError("invalid_media_format")
    _, disk, first_disk, count_disk, count, central, offset, comment = struct.unpack_from("<4s4H2IH", tail, end)
    if (disk or first_disk or count_disk != count or not 0 < count <= 1024 or central > 262144
            or end + 22 + comment != len(tail) or offset + central != size - len(tail) + end):
        raise MediaError("unsafe_archive")
    try:
        with ZipFile(file) as archive:
            members = archive.infolist()
            if len(members) != count or sum(m.file_size for m in members) > 200 * 1024 * 1024:
                raise MediaError("unsafe_archive")
            names = set()
            for member in members:
                path = PurePosixPath(member.filename)
                if (path.is_absolute() or ".." in path.parts or "\\" in member.filename
                        or re.match(r"^[A-Za-z]:", member.filename) or member.flag_bits & 1
                        or (member.external_attr >> 16) & 0o170000 == 0o120000
                        or member.filename in names):
                    raise MediaError("unsafe_archive")
                names.add(member.filename)
            matches = set(_OFFICE.keys() & names)
            if len(matches) == 1 and "[Content_Types].xml" in names:
                return _OFFICE[matches.pop()]
            return "zip"
    except (BadZipFile, UnicodeError, ValueError, struct.error):
        raise MediaError("invalid_media_format") from None


def _ole(file, header, size):
    """读取有限的首个结构化存储目录扇区，识别旧 Office 主文档流。"""
    if len(header) < 512 or header[28:30] != b"\xfe\xff":
        return None
    shift = int.from_bytes(header[30:32], "little")
    if shift not in {9, 12}:
        return None
    sector = 1 << shift
    offset = (int.from_bytes(header[48:52], "little") + 1) * sector
    if offset + sector > size:
        return None
    file.seek(offset)
    directory = file.read(sector)
    for index in range(0, sector, 128):
        entry = directory[index:index + 128]
        count = int.from_bytes(entry[64:66], "little")
        if entry[66] == 2 and 4 <= count <= 64 and count % 2 == 0:
            name = entry[:count - 2].decode("utf-16-le", errors="replace")
            if name in _OLE:
                return _OLE[name]
    return None


def _image(header, tail):
    """使用文件结构识别图片并限制像素维度，不进行完整解码。"""
    if header.startswith(b"\x89PNG\r\n\x1a\n") and header[12:16] == b"IHDR" and tail.endswith(
        b"\x00\x00\x00\x00IEND\xaeB\x60\x82"
    ) and len(header) >= 33:
        width, height = struct.unpack_from(">II", header, 16)
        return "png" if 0 < width * height <= 64_000_000 else None
    if header[:6] in (b"GIF87a", b"GIF89a") and len(header) >= 14 and tail.endswith(b";"):
        width, height = struct.unpack_from("<HH", header, 6)
        return "gif" if 0 < width * height <= 64_000_000 else None
    if header.startswith(b"\xff\xd8\xff") and tail.endswith(b"\xff\xd9"):
        index = 2
        while index + 9 < len(header) and header[index] == 255:
            marker = header[index + 1]
            if marker == 255:
                index += 1
                continue
            length = int.from_bytes(header[index + 2:index + 4], "big")
            if length < 2 or marker in (0xDA, 0xD9):
                break
            if marker in {0xC0, 0xC1, 0xC2, 0xC3}:
                height, width = struct.unpack_from(">HH", header, index + 5)
                return "jpg" if length >= 8 and 0 < width * height <= 64_000_000 else None
            index += 2 + length
    if header.startswith(b"BM") and len(header) >= 54 and header[14:18] in (b"(\x00\x00\x00", b"l\x00\x00\x00"):
        width, height = struct.unpack_from("<ii", header, 18)
        return "bmp" if width > 0 and 0 < width * abs(height) <= 64_000_000 else None
    if header[:4] == b"RIFF" and header[8:12] == b"WEBP" and len(header) >= 30:
        chunk = header[12:16]
        if chunk == b"VP8X":
            width, height = (1 + int.from_bytes(header[i:i + 3], "little") for i in (24, 27))
        elif chunk == b"VP8L" and header[20] == 0x2f:
            dimensions = int.from_bytes(header[21:25], "little")
            width, height = 1 + (dimensions & 0x3fff), 1 + ((dimensions >> 14) & 0x3fff)
        elif chunk == b"VP8 " and header[23:26] == b"\x9d\x01\x2a":
            width, height = (value & 0x3fff for value in struct.unpack_from("<HH", header, 26))
        else:
            return None
        return "webp" if 0 < width * height <= 64_000_000 else None
    return None


def _plain(file, stop):
    """只把整个文件均为合法可打印 UTF-8 的字节归类为文本。"""
    check = codecs.getincrementaldecoder("utf-8-sig")()
    try:
        file.seek(0)
        while chunk := file.read(65536):
            if stop() or any(not (ch.isprintable() or ch in "\t\n\r") for ch in check.decode(chunk)):
                return False
        return not check.decode(b"", final=True)
    except UnicodeError:
        return False


def identify(file, size, kind, name, declared_mime, stop):
    """比较真实结构、企微消息类型、文件名后缀和已知 MIME。"""
    file.seek(0)
    header = file.read(65536)
    file.seek(max(0, size - 65557))
    tail = file.read(65557)
    ext = name.rpartition(".")[2].lower() if "." in name else ""
    ext = _ALIASES.get(ext, ext)
    if header.startswith(b"PK"):
        actual = _zip(file, tail, size)
    elif header.startswith(b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"):
        actual = _ole(file, header, size)
    elif header.startswith(b"%PDF-") and tail.rstrip().endswith(b"%%EOF"):
        actual = "pdf"
    elif header[4:8] == b"ftyp" and 16 <= int.from_bytes(header[:4], "big") <= size:
        actual = "mp4"
    elif header[:4] == b"RIFF" and header[8:12] == b"WAVE" and int.from_bytes(header[4:8], "little") + 8 == size:
        actual = "wav"
    elif header.startswith((b"#!AMR\n", b"#!AMR-WB\n")) and size >= 7:
        actual = "amr"
    elif header.startswith((b"#!SILK_V3", b"\x02#!SILK_V3")) and size > 10:
        actual = "silk"
    elif header.startswith(b"OggS\x00") and len(header) >= 28:
        actual = "ogg"
    elif size >= 16 and (header.startswith(b"ID3\x03") or header.startswith(b"ID3\x04") or (
        header[0] == 255 and header[1] & 0xe6 in {0xe2, 0xe4, 0xe6} and 0 < header[2] >> 4 < 15
    )):
        actual = "mp3"
    else:
        actual = _image(header, tail)
        if actual is None and kind == "file" and ext in {"txt", "log", ""} and _plain(file, stop):
            actual = ext or "txt"
    if stop():
        return None
    if (actual not in FORMATS or ext and ext != actual or kind == "image" and actual not in PICTURES
            or kind == "voice" and actual not in _AUDIO or kind == "video" and actual != "mp4"):
        raise MediaError("invalid_media_format")
    mime = FORMATS[actual]
    generic = {"", "application/octet-stream", "application/download", "application/force-download", "binary/octet-stream"}
    alternatives = {mime, mimetypes.guess_type("file." + actual)[0]}
    if actual == "wav":
        alternatives.update({"audio/x-wav", "audio/wave"})
    if actual == "jpg":
        alternatives.add("image/jpg")
    if actual == "zip":
        alternatives.add("application/x-zip-compressed")
    if declared_mime not in generic | alternatives:
        raise MediaError("media_mime_mismatch")
    stem = (name.rsplit(".", 1)[0] if ext else name).strip(" .")
    stem = re.sub(r"[^\w .()\-]", "_", stem)[:100] or kind
    return actual, mime, f"{stem}.{actual}"
