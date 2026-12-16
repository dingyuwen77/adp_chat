"""用固定规则将已验证资源装入同一轮 ADP V2 请求。"""

import json


MEDIA_LABELS = {"image": "图片", "voice": "语音", "video": "视频", "file": "文件"}


def pic_url_contents(pic_url: str, msg_id: str) -> list[dict]:
    """同一原始 URL 同时作为视觉输入和应用 API 变量。"""
    return [
        {"Type": "image", "Image": {"Url": pic_url}},
        {"Type": "custom_variables", "CustomVariables": {
            "media_url": pic_url, "media_kind": "image", "wecom_message_id": msg_id,
        }},
    ]


def contents_for(record, asset, mode):
    """出站之前选定协议，应用未配置原生文件时转交结构化 URL。"""
    if asset is None:
        return [{"Type": "text", "Text": record["content"]}]
    kind = record["msg_type"]
    url = asset["url"]
    if kind == "image":
        return [{"Type": "image", "Image": {"Url": url}}]
    media = {"media_kind": "audio" if kind == "voice" else kind, "media_url": url, "media_name": asset["filename"],
             "media_mime": asset["mime_type"], "media_size_bytes": str(asset["size_bytes"])}
    if mode == "native_file":
        return [{"Type": "file", "File": {
            "FileName": asset["filename"], "FileUrl": url, "FileSize": str(asset["size_bytes"]),
            "FileType": asset["extension"], "CreateTime": record["create_time"] * 1000,
        }}]
    text = f"用户发送了一份{MEDIA_LABELS[kind]}附件。"
    if mode == "custom_variables":
        return [{"Type": "text", "Text": text}, {"Type": "custom_variables", "CustomVariables": media}]
    return [{"Type": "text", "Text": text + "\n" + json.dumps(media, ensure_ascii=False, separators=(",", ":"))}]
