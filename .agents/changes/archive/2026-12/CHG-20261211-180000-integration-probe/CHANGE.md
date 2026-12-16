---
schema: coding-change/v1
id: "CHG-20261211-180000-integration-probe"
title: "阶段 0 全类型入站及 ADP 集成探针"
level: L3
status: done
owner: "dingyuwen77"
branch: "feat/wecom-inbound-media"
created: 2026-12-11
updated: 2026-12-14
completion_gate: required
depends_on: []
affected_areas:
  - "integration-probe"
affected_paths:
  - "src/integration_probe"
  - "tools/integration-probe"
  - "tests/test_integration_probe.py"
  - "docs/integration-probe"
contracts:
  - "python -m integration_probe"
  - "GET/POST /probe/wecom/callback"
data_changes: []
---

# 变更摘要

交付独立企微、ADP V2、内置 COS 和文件收集探针，供多类型网关联调取证。默认生成样本、报告和邮件预览，真实接口操作各有显式授权。

# 背景、现状与问题

真实厂商能力需要逐项取证，线上文本回调无法提供其他类型的原始结构。 两个变更同源于项目提交 6835c96576aeb2e39a80d9a90c445eea4fcdb23b，使用 canonical Agent_Skills cdd7bf94f8a7df30622c8fc94edfd373d64d6fb8。

# 事实与证据

| 证据 | 事实 | 来源 |
| --- | --- | --- |
| E1 | 探针 8 项定向回归已在 Windows 和 Linux 运行。真实企微素材和 ADP V2 样本的状态以操作页记录为准。 | [验收记录](../../../../../docs/integration-probe/01_集成探针运行与验收.md) |

# 目标、成功标准与非目标

提供独立入口、可重复的测试和区分环境与阶段的脱敏报告。 当前交付范围由需求追溯表固定。任何线上发布、生产数据迁移及依赖权限的现场验证仍按各自授权执行。

# 约束与意图决策

当前交付代码和脱敏文档，保持既有配置兼容。真实付费请求和公开文件上传各按环境明示授权。Git 中仅保留无密钥配置模板。

# 修改方案与决策依据

沿用网关加解密、XML、ADP V2 请求及 SSE 解析，另运行 ASGI 回调和 CLI。COS 签名实现由正式网关和探针共用。

## 备选方案与取舍

现有生产回调具备认证能力但会进入业务处理，独立进程可分别授权、回收和运行。

# 需求追溯

| 编号 | 要求 | 来源 | 状态 | 证据 |
| --- | --- | --- | --- | --- |
| R1 | 独立企微认证、类型、素材与发送观测 | docs/integration-probe/01_集成探针运行与验收.md#AC1 | satisfied | 合成签名样本、真实回环、素材失败分类 |
| R2 | 生成样本、COS 凭据与对象校验及清理 | docs/integration-probe/01_集成探针运行与验收.md#AC2 | satisfied | 格式校验和模拟凭据、匿名读取与删除权限 |
| R3 | ADP V2 内容、SSE 和续会话 | docs/integration-probe/01_集成探针运行与验收.md#AC3 | satisfied | 探针定向测试及服务器真实文本、图文分段取证 |
| R4 | 工作流 FileList、邮件正文预览及显式测试发信 | docs/integration-probe/01_集成探针运行与验收.md#AC4 | satisfied | 工作流手册与模拟执行路径 |
| R5 | 独立配置、脱敏报告、操作与自动化 | docs/integration-probe/01_集成探针运行与验收.md#AC5 | satisfied | 模板、报告回读、8 项探针回归 |

# 计划改动

独立探针代码、工作流手册、配置模板与定向测试。

# 验证矩阵

| 验证层 | 是否要求 | 范围及证据 |
| --- | --- | --- |
| 行为与接口 | required | 探针 8 项定向回归已在 Windows 和 Linux 运行。真实企微素材和 ADP V2 样本的状态以操作页记录为准。 |
| 集成、持久化及用户路径 | required | 正式入口回归，HTTP 上传及回读通过合成替身验证 |
| 外部依赖 | required | 真实企微和 ADP 取证按验收页核对；真实 COS、多类型平台支持及文件收集目标工作流按阶段报告保留为 BLOCKED 或 NOT_TESTED。 |
| 构建、运行及治理 | required | Windows 运行与 Linux 现有 Docker 镜像，文档与模板读回验证 |

# 风险、兼容性、迁移与回滚

真实 API 费用、临时素材和测试对象权限。运行证据默认在忽略目录，真实邮件需显式授权。工具不使用生产网关数据库。停用时撤下独立回调，按权限清理测试对象。

# 文档、依赖、部署与发布影响

探针配置、手工测试、工作流接收及清理说明随代码交付，网关部署脚本与依赖版本沿用现状。

# 完成审计

- [x] upstream_re_read：已重读正式范围和现场证据。
- [x] change_coverage：按验收单元关联现有测试和文档。
- [x] reverse_audit：从运行入口、失败状态与用户可见结果反查需求。
- [x] unresolved_cleared：当前代码交付范围已核对，现场延期由正式文档追踪。

# 完成证据与状态

探针 8 项定向回归已在 Windows 和 Linux 运行。真实企微素材和 ADP V2 样本的状态以操作页记录为准。 真实 COS、多类型平台支持及文件收集目标工作流按阶段报告保留为 BLOCKED 或 NOT_TESTED。 GitHub PR 和主分支 CI 提供版本交付证据，生产发布不在本次范围。

合入 PR #45，主分支提交 f7dc196e39a746ec15a7699b0f28e422c321d77d。PR CI 49233432114 及该合并提交的主分支 CI 49233733445 均通过。现场待验事项留在正式验收文档。
