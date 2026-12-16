---
schema: coding-change/v1
id: "CHG-20261214-104206-wecom-media-inbound"
title: "企业微信多类型入站与 ADP 媒体转发"
level: L3
status: done
owner: "dingyuwen77"
branch: "feat/wecom-inbound-media"
created: 2026-12-14
updated: 2026-12-14
completion_gate: required
depends_on:
  - "CHG-20261211-180000-integration-probe"
affected_areas:
  - "gateway"
affected_paths:
  - "src/application"
  - "src/adp"
  - "src/wecom"
  - "src/storage"
  - "src/api"
  - "src/core"
  - "config.example.toml"
  - "tests"
  - "docs/wecom-integration"
contracts:
  - "WeCom 原生回调与 ADP V2 Contents"
data_changes:
  - "SQLite v1 到 v2 事务备份及迁移"
---

# 变更摘要

完成企微多类型接收、媒体准备、ADP 映射和通知的代码交付。已实测图片和语音的回调及下载，真实 COS 由用户延期。

# 背景、现状与问题

旧版只接收文本。需要在已验证的身份、幂等、可靠状态和多个员工并行机制上加入媒体准备。 两个变更同源于项目提交 6835c96576aeb2e39a80d9a90c445eea4fcdb23b，使用 canonical Agent_Skills cdd7bf94f8a7df30622c8fc94edfd373d64d6fb8。

# 事实与证据

| 证据 | 事实 | 来源 |
| --- | --- | --- |
| E1 | Windows 全量 278 项，独立定向 Review 133 项，Linux 快照 44 项。服务器根目录源码和测试与本地逐组文件指纹一致。 | [验收记录](../../../../../docs/wecom-integration/03_多类型入站与媒体转发.md) |

# 目标、成功标准与非目标

业务网关完成已获准消息的安全接收、存储和明确反馈，并给后续现场联调留下可执行基线。 当前交付范围由需求追溯表固定。任何线上发布、生产数据迁移及依赖权限的现场验证仍按各自授权执行。

# 约束与意图决策

当前交付代码和脱敏文档，保持既有配置兼容。真实付费请求和公开文件上传各按环境明示授权。Git 中仅保留无密钥配置模板。

# 修改方案与决策依据

媒体准备放在 ADP 武装之前，COS 写入前保留对象意图。图片走 Image.Url，其他附件优先使用可配置的结构化 URL。完成状态与通知一同持久保存。

## 备选方案与取舍

企微素材接口提供可核验字节，媒体逻辑交给网关准备。只提供外部 URL 的原生 File 请求曾返回 400，因此默认结构化文本交给工作流。

# 需求追溯

| 编号 | 要求 | 来源 | 状态 | 证据 |
| --- | --- | --- | --- | --- |
| R1 | 多类型验签接收以及文本、位置和链接行为 | docs/wecom-integration/03_多类型入站与媒体转发.md#AC1 | satisfied | 正式回调集成测试和旧回调回归 |
| R2 | 同员工 BUSY、去重、独立恢复和一次提交 | docs/wecom-integration/03_多类型入站与媒体转发.md#AC2 | satisfied | SQLite、BUSY、上传意图恢复与 SSE 断流回归 |
| R3 | 企微下载、类型验证及 COS 约束的实现 | docs/wecom-integration/03_多类型入站与媒体转发.md#AC3 | satisfied | 真实图片、语音下载与合成 COS 匿名回读 |
| R4 | ADP 图片和文件映射 | docs/wecom-integration/03_多类型入站与媒体转发.md#AC4 | satisfied | 隔离链路的实际 SSE 请求体 |
| R5 | 结果及技术提示 | docs/wecom-integration/03_多类型入站与媒体转发.md#AC5 | satisfied | 同轮回复和可靠发送回归 |
| R6 | 资源台账及保留跟踪 | docs/wecom-integration/03_多类型入站与媒体转发.md#AC6 | satisfied | 上传意图先提交，未知结果保留，间隔清理标识 |
| R7 | 迁移、证据及运行说明 | docs/wecom-integration/03_多类型入站与媒体转发.md#AC7 | satisfied | SQLite v1 升级、备份、序号保留及缺 CAM 检查 |
| R8 | 真实 COS 权限、自动删除及附件端到端 | docs/wecom-integration/03_多类型入站与媒体转发.md#AC6 | explicitly_deferred | 用户明确暂停 COS，目标应用权限到位后按正式文档的接续步骤执行 |
| R9 | 视频、PDF、Word、Excel 的成功回调证据 | docs/wecom-integration/03_多类型入站与媒体转发.md#AC1 | explicitly_deferred | 本批未观察到回调，后续按正式文档继续采集 |

# 计划改动

入口、GatewayWorker、ADP 与企微协议适配器、SQLite 迁移、配置、回归和运维说明。

# 验证矩阵

| 验证层 | 是否要求 | 范围及证据 |
| --- | --- | --- |
| 行为与接口 | required | Windows 全量 278 项，独立定向 Review 133 项，Linux 快照 44 项。服务器根目录源码和测试与本地逐组文件指纹一致。 |
| 集成、持久化及用户路径 | required | 正式入口回归，HTTP 上传及回读通过合成替身验证 |
| 外部依赖 | required | 真实企微和 ADP 取证按验收页核对；真实 COS、公开权限和 30 天实际删除为 BLOCKED，视频与文档回调已尝试并记录为 NOT_OBSERVED。用户要求把当前版本合入主分支供下个会话接续。 |
| 构建、运行及治理 | required | Windows 运行与 Linux 现有 Docker 镜像，文档与模板读回验证 |

# 风险、兼容性、迁移与回滚

SQLite v2 在迁移前备份，v1 回退要核对迁移后写入。公开对象需授权且回读校验。腾讯删除权限和对象保留期仍待确认。

# 文档、依赖、部署与发布影响

文档更新现场回调、接续步骤、SQLite 回退和配置。配置示例已恢复为空密钥模板。沿用现有依赖、部署脚本和 CI。

# 完成审计

- [x] upstream_re_read：已重读正式范围和现场证据。
- [x] change_coverage：按验收单元关联现有测试和文档。
- [x] reverse_audit：从运行入口、失败状态与用户可见结果反查需求。
- [x] unresolved_cleared：当前代码交付范围已核对，现场延期由正式文档追踪。

# 完成证据与状态

Windows 全量 278 项，独立定向 Review 133 项，Linux 快照 44 项。服务器根目录源码和测试与本地逐组文件指纹一致。 真实 COS、公开权限和 30 天实际删除为 BLOCKED，视频与文档回调已尝试并记录为 NOT_OBSERVED。用户要求把当前版本合入主分支供下个会话接续。 GitHub PR 和主分支 CI 提供版本交付证据，生产发布不在本次范围。

合入 PR #45，主分支提交 f7dc196e39a746ec15a7699b0f28e422c321d77d。PR CI 49233432114 及该合并提交的主分支 CI 49233733445 均通过。现场待验事项留在正式验收文档。
