---
schema: coding-change/v1
id: "CHG-20261216-133654-wecom-image-pic-url"
title: "企业微信图片 PicUrl 默认直通 ADP"
level: L3
status: done
owner: "YNND"
branch: "feat/wecom-pic-url"
created: 2026-12-16
updated: 2026-12-16
completion_gate: required
depends_on: []
affected_areas:
  - "wecom-inbound"
  - "gateway-storage"
affected_paths:
  - "src/wecom/models.py"
  - "src/application/wecom_gateway.py"
  - "src/application/wecom_worker.py"
  - "src/adp/content_mapper.py"
  - "src/storage"
  - "tests/test_wecom_callback.py"
  - "tests/test_wecom_inbound.py"
  - "docs/wecom-integration"
  - "docs/integration-probe"
  - "config.example.toml"
contracts:
  - "ADP V2 Contents"
data_changes:
  - "gateway_messages Schema v3"
---

# 变更摘要

企业微信图片默认以回调 PicUrl 直通原生 Image.Url 和工作流 API 变量。先可靠入库，在 ADP 出站武装或准备失败时清除地址。原 MediaId + COS 路径可独立启用，供图片备用及其他附件使用。

# 背景、现状与问题

PR #45 在 f7dc196e39a746ec15a7699b0f28e422c321d77d 交付旧媒体路径。图片此前依赖 MediaId 下载与 COS，现场 CAM 权限未确认。本轮用户要求默认转交 PicUrl 并把两条已完成的历史 Change 整理归档。服务器上传、启动和实测由用户负责。

# 事实与证据

