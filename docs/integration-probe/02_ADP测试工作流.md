# ADP 测试工作流与 V2 验收

## 测试应用配置

1. 在腾讯云 ADP 测试空间创建专用单工作流或可调用工作流的 Multi-Agent 应用，选择具备目标模态理解能力的内置模型。用同一测试应用设置 `[adp].mode`、`PROBE_ADP_APP_KEY`、`PROBE_ADP_USER_ID`。由授权操作人发布测试应用后，在应用调用信息中复制 AppKey。
2. 文本、图片、文件理解验证走一个能读取原生消息输入的测试分支。测试应用的默认提示词要求「收到图片、文档或视频时，只逐个返回样本里的随机码，无法读取就明说。收到音频时，统计独立短音并只回复一个阿拉伯数字。收到文字时按本轮指令操作」。为 `custom-variables` 场景在应用中创建字符串 API 参数 `API.probe_nonce`，在回复节点直接引用该变量，或给测试模型使用该变量。检查 `variable_echo` 是否精确命中。
3. 为文件收集设置单独入口，使用 `[adp].collection_prompt` 的触发话术。最短流程为「开始 → 文件收集 → 回复/生成测试报单正文 → 结束」。把文件收集节点显示名称设为 `Probe 文件收集`，与 `[adp].collection_node_name` 对应。设置可接受类型与测试数量，引导语例如「请上传阶段 0 合成测试附件」。首轮先测 1 个，再将上限设为 2 试批量和连续提交。根据控制台实际配置选择文档、图片、音频、视频，分别留证。
4. 在测试工作流中，用确定性变量映射或代码节点将文件收集输出的 `FileList` 原样序列化到最后的测试回复。回传对象形如 `{"Probe":"integration-probe-stage0","FileList":[...],"EmailBody":"..."}`。`[...] `代表原生数组，避免复制样例字段、改写地址、从模型生成文件列表或把整段字符串当列表。可用测试环境的回复详情或节点运行详情核对输入输出。输出仅含合成资源。若 V2 返回已配置节点的内联 `Output`，优先采集这一层结构，不自动访问节点详情中可能带签名的 `OutputRef`。
5. 邮件正文分支用固定的合成故障文本、已收集资源名称及原链接生成。默认不安装或启用 SendEmail 节点。收集流程先返回正文，再单独验证测试邮件，避免普通收集场景意外发送。

