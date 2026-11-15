# 首批可靠性与精确交付验收

2026-11-13。本线 `prototype/studio`，基线 `50e4611`，当前为未提交工作树。首批源码和本地验收已完成；20:29 后按用户增补授权完成限定真实验收与全局本机升级，见[续验报告](2026-11-13-live-acceptance.md)。仍没有 commit、push、merge、tag 或公开发布。

## 已落地

| 范围 | 当前行为 | 主要入口 |
|---|---|---|
| 构建身份与能力 | 版本、revision、channel、dirty、合同与客户端摘要可区分；CLI/Studio 读取同一能力目录，未知上限与未实测能力明确标记 | [能力合同](../contracts/image-capabilities.v1.json)、[身份模块](../scripts/image_contract.py) |
| 模型证据 | 请求值与响应值分开；无图像模型响应证据为 unknown；不把 Codex 顶层文本模型当成图像模型 | [CLI](../scripts/local_image_gen.py)、[素材详情](../studio/server.py) |
| 任务恢复 | 持久 request_id、并发只开一批、同键异内容冲突；丢响应和刷新先找回原请求；重启索引恢复完成前不接受新确认 | [服务端](../studio/server.py)、[提交状态](../prototypes/future-studio-v1/src/hooks/useSubmission.js) |
| 部分成功与重试 | 保留成功图，只重试未完成项；未知结果须显式接受可能再次耗额；系列重试使用此前正确成果，保留画幅和上下文 | [工作流合同](../contracts/studio-workflow.v1.schema.json) |
| 确认和参考 | 不同稿分别编辑/优化；迟到改写不能污染新确认；角色与 ID 可恢复；无人物优先；完整中文候选数与页请求分开 | [提示词](../studio/job.py)、[确认界面](../prototypes/future-studio-v1/src/views/ConfirmView.jsx) |
| 改稿继承 | 当前底图与原始用户参考分别记录，五轮改稿不累积旧底图；从头重做去掉改稿底图；参考编号与实际发送顺序一致，历史无人物要求不丢 | [集成回归](../tests/test_core_delivery_regressions.py) |
| 路由与辅助调用 | auto 排除通用编程代理；显式实验入口去掉放权参数，Studio 仍禁用；跨供应商 fallback 默认关闭，attempts/calls 按证据记录，未知不写成一次 | [CLI](../scripts/local_image_gen.py)、[看图](../studio/director.py) |
| 本地加工与入库 | ingest 显式单文件、内容去重、来源未知模型；export 精确 PNG/JPEG/WebP、cover/contain、焦点和背景；保留原图与派生回执，处理调用数为零 | [使用说明](local-artifacts.md)、[本地模块](../scripts/artifact_ops.py) |

保留原深空青色视觉与描述→确认→生成→选择→精修→导出路径。没有新增原生生成透明参数、智能抠图、多页/PDF、自动发布或 image-only 代理执行沙箱。参考图本轮记录角色、ID 和改稿来源；逐参考文件摘要仍属于后续观测工作。

## 第二轮复核修正

18:34 起再次验证并修复四类边界：失败原批的不同重试键分叉、worker 启动失败后任务无法恢复、同名素材错误匹配、系列删除参考后的编号与修改要求继承。新增 10 项 Python 与 10 项 Node 回归；旧重试返回已有后续快照，成果以 canonical image_id 匹配。原复现与变体均已独立复验。

## 本地验证

| 检查 | 结果 |
|---|---|
| Python 3.13 完整套件，含 Pillow 13 | 473/473 通过 |
| Python 3.9，`-S` 无第三方包 | 461 通过，12 项可选 Pillow 测试跳过 |
| 前端 Node 行为测试 | 84/84 通过 |
| Sites worker 与打包 | 5/5 通过，产出 client/server/hosting 三项交付结构 |
| Chromium production build | 10/10 通过，包含原有 WCAG A/AA 自动检查及三条新故障恢复流程 |
| 实际页面与本地文件 | fixture 3 候选→256×256 JPEG 下载→派生图立即可在库中找到；无页面异常；CLI 精确 1372×560 PNG、透明留边、重复入库去重与原图不变均核对 |
| 安全定向复核 | 24 项 Host/token/CSRF、6 项源路径、16 项严格重试授权/request_id 检查通过；库外图片目录符号链接在写入前拒绝 |
| 独立代码复核 | Python、JavaScript、通用代码与安全复核发现均已修复并按原复现复验 |

表中的初始页面演示使用隔离 fixture；20:29 增补后的真实Grok单例实际调用4次，模型身份仍unknown、其他能力不扩大宣称，详见续验报告。未调用真实看图或提示词改写。协作 harness 审查推理另属各自配额。

客户端产物为 `index-s7409fyo.js` 与 `index-BuGJMOlT.css`；组合摘要 `6aef2fe7808e8795555f888dd43f4b77331f5366478a67d4f95542ac766e0e0a`。经过隔离安装、构建、浏览器验收后提升回 `studio/client`，文件摘要一致。`git diff --check` 通过。

依赖审计由 4 项降为 0 项：Vite 6.4.3→6.4.6、baseline-browser-mapping 2.10.42→2.11.37、Browserslist 4.28.5→4.29.5、source-map-js 1.2.1→1.2.2，保留主版本与 npmjs HTTPS/integrity。Vite 的修复范围参见[官方安全公告](https://github.com/vitejs/vite/security/advisories/GHSA-rq7h-c2jc-7f22)与[修复版本](https://github.com/vitejs/vite/releases/tag/v6.4.6)；实际结果以本次 lockfile 的 `npm audit` 为准。

## 仍未交付或验证

- 本机全局CLI/skill已升级到验收开发checkout，旧安装保留；固定版本公开发布仍未实施。
- 除Grok单产品场景、单参考改图和精确导出外，其他provider、质量稳定性、短交付、长期耗额、原生透明、参考上限、中文文字及多轮改稿真实表现仍待验收。目录中的 `implementation_only` 与 null 不是实测承诺。
- 同库第二个Studio进程已验证拒绝；HTTP/后台任务排空前不会释放租约。请求幂等仍由单writer提供，不宣称多writer分布式去重。
- 本机 macOS/Chromium 与 Python 兼容检查已完成；本次尚未运行远端 Linux/Windows CI、Safari、真实设备/读屏或多人试用。
- 固定二维码/文字合成扩展、多资产 manifest、多页/PDF 与质量金标仍保留在后续计划。
