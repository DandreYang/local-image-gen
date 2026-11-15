# 本地创作可信执行与交付合同

状态：2026-11-13 用户已确认产品方向与本轮范围；源码及本地验收已完成；20:29 增补的限定真实验收与本机升级已完成，见[续验](../../2026-11-13-live-acceptance.md)，不代表公开发布授权。基线 `50e4611`；结果与未验证边界见[验收报告](../../2026-11-13-core-delivery-validation.md)。

## 本轮范围

CLI/技能优先，Studio 共用能力；修复评估 F01–F07，补精确尺寸/格式、参考角色与显式产物入库。保留视觉。多页/PDF、机器人、云服务、自动发布留后续。不改用户素材，不 commit/push/merge/tag。初始实施不含全局安装与真实模型调用；用户于 20:29 回复“那你继续”，接受下述增补范围。

### 20:29 授权增补

- 每个 canonical OUTPUTS 同时只允许一个 Studio 写入进程，跨端口和路径别名仍互斥；不同库可并行。启动失败必须在 ready/browser/接收任务前报告，退出先关闭 server 再释放 OS 锁；崩溃后可重启。Windows 接口可模拟测试，实机证据独立标记。
- 真实验收最多 4 次图像尝试，计划 3 个候选 + 1 次基于选中图的修改，失败计入；不跨供应商切备、不调用提示词优化。仅使用本轮生成的无人物/无品牌合成素材，隔离输出与历史素材库；普通鉴权刷新仍交由现有 CLI 管理，不复制或展示凭据。
- 真实验收通过后升级本机全局 CLI/skill，先保存原 wrapper 与链接目标，保留旧安装目录和 WIP。固定版本的公开发布、提交及推送仍不在授权内。

## 并行责任

所有人共享工作树，不得回退他人的修改。交卷时给修改文件、测试结果与未验证项。每位写入者只改自己的文件，不生成 client bundle。

- Grok：`scripts/local_image_gen.py`、新 `scripts/image_contract.py`、`contracts/image-capabilities.v1.json`、对应新 Python tests。
- Cursor：`studio/server.py`、`studio/director.py`（辅助调用信息）、新任务/接口测试；不改 CLI、job/templates 或前端。
- agy：`studio/job.py`、`studio/templates.py`、`prototypes/future-studio-v1/src/**` 与相应 Python/Node/E2E tests、前端 AGENTS；不改 server/CLI、hosted worker、Sites 包装。
- 主控：本文件、workflow schema、新 `scripts/artifact_ops.py` 及测试、可选依赖、用户文档、最终构建和集成。其他写入者完成后才修改其文件作必要集成。

## 1. 公共身份与能力接口（Grok 提供）

`scripts/image_contract.py` 不导入 CLI/server，标准库；提供：

- `CONTRACT_VERSION = "1.0"`。
- `build_identity(package_root: Path, version: str) -> dict`：version、revision（可为 null）、channel（branch 或 packaged）、contract_version、client_build（已打包 asset 名/摘要）。不调用网络、不读凭据。
- `provider_capability(provider: str, model: str = "") -> dict`：max_reference_images、max_outputs_per_call、aspects、qualities、resolutions、backgrounds、output_formats、supports_mask、can_pin_model、experimental、studio_allowed、verification（source/date，未知明确标记）。未知模型不得伪造已验证能力。
- `studio_model_rows() -> list[dict]`：兼容旧 models 行的 model/provider/aliases/aspects/qualities/resolutions，增加上述能力；只从同一份能力定义派生。不得为了省额度改用户显式路由。

`contracts/image-capabilities.v1.json` 是能力唯一数据源；兼容当前已支持模型和路由。新官方模型只按已核实的具体名称/字段声明，真实产物仍未验证；普通 CLI 显式 API 自定义 model 保留，但不自动上 Studio 菜单。

所有现代结果、回执与详情分开 `model_requested`、`model_reported`（无响应证据为 null）、`model_evidence`（provider_response/caller_reported/unknown）。旧 `model` 字段如为兼容保留，标明 `model_semantics=requested_legacy`，不能在现代界面标为实际模型。像素与 MIME 独立读取。dry-run 不冒充实测。

CLI auto 不选 Agy/Cursor 通用代理；显式实验需 `--experimental-agent`，不再使用危险自动放权 flags；仍受宿主确认/沙箱约束，无法工作时明确失败，不能绕过权限。Studio 继续拒绝它们。

## 2. Studio 任务合同（Cursor 提供）

### 确认与查找

- `POST /api/confirm-generate` 保留旧字段，增加可选 `request_id`。现代 UI 必须提供，合法不透明字符串 8–128 字符。同一确认/重试网络请求稳定复用该值。
- 同 request_id 与同编译任务返回原 batch；同键不同内容返回 409；不能以相同提示词 hash 吞掉用户有意的新采样。无键旧客户端维持兼容但不宣称幂等。
- `GET /api/batch?request_id=...` 可找回已接收请求；已有 `?id=` 兼容。找不到返回明确 404。持久幂等信息与 batch 同一存储，重启有效；并发只启动一个 worker。

### 部分成功与重试

