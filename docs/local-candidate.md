# 固定本地候选包

候选包用于复核当前工作树的运行文件和技能交付材料。构建与验包使用 Python 3.9+ 标准库，不调用模型、不读取账号，不安装或切换全局入口，也不执行安装脚本。它不是发布动作。

在仓库根目录中，指定一个尚不存在的 ZIP 路径：

```sh
python3 scripts/build_local_candidate.py --output /private/tmp/local-image-gen-candidate.zip
python3 scripts/build_local_candidate.py --verify /private/tmp/local-image-gen-candidate.zip
```

两条命令都返回 JSON。成功时包含 `candidate_id`、整个 ZIP 的 `sha256`、文件数和字节数；失败时返回结构化错误与非零退出码。已有目标路径会被保留，不能用本命令覆盖。临时 ZIP 在目标目录内建立，经自验证后以独占方式原子提交；失败时清理临时文件。目标目录需已存在。

候选 ZIP 只有一个 `local-image-gen/` 根目录。`candidate-manifest.json` 记录每个交付文件的 SHA-256、字节数和规范权限。`candidate_id` 对不含自身 ID 的规范 manifest 求摘要，包含来源身份；相同内容与相同来源身份会得到相同包字节，不受源文件 mtime 或权限变化影响。

`source_build_identity` 的 `head`、`channel`、`dirty` 描述构建时的来源，`clienthash` 仅覆盖 HTML 当前引用的 JS/CSS。工作树修改和未跟踪的必要文件按实际内容打包，不能把 dirty 包当成完全等于 HEAD。解压包不含 `.git`，因此它运行时的 revision 会是 null、channel 为 packaged；来源追溯应看 manifest。验包只检查完整性与白名单，**不是数字签名，也不能证明作者或发布者真实性**。

白名单包含 CLI 及其本地模块（含 `gemini_interactions.py` 同步图像接口适配）、Studio 运行模块、两份合同、客户端 HTML、HTML 当前引用的一个 `index-*.js` 与一个 `index-*.css`、`deep-space-grid.png`，以及许可证、变更日志、可选依赖说明、安装脚本和技能说明。另固定包含已跟踪的 `.env.example` 示例模板，便于说明书中的相对链接与配置步骤可用；这是示例模板，不能放入真实凭据。技能参考只带 `references/prompts.md` 与 `references/providers.md`，文档只带本页和 `docs/local-artifacts.md`。打包器自身也在包内，可用于解压后的离线验包。

不会扫描或打包整个仓库、整个 scripts 目录；不会带入测试、prototype、node_modules、Git 元数据、真实 env/auth（仅 `.env.example` 模板例外）、outputs、用户素材、分析报告或日志。源文件及其父路径中的符号链接、非普通文件、多硬链接文件、缺失文件和读取期间变化都会导致构建失败。必要的未跟踪文件仍会交付。

验包在读取内容前限制条目数、单文件/总展开大小和 manifest 大小，拒绝重复条目、路径别名/越界、链接、额外或缺失文件、错误类型/尺寸/摘要/权限。它不自动解压，也不会执行包内代码。先使用你信任的打包器验包，通过后再在仓库外的新目录中解压做 CLI、fixture API 和本地导出验证；这些独立烟测不由打包器代跑。

## 数据路径与回退演练

切换代码根前，先记录并核对三个有效数据路径：`LOCAL_IMAGE_GEN_HOME`（共享常用句与运行状态）、`LOCAL_IMAGE_GEN_OUTPUTS`（CLI 输出根）及 `LOCAL_IMAGE_GEN_STUDIO_OUTPUTS`（Studio 作品库根）。如已有 `STUDIO_SNIPPETS_PATH`，原样保留，其优先级高于共享常用句路径。账号继续留在各 harness 的原登录位置；不复制到候选代码目录。

仅设置 CLI 输出变量并不能保证 Studio 在所有工作目录使用同一库：无 Dyro workspace 时 Studio 可回落到代码包内 `outputs`；fixture 也有独立输出默认值。因此切换时需确保 Studio 的有效数据根保持一致：可以保留调用者已有覆盖，或按下述预览部署方案使用包根 `outputs` 软链。不要在全局 wrapper 给 Studio 库注入默认值；先核对 `/api/doctor` 的 `studio_runtime.outputs_root`，不能以启动成功推断它已读到原有作品。