| 事实 | 来源 |
| --- | --- |
| 老网关在 SQLite 提交后 ACK，武装落盘后出站 | [src/storage/sqlite_store.py](../../../../../src/storage/sqlite_store.py)、[src/application/wecom_worker.py](../../../../../src/application/wecom_worker.py) |
| 旧库版本为 v2，已有 v1 迁移 | [src/storage/schema.py](../../../../../src/storage/schema.py) 与基线 f7dc196 |
| ADP V2 支持原生 Image 和应用自定义参数 | [腾讯 ADP HTTP SSE](https://cloud.tencent.com/document/product/1759/129202) |
| PR #45 及合并 CI 成功 | [GitHub PR #45](https://github.com/dingyuwen77/adp_chat/pull/45)、[合并 CI](https://github.com/dingyuwen77/adp_chat/actions/runs/49233733445) |

# 目标、成功标准与非目标

启用现有网关即可可靠转交合法 PicUrl，无需 COS 环境变量或新配置。保留验签、身份校验、MsgId 去重、同员工 BUSY、不同员工并发、ADP 单次提交、通知及恢复。真实平台验收按正式操作页延期，现有语音、视频和文档走原路径。

# 约束与意图决策

校验 HTTPS、DNS 主机和默认端口，原始签名地址不规范化、不由网关访问。SQLite v3 保存 PicUrl 和非法地址标记，后者可在不保存原始非法值的情况下恢复稳定错误码。出站路径和通知继续映射准备失败、明确拒绝与结果未知。对 ADP 回显的原始资源与已识别的签名或凭据值在本地写入前脱敏。

# 修改方案与决策依据

使用现有回调、消息台账、Worker 和 ADP 客户端，按回调校验、迁移、出站清理、通知的顺序验证。SQLite 使用原应用锁，旧库先备份；v1 重建，v2 追加列，均在事务中更新版本。

## 备选方案与取舍

保留 COS 作为唯一图片来源需要当前未具备的 CAM 权限与下载资源。临时网关托管会增加对外服务和资源保留面。直接转交企业微信已提供的 URL 满足默认路径，外部可达性由现场独立验收。

# 需求追溯

| 编号 | 要求 | 来源 | 状态 | 证据 |
| --- | --- | --- | --- | --- |
| R1 | 已认证图像回调读取 PicUrl 与 MediaId，其他类型忽略图片字段 | docs/wecom-integration/03_多类型入站与媒体转发.md#AC1 | satisfied | test_pic_url_only_reaches_adp_without_legacy_resources、test_pic_url_wins_with_legacy_media_enabled、test_non_image_never_carries_pic_url |
| R2 | ACK 前提交，去重及 BUSY，重启后首次提交或保留 UNKNOWN | docs/wecom-integration/03_多类型入站与媒体转发.md#AC2 | satisfied | test_pending_pic_url_recovers_after_restart 与企微回调、调度完整回归 |
| R3 | 默认直通零下载、零 COS。缺失或非法仅可按现有条件回退 | docs/wecom-integration/03_多类型入站与媒体转发.md#AC3 | satisfied | test_pic_url_only_reaches_adp_without_legacy_resources、test_invalid_pic_url_uses_only_media_id_fallback、test_missing_and_rejected_pic_url_never_reach_adp |
| R4 | 两处 URL 完全一致，其他媒体旧映射保持 | docs/wecom-integration/03_多类型入站与媒体转发.md#AC4 | satisfied | V2 MockTransport 请求正文及图片、语音、视频、文档旧路径回归 |
| R5 | 通知成功、明确拒绝、结果未知、准备失败分别落盘 | docs/wecom-integration/03_多类型入站与媒体转发.md#AC5 | satisfied | test_pic_url_only_reaches_adp_without_legacy_resources 断言两段模拟发送，test_direct_adp_rejected_or_unknown_never_falls_back 断言失败状态 |
| R6 | COS 台账及对象生命周期保持现有执行机制 | docs/wecom-integration/03_多类型入站与媒体转发.md#AC6 | satisfied | test_restart_recovers_upload_intent_without_new_put、旧对象匿名访问失败回归及 v2 台账迁移检查 |
| R7 | 新建 v3，v1/v2 先备份，迁移保留原数据及状态且失败可回滚 | docs/wecom-integration/03_多类型入站与媒体转发.md#AC7 | satisfied | v1/v2 迁移、所有者、索引、自增高水位、备份失败与 DDL 回滚测试 |
| R8 | URL 只保留至首次出站，检查和回复无原始地址 | docs/wecom-integration/03_多类型入站与媒体转发.md#AC8 | satisfied | 同时点检查 SQLite、诊断、通知、日志和不同格式的上游 URL 回显 |
| R9 | 真回调、视觉读取、API 参数和节点外网下载 | docs/wecom-integration/03_多类型入站与媒体转发.md#AC9 | explicitly_deferred | 用户明确要求由其手动上传并启动后联调，正式操作页列出独立验收条件 |

# 验证矩阵

| 验证层 | 是否要求 | 范围 / 证据 |
| --- | --- | --- |
| 行为、接口与组件 | required | 已验签回调、HTTPS 地址限制、错误状态和请求协议，定向 24 项 |
| 持久化、恢复与应用接线 | required | 真实 SQLite、正式 FastAPI lifespan 和异步 Worker，同进程模拟上游 |
| 用户工作流和跨组件关键路径 | required | 默认直通、已启用旧媒体优先直通、COS 回退、通知、幂等与日志断言 |
| 外部依赖探测 | not_applicable | 用户将真实环境测试明确定在人工上传启动后，本轮只交付本地与 CI 证据 |
| 构建、打包、运行 | required | Python 3.14 正式应用启动测试及现有 Windows CI，镜像发布由后续现场范围处理 |
| 文档与治理 | required | 读回配置 TOML、Markdown 相对路径及代码节点 Python 语法，完成独立复审和 Change 就绪检查 |

# 风险、兼容性、迁移与回滚

PicUrl 真实格式、寿命、平台匿名可达性及代码节点外网仍待联调。新版支持两个旧版本迁入；旧应用回退需停机、保留 v3，按目标版本恢复兼容备份并核对新入站与出站。逻辑清理不等于物理擦除，WAL 和备份按敏感数据管理。既有 CI、依赖、配置字段和通知状态机继续使用。

# 文档、依赖、部署与发布影响

网关多类型入站页和 ADP 测试工作流页提供源码上传、迁移、健康检查及三项独立平台验收。配置示例仅补说明。用户自行操作服务器。本次不包含镜像和 Release。

# 完成审计

- [x] upstream_re_read：重新读取用户任务书、追加交付要求及正式入站说明。
- [x] change_coverage：回调、分流、持久化迁移、V2 消费、失败及现场分工已分别追溯。
- [x] reverse_audit：沿 ADP Image 和应用变量反查 Worker、SQLite、回调来源，并按备份、恢复及用户回复核查。
- [x] unresolved_cleared：本地交付条件已获证据，真实平台由用户明确留到现场。

# 完成证据与状态

- Python 3.14 Windows 定向入站 24 项、完整项目回归 293 项通过，均无跳过。
- 短签名回显用例先复现单项失败，修复后通过。无来源图片依新需求保存准备失败，旧有无素材语音、视频、文件与事件的 ACK/零记录断言保留。
- 独立审查发现回显与通知断言缺口，修复后复审无剩余阻断。独立 SQLite 事务回滚和五项安全断言通过。
- 当前候选以 f7dc196e39a746ec15a7699b0f28e422c321d77d 为基线，交付分支 feat/wecom-pic-url。GitHub CI 与主分支回读在合并流程获取。

- [实现 PR #46](https://github.com/dingyuwen77/adp_chat/pull/46) 已合入 8ebc1c761ed152ccf85fcc101064a7d7030d1f9f。[PR CI](https://github.com/dingyuwen77/adp_chat/actions/runs/49730071303) 与该主分支提交的 [Windows CI](https://github.com/dingyuwen77/adp_chat/actions/runs/49730306112) 均通过。
- 归档时复核测试失败输出。保持原比较条件，SQLite URL 清理、ADP 请求和日志断言失败时只显示固定提示或安全状态。归档候选的 24 项本地入站用例通过。
- 正式需求由入站文档维护，无独立 Issue 待关闭。服务器操作及真实外部验收按计划由用户执行。