文件收集节点的官方资料支持四类资源，数量上限为 20，并说明最多询问三次。实际 V2 回包中的 `FileCollection` 是提示元数据，`FileList` 是节点数据。因此，HTTP 200、`request_ack`、`response.completed`、收集提示、节点输入、实际附件识别分别检查。 [HTTP SSE](https://cloud.tencent.com/document/product/1759/129202) [文件收集节点](https://cloud.tencent.com/document/product/1759/123744) [大模型节点](https://cloud.tencent.com/document/product/1759/112963)

## 图片 PicUrl 直通工作流

在目标应用的「变量与记忆」创建字符串 API 参数 `API.media_url`、`API.media_kind` 和 `API.wecom_message_id`，配置工作流后发布应用。代码节点的输入 `input` 引用 `API.media_url`，另将 `media_kind` 和 `message_id` 分别引用 `API.media_kind` 和 `API.wecom_message_id`。网关只传值，参数由应用维护。 [ADP 应用变量说明](https://cloud.tencent.com/document/product/1759/122457) · [ADP 代码节点](https://cloud.tencent.com/document/product/1759/112967)

网关在同一轮 V2 请求里发送以下两项。两处 `PIC_URL` 都是原始回调地址。V2 请求字段名省去 `API.` 前缀。 [ADP HTTP SSE 契约](https://cloud.tencent.com/document/product/1759/129202)

```json
{
  "Contents": [
    {"Type": "image", "Image": {"Url": "PIC_URL"}},
    {"Type": "custom_variables", "CustomVariables": {
      "media_url": "PIC_URL", "media_kind": "image", "wecom_message_id": "123456789"
    }}
  ]
}
```

以下 Python 代码节点仅用于获准的合成图片联调。可给测试节点另设 `expected_url_sha256` 字符串输入，填入在受控回调侧计算的原始 URL 摘要，用布尔值核对两端收到同一条地址。节点输出 `parameter_received`、`url_matches`、`download_ok` 和 `bytes_read`，业务回复只引用不含敏感值的验收结果。示例禁用重定向，限制单次读取为 20 MiB，并把请求异常映射为固定状态。请将节点限于本轮受信图片变量，外网访问能力以目标节点实际运行结果为准。 [ADP 代码节点运行环境](https://cloud.tencent.com/document/product/1759/112967)

```python
from hashlib import sha256
from hmac import compare_digest

import requests


def main(params: dict) -> dict:
    url = params.get("input")
    received = (isinstance(url, str) and url.lower().startswith("https://")
                and params.get("media_kind") == "image" and bool(params.get("message_id")))
    result = {"parameter_received": received, "url_matches": None,
              "download_ok": False, "bytes_read": 0}
    if not received:
        return result
    expected = params.get("expected_url_sha256")
    if isinstance(expected, str) and expected:
        result["url_matches"] = compare_digest(sha256(url.encode("utf-8")).hexdigest(), expected)
        if not result["url_matches"]:
            return result
    try:
        with requests.get(url, timeout=(3, 8), stream=True, allow_redirects=False) as response:
            if response.status_code != 200 or not response.headers.get("Content-Type", "").startswith("image/"):
                return result
            count = 0
            for chunk in response.iter_content(chunk_size=65536):
                count += len(chunk)
                if count > 20 * 1024 * 1024:
                    return result
            result.update(download_ok=count > 0, bytes_read=count)
    except requests.RequestException:
        pass
    return result
```

在实际目标代码节点确认 `requests` 安装和公网访问，检查运行详情的访问权限。勿把 URL、变量原值、请求异常文本或签名输出到普通日志、回复节点和用户消息。视觉模型是否正确识别图片、节点输入是否匹配、节点是否下载成功是三项独立验收。按 [docs/wecom-integration/03_多类型入站与媒体转发.md](../wecom-integration/03_多类型入站与媒体转发.md#服务器联调清单) 记录状态。

## 执行 V2 场景

在 [运行指南](01_集成探针运行与验收.md) 定义的 `probe` 函数下执行。将尖括号参数替换为 `probe objects` 显示的别名，避免在终端参数粘贴 URL 和密钥。

```text
probe adp text --allow-adp
probe adp custom-variables --allow-adp
probe adp resume --allow-adp
probe adp image --object <图片1> --allow-adp
probe adp mixed --object <图片1> --allow-adp
probe adp multi-image --object <图片1> --object <图片2> --allow-adp
probe adp file --object <文档1> --signed --allow-adp
probe adp multi-file --object <文档1> --object <文档2> --signed --allow-adp
probe adp collection --object <图片1> --allow-adp
probe adp collection --object <文档1> --signed --allow-adp
probe adp collection-batch --object <图片1> --object <图片2> --allow-adp
probe adp collection-sequential --object <文档1> --object <文档2> --signed --allow-adp
probe report
```

`--signed` 启用短期 COS GET URL，凭据与 URL 留在进程内，只发送给测试 ADP 应用。可分别验证公开方式、签名方式和文档私有路径。标准模式仅对文档解析接口支持的探针格式 TXT、DOCX、PDF、PPTX 提交实时解析，解析成功后用该会话的 DocId 发 V2 文件。其他模式提交原生 FileInfo 并观察实际行为。单类型附件请求只发送原生附件内容；`mixed` 还发送需正确回复的独立文本随机码。模型回复中的附件挑战值及消息正文始终从报告中省略。 [实时文档解析](https://cloud.tencent.com/document/product/1759/107908)

集合场景先触发收集。如果首轮有 `file_collection` 提示，再沿同一会话提交附件，RequestId 每轮独立。若节点在提交附件后仍明确提示收集，最后发送普通 `上传完成` 文本并记录结果。它用于探测可观察行为。V2 SSE 文档没有定义专用的上传完成消息。早结束、缺少续收提示和断流都会单独记录。

内置 COS 对某种实际格式拒绝授权时，可经独立授权将同一批次生成的样本放到测试 HTTPS 存储。将对应 URL 分别注入 `PROBE_RESOURCE_WAV`、`PROBE_RESOURCE_MP4` 后运行：

```text
probe adp audio --external probe-1.wav=PROBE_RESOURCE_WAV --allow-external --allow-adp
probe adp video --external probe-1.mp4=PROBE_RESOURCE_MP4 --allow-external --allow-adp
probe adp collection --external probe-1.mp4=PROBE_RESOURCE_MP4 --allow-external --allow-adp
```

两类样本都以 V2 原生 `Type=file` 发送，文件类型分别按真实后缀。也可用 AMR、MP3 运行 `audio`。音频的随机短音计数单轮命中只记为观察；视频使用画面中的随机码。外部 HTTPS 存储的使用不能证明内置 COS 支持该格式。

## 验证邮件和接收方访问

生成本地脱敏预览：

```text
probe mail <对象别名>
```

`mail-preview.txt` 使用对象别名代替真实链接。要实际投递，先配置测试 SMTP 端点、专用发送账号和固定测试收件箱。使用私有资源时启用 `[mail].signed_links = true` 并配置 CAM 读取授权，然后由授权操作人在有效期内发一次：

```text
probe mail <对象别名> --allow-mail
probe recipient-check received_and_opened <对象别名>
probe report
```

只有收件人实际收到邮件并从其使用环境逐个打开合成资源、核对样本内容时才使用 `received_and_opened`。否则根据观察使用 `received_access_denied`、`not_received` 或 `not_tested`。SMTP 接受只证明投递请求已受理，收件和访问以人工检查为准。结果未知的投递先查测试收件箱或 SMTP 日志，再决定是否另发。

若还需验证 **ADP 原生 SendEmail 节点**，另建专用测试应用或测试工作流，按官方示例接入 SendEmail，固定测试收件箱和合成附件链接，由授权操作人在 ADP 控制台特意触发一次。对比收集前后的真实节点输入和邮件接收记录，再用 `recipient-check` 留证。探针的 SMTP 成功不证明 ADP 托管邮件工具可用。 [ADP SendEmail 工作流示例](https://cloud.tencent.com/document/product/1759/123745)