候选版与开发版共用相同数据根时，可在不搬迁素材的情况下切换代码。先停旧服务并确认 writer 租约释放，再启动另一代码根；回退仅切换代码，保留候选版期间新增的作品与常用句。锁文件会保留 inode，不能手工删除它来绕过正在运行的 writer。实际切换前仍须用隔离合成库复核原有作品、回执、parent、引用角色、项目、常用句与新增导出。fixture doctor 不探测真实账号；它只证明本机运行与存储链路，不证明真实 provider 可用。

当前布局含32个payload文件，包含NB2.1与Codex原生Images两个适配模块。manifest的schema/1表示清单结构，不表示所有历史文件布局互通；旧31/30文件候选应使用其随附或对应可信旧版验包器，旧包及回退代码继续保留。


## Internal preview: 0.2.0-preview.1

本版用于内部受控试用，范围为单图、候选、改稿、入库和精确导出。官方 Images 2.6 产品公告、本地适配实现、真实账号可用性与返回型号是不同证据：默认 `codex-native-default` 对应官方2.6系列，兼容 wire 为 `gpt-image-2`，实际具体型号在服务端不报告时保持 unknown。Codex native 与 NB2.1 的真实账号、画质／画幅验收，以及六案质量和目标平台／设备／读屏验收仍待完成。多页／多资产、任务 manifest、确定性合成和 image-only 代理隔离不在本次范围。

`main` 一键安装及此前 `v0.1.5` 稳定标签不包含本预览。固定预览应使用冻结源码所构建并验过摘要的候选包；不要用 `update` 把预览当作 main 自动升级。下列是部署步骤，不表示已执行安装或公开发布：

1. 将验过摘要的 ZIP 解压到新的版本目录，例如 `~/.local/share/local-image-gen-previews/0.2.0-preview.1/local-image-gen`，重新核对32个payload与manifest。保留旧版本及其完整性证据。
2. 记录原 CLI wrapper 字节、权限和每个 skill 链接的原始目标，解析所有间接链接。先确认原 Studio 没有活动任务、writer 已退出；不要删除仍持有租约的锁文件。已有实体 skill 目录保持不动。
3. 固定原来的共享常用句／运行状态根、CLI 输出根和 Studio 库根；保留显式 `STUDIO_SNIPPETS_PATH`。本机原库为 `~/.local-image-gen`、共享根为 `~/.local/share/local-image-gen` 时，旧共享根中的 snippets、旧代码与 WIP 原样保留，不搬迁或覆盖。其他机器须先查有效路径，不能照抄本机路径。
4. 在新包根额外部署 `outputs` 软链指向原 Studio 库，确保 skill 直接运行绝对 `scripts/local_image_gen.py` 且仓外无 Dyro 时，Studio 的包内回落也使用原库。该链接属于本机部署配置，不修改32个payload，也不加入候选ZIP。显式环境变量及 Dyro 工作区选择仍有更高优先级。全局 CLI wrapper 只用 `exec` 调用固定版本的 CLI，不注入任何数据变量，也不修改系统 `HOME`；调用者已有的覆盖原样继承。尤其不能在 wrapper 默认设置指向真实库的 `LOCAL_IMAGE_GEN_STUDIO_OUTPUTS`，因为它高于 fixture 路径，会破坏零额度演练的库隔离。裸 skill 的仓外回落由包根 `outputs` 软链保障，fixture 则继续使用独立库。
5. 用同目录临时文件／链接原子切换 CLI wrapper 与必要 skill 链接到固定版本。通用 `install.sh` 会跳过指向其他目标的现有 skill 链接，因此不能只运行它就认定所有 harness 已同步。核对 CLI 与所有 skill 的最终解析目标及版本；再用隔离合成库验 fixture、配置和回退，不把 fixture 当成 provider 可用性证明。
6. 回退时停止固定版 writer，恢复原 wrapper 字节／权限及原链接目标。数据仍在原根，候选版新增作品与常用句一并保留；不反向复制、不覆盖旧库。固定包、旧代码及回退记录继续保留。