- 批状态：queued/running/done/partial/failed/interrupted。partial 表示有成功产物也有未完成项。
- response 保留 success、batch_id、mode、status、done、jobs、results、error、session_id，增加 request_id、retry_of、retryable、uncertain、total。jobs 返回 id/status/error/warning/image/attempts/retry_safe。
- results 包含本批可交付成功结果，包括重试沿用的旧成功结果；不得隐藏已经落盘的图片和 receipt。
- `POST /api/retry-batch`：`{batch_id, request_id, allow_uncertain?: false}`。只重试失败/未执行项，保留成功项、原 session/parent 和系列依赖；同一 retry 的 request_id 仍幂等。运行中的任务返回冲突，不再建批。
- 重启时原 running job 标 interrupted/unknown outcome；不假定未计费。没有确定结果的项默认拒绝自动再调，返回 409、code=UNKNOWN_ATTEMPT；仅用户明确 allow_uncertain 后可重试。旧 queued/skipped 可安全重试。
- 同一失败批次已经存在后续 retry_of 批时，不同 request_id 也不得新开分支；返回 409、code=RETRY_SUPERSEDED、existing_batch=最新后续快照。客户端只恢复该批；需再次执行时由用户针对最新未完成批确认。
- 执行线程启动失败且任务尚 queued 时，持久记录为可恢复失败，retry_safe=true、attempts 不增加；不可伪装成永久 running。实际 running 后异常仍按未知处理。
- results 使用 image_id 明确标识库内文件（不可解析为 null），客户端以此匹配并按结果顺序展示，不以同名文件扩大匹配；仅旧载荷保留无歧义兼容。
- 网络传输失败只改变连接状态，不把服务端任务伪造为 failed；UI 提供重新连接/查询。只有确认原请求没收到时才用原 request_id 再投；查询也失败时保持未知，不重复生图。

### 辅助调用

optimize/look 记录 attempted backends 与实际 attempts/calls；失败切备不推定实际计费。已有显式按钮授权维持；跨供应商 fallback 须由 body `allow_fallback` 显式选择，默认 false；不再写死“一次”却多次调用。

## 3. 提示词、参考和逐稿确认（agy 提供）

- `brief` 增加可选 candidate_count（1–MAX_BATCH_JOBS）；候选数与风格数/页数是不同概念。明确“3 个候选/3张候选”可推断，但不将“3页”当人物套图；页模式本轮不实施，明确提示分开创建而非静默生成两张同稿。
- `reference_roles` 为与 images 同序列表：auto/identity/style/layout/product。默认 auto，不要求普通用户填表。只有 identity 或明确肖像上下文才锁人物；无人物要求优先，风格/构图图不得强制人物入画。
- reference_roles 与图片 ID 在 brief、confirm、revision、session recovery、实际发送与 receipts 中不丢失。缺 roles 旧客户端仍有效。
- 不同稿逐 job 显示与编辑；同稿候选可明确“同步所有候选”。AI 改写只更新当前稿；全组公共要求不整段覆盖不同内容。
- 前端按 /api/models 的 reference/output 能力提前校验；不截断图片。系列额外引用也计入限制。
- partial 进入候选并保留失败说明和“仅重试未完成”；结果匹配同时考虑 results 中沿用的旧图片，不能只按新 batch_id 过滤。

## 4. 本地确定性处理与登记（主控提供）

新 `scripts/artifact_ops.py` 提供下面接口，其他模块懒加载调用：

- `ingest_artifact(source: Path, store_root: Path, *, source_tool: str = "external", requested_model: str = "", prompt: str = "", parent: str = "") -> dict`：显式单文件、复制入 images、hash 去重、原文件不变、实际 MIME/尺寸/摘要、私有原子 receipt。caller 提供的 model 只记 requested，实际未知。不得扫描历史或调用模型。
- `export_artifact(source: Path, output: Path, *, width: int, height: int, format: str = "png", fit: str = "contain", background: str = "transparent", quality: int = 92, focus_x: float = .5, focus_y: float = .5, overwrite: bool = False, metadata: dict | None = None) -> dict`：可选 Pillow 后处理，支持 PNG/JPEG/WebP；cover/contain、焦点、alpha、白底 JPEG、资源上限与原子提交、保留原图、派生 receipt；返回 success/image/images/receipt/actual_width/actual_height/actual_mime/sha256/model_calls=0/processing/derived_from。不做生成或智能抠图。
- 可选依赖未装时抛 `ArtifactError`，code=OPTIONAL_DEPENDENCY_MISSING，明确安装命令；不偷偷联网安装。ingest 使用标准库已有图片信息读取，不强制 Pillow。

CLI 新增 `ingest <path> --source-tool ... --model-requested ... --out-dir <store>`；`export <path> -o <output> --width ... --height ... --format ... --fit contain|cover --background transparent|#RRGGBB --quality 1..100 --focus-x ... --focus-y ... [--overwrite]`。这些本地操作不探测/刷新生图账号，不调用 prompt optimize，不消费模型额度。

Studio 新增 `POST /api/export`，body `{image: libraryId, width, height, format, fit, background, quality, focus_x, focus_y}`；服务端只解析现有素材库 ID，不接受任意本机路径，分配输出名，调用 export_artifact 后保存派生记录并失效索引。返回 `{success:true,item:media_item,model_calls:0}`；缺可选依赖 503 + OPTIONAL_DEPENDENCY_MISSING。前端导出页提供自定义尺寸/格式和焦点，默认原图下载仍不依赖 Pillow；后处理成功可从返回 item URL 下载且素材库可找回。

## 5. 验证与完成

行为测试先失败再实现；覆盖并发幂等、响应丢失、partial、重启未知、失败项重试、多稿、无人物+构图参考、3候选、资源边界、实际格式/像素/alpha与入库重复。合约形状按 `contracts/studio-workflow.v1.schema.json` 检查。保留旧客户端与 fixture 边界。

各自只跑相关测试，主控集成后完整运行 Python/Node/Sites/build/Chromium。所有测试使用独立输出根，不触碰 `~/.local-image-gen` 或工作区 outputs 链接。没有真实 provider 验收时必须写未验证，不声称全部生图能力已跑通。
