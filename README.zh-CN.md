<p align="center">
  <img src="docs/logo.jpg" width="168" alt="local-image-gen 标志：取景框里的生成风景，带命令行箭头">
</p>

<h1 align="center">local-image-gen</h1>

<p align="center">
  用本机已经登录的编程助手订阅来生图、改图。<br>
  官方 API Key 只是兜底，不是前提。
</p>

<p align="center"><a href="README.md">English</a></p>

<p align="center">
  <img src="docs/cover.zh-CN.jpg" width="100%" alt="封面：用已登录的编程助手直接生图，无需额外 API Key">
</p>

核心生图与入库使用 Python 3.9+ 标准库；精确导出可选 Pillow（Python 3.10+）。既可以当 CLI，也可以当 Claude / Codex / Grok / Cursor / Gemini 等助手的 portable skill（`SKILL.md`）。

## 内部预览版：0.2.0-preview.1

本源码正在冻结为内部预览版，范围是单图创作、候选、改稿、显式入库和精确本地导出，不表示已达到稳定版发布标准。Codex 原生 Images 2.6 与 Nano Banana 2.1 已有本地适配及离线协议测试；真实账号可用性、画质和具体返回型号仍未验证。六案质量评估及目标平台、设备验收待完成。多页／多资产、任务 manifest、确定性合成 primitive 和编程代理的 image-only 隔离不在本次范围。固定包与回退见[内部预览交付](docs/local-candidate.md#internal-preview-020-preview1)。

## 为什么做这个

多数生图 skill 一上来就要付费 Key。如果你已经 `grok login`、`codex auth login`、装了 Antigravity `agy`，或登录过 `cursor-agent`，那次登录就应该能用。这个项目先走本地订阅，再走对应官方 API。

仓库**不会**内置非官方中转。API Key 路径默认只打官方地址：

| 供应方 | 官方默认 |
| --- | --- |
| xAI / Grok Key | `https://api.x.ai/v1` |
| OpenAI | `https://api.openai.com/v1` |
| Gemini Key | `https://generativelanguage.googleapis.com/v1beta` |

只有你显式设置 `--base-url` 或 `XAI_BASE_URL` / `OPENAI_BASE_URL` / `GEMINI_BASE_URL` 时才会改地址。


## 可靠任务与本地交付

确认后每次有意生成都有独立请求键；断线查询沿用同一键。部分成功会保留已完成图片，重试只执行未完成项。重启中断的调用结果若未知，须由用户明确接受可能再次耗额后才重试。不同稿分别编辑，参考图可区分人物身份、风格、构图、产品；明确无人物时不会反向加入人脸约束。多页/PDF 本轮仍要求分开创建。

回执分别记录 `model_requested` 与 `model_reported`；缺服务端证据时实际模型为未知。实际像素/MIME 从文件读取，不把请求设置当作实测。`doctor` 同时提供当前 checkout 的 revision/channel 与客户端构建身份，方便核对不同 harness 的安装；源码更新不会自动升级全局安装。

原生 harness 生成的图片可以显式 `ingest` 登记；256×256 JPG 等精确规格使用本地 `export`。两者不调用模型、不刷新登录。命令及可选依赖见[本地入库与精确交付](docs/local-artifacts.md)。

需要固定运行文件和技能快照时，可构建带逐文件摘要的[本地候选 ZIP](docs/local-candidate.md)。构建、验包不会安装到全局或公开发布。

## 使用前请读

- 这是给你**自己的登录**或**自己的官方 Key** 用的本地编排，不是免费生图网关。
- 生图会消耗你所选后端的配额或账单。
- `codex` 供应方是**实验项**：复用 `~/.codex/auth.json` 通过本地适配调用官方 Codex 客户端使用的订阅 Images 接口。官方 Images 2.6 产品公告不能证明本适配或此账号已验收；接口可能变化。需要公共 API 通路时，请用 `--provider openai` 加 `OPENAI_API_KEY`。
- 使用订阅通道前，请自行阅读 xAI、OpenAI、Google、Cursor 的服务条款。

自动路由默认优先 **Codex 原生生图（官方 Images 2.6 系列）**，选择器为 `codex-native-default`；用户显式选择优先。底层型号由订阅服务选择，兼容传输标识不代表已锁定 Sunburst／Flare；精确 API 型号走官方 OpenAI 通路。见[原生默认与模型目录](references/providers.md#codex-native-default-2026-11-15)。

## 安装

以下命令安装 `main`，**不会安装本内部预览版**；固定预览包请按[交付步骤](docs/local-candidate.md#internal-preview-020-preview1)处理。命令会克隆或更新到 `~/.local/share/local-image-gen`，把 `local-image-gen` 放到 PATH，并链到本机已有的编程助手（Codex、Claude、Cursor、Grok、Gemini、Trae、Hermes、DeepSeek Harness、OpenCode，以及共享的 Agents 目录）：

```bash
curl -fsSL https://raw.githubusercontent.com/DandreYang/local-image-gen/main/install.sh | bash
local-image-gen doctor
```

如果 `~/.local/bin` 不在 PATH 里，安装脚本会打印需要加的那一行 `export`。

此前稳定标签： [v0.1.5](https://github.com/DandreYang/local-image-gen/releases/tag/v0.1.5)（[全部 Release](https://github.com/DandreYang/local-image-gen/releases)）。

已经 clone 过的话，在仓库里跑 `./install.sh` 会用当前目录，不会再下一份。安装脚本只建符号链接，不会覆盖已有的实体 skill 目录。

已经装过：

```bash
local-image-gen doctor    # 后端、Dyro，以及 main 是否更新
local-image-gen update    # git pull --ff-only，再刷新包装脚本和 skill 链接
local-image-gen studio            # 打开本机 Studio（监听成功后打开浏览器）
local-image-gen studio --lan --daemon   # 在 Linux 主机上脱离终端；停用 --stop
local-image-gen studio --report --days 7  # 只输出本机聚合试用证据
```

Studio 是同一套 CLI 的未来科技本机创作台。`local-image-gen studio` 用一个回环进程同时服务 React 客户端与 API，默认绑定 `127.0.0.1:8765`，监听成功后才打开浏览器。生成确认卡完全在本地整理；用户确认前不会调用搜索或文本模型，也不会消耗模型额度。回执会把“请求设置”和解码后的真实 MIME / 像素分开记录。设置展示本地发现的通路及共享模型目录声明的请求参数。这是实现能力，不能当成真实可用性或画质证据；Codex 原生画幅／品质请求仍待真实验收，实际像素与 MIME 以回执中的返回文件为准。确认卡上显示什么就发送什么；卡上的「用 AI 改写终稿」是生成前唯一的文本模型调用，且只在你点击时发生。

Studio 当前只开放可直接调用或已隔离的安全通路：Grok 登录、实验性的 Codex 登录，以及已配置 Key 的 Gemini/OpenAI/xAI 官方 API。Antigravity 与 Cursor 仍可在独立 CLI 中使用，但在其编程代理能收敛为 image-only 权限前，Studio 不展示它们。`--fixture` 可零额度跑完整界面，假图只写入 `<share home>/fixture-outputs`，不会进入真实素材库；没有任何登录的机器会看到「接通一条通路」面板（每条通路的确切命令与「重新检测」按钮），而不是一个死界面；`--no-open` 不打开浏览器；`--daemon` 会等到端口真正监听后才报告成功；`--stop` 遇活动批次会拒绝，只有显式 `--stop --force-stop` 才强制中断。`--lan` 必须使用服务端打印的随机 Studio token，且只能用于可信网络；当前不提供 TLS。

`studio --report --days 7` 会汇总完成/中断率、首张耗时、provider/model 成功率以及真实 MIME/像素覆盖率。报告只含聚合数据，不输出提示词、路径、文件名、批次 ID 或失败正文。

`update` 遇到脏工作区、读不了 git status、不是 git 仓库、origin 不是官方 GitHub、或不在 `main`/`master` 会拒绝。它只跑 `git pull --ff-only origin main`。不会再跑 `curl | bash`。生图命令不会去 GitHub 查新版本。`LOCAL_IMAGE_GEN_SKIP_UPDATE_CHECK=1` 会跳过 doctor 的新鲜度 GET（Dyro 的 5 秒 spawn 应设置此项）。

## 可选的 Dyro

这个项目**不依赖** [Dyro](https://github.com/DandreYang/DyroEngineeringFlow)，仍然是独立的 CLI 和 skill。

如果在 Dyro 工作区里运行（上级目录有 `dyro.toml`），又没传 `-o` / `--out-dir`，图片会写到 `<workspace>/outputs/images`。这个目录是指向 `~/.local-image-gen/` 的软链，blobs 放在用户级仓库里（和 Codex 的 `~/.codex/generated_images` 同一思路），而不是 `repositories/` 或任务 worktree。`-o` 始终优先。可用 `LOCAL_IMAGE_GEN_OUTPUTS` 覆盖仓库路径。

`local-image-gen doctor` 会报告后端、是否检测到 Dyro CLI / 工作区，以及这份安装是否落后于 `main`。不会真正生图。`--doctor` 是别名。

## 用法

```bash
python3 scripts/local_image_gen.py --list-providers
python3 scripts/local_image_gen.py --list-models

python3 scripts/local_image_gen.py "极简科技封面，无文字" \
  --aspect-ratio 16:9 --quality high --optimize auto -o outputs/cover.png

python3 scripts/local_image_gen.py "电影感城市夜景" \
  --provider grok --model grok-imagine-image-2.0 \
  --aspect-ratio 16:9 --resolution 2k --quality medium -o outputs/city.png

python3 scripts/local_image_gen.py "水彩狐狸在雪林里" \
  --provider agy --experimental-agent --model gemini-3.1-flash-image \
  --aspect-ratio 3:4 --resolution 2k -o outputs/fox.png

python3 scripts/local_image_gen.py "干净的产品静物" \
  --provider openai --model gpt-image-2 --aspect-ratio 1:1 -o outputs/still.png

python3 scripts/local_image_gen.py doctor
python3 scripts/local_image_gen.py "test" --dry-run --aspect-ratio 1:1
```

已安装该 skill 的助手应直接运行 `scripts/local_image_gen.py`，不要只给命令建议。

## 供应方

| `--provider` | 默认模型 | 订阅 / CLI | 官方 API Key |
| --- | --- | --- | --- |
| `auto` | 自动选择 | 是 | 是 |
| `grok` | `grok-imagine-image-2.0` | `grok login` | `XAI_API_KEY` |
| `agy` / `antigravity` | `gemini-3.1-flash-image` | 本地 `agy` | — |
| `cursor` | `gemini-3-pro-image` | 本地 `cursor-agent` | — |
| `gemini` | `gemini-3.1-flash-image` | 仅官方 Gemini API | `GEMINI_API_KEY` |
| `codex` | `codex-native-default`（Images 2.6 系列） | 实验性 `codex auth login` | —（请用 `openai`） |
| `openai` | `gpt-image-2` | — | `OPENAI_API_KEY` |
| `xai` | `grok-imagine-image-2.0` | — | `XAI_API_KEY` |

未指定模型时，`auto` 先选 Codex 原生生图，再按目录顺序选可用的 Grok、Gemini、xAI、OpenAI 通路。当前 harness 不覆盖该默认；用户显式指定 provider/model 时优先。不会自动拉起 Antigravity/Cursor 编程代理；它们只保留显式 `--provider agy|cursor --experimental-agent` 入口，仍服从宿主权限与沙箱。Nano Banana 自动路由与显式 `--provider gemini` 使用官方 Gemini API。

参数对照见 [`references/providers.md`](references/providers.md)。模型清单以 `--list-models` 为准。

## 提示词

多数人和多数编程助手不会写生产级生图提示词。CLI **不会**默认改写你的原文。

| 参数 | 作用 |
| --- | --- |
| `--raw` | 原文直送 |
| `--prompt-profile cover\|poster\|portrait\|product\|edit` | 用确定性模板包一层，不调文本模型 |
| `--optimize auto` | 短/空泛提示词会编译；上一张图若是另一家的成品提示词，也会按目标家族重适配。同族文本模型（`grok login` 或官方 Key），冻结系统提示，无工具，不拉起 `agy` / `cursor-agent` |
| `--optimize on` | 总是按目标家族编译；`--raw` 除外。Imagine 与 Nano Banana 互转要用这个 |
| `--optimize off` | 默认。原文传输 |

`--dry-run --optimize auto` 可以只打文本模型，看 JSON 里的 `prompt.used`，不消耗生图配额。每次结果都带 `prompt.original` / `prompt.used` / `prompt.optimize`。省略 `-o` 时，默认文件名的 hash 用的是原文。

写法见 [`references/prompts.md`](references/prompts.md)。

`--mask` 只支持官方 OpenAI Images 局部重绘（`--provider openai`）。Grok Imagine 编辑最多 3 张参考图。

## 配置

Key 和可选自定义 base，进程环境之后按下面顺序取第一个：

1. `--api-key-file`
2. `./.env`
3. `~/.local-image-gen.env`
4. `~/.config/local-image-gen.env`

参考 [`.env.example`](.env.example)。不要提交真实 env 文件。

单次覆盖用 `--base-url` / `--api-base`。订阅通道忽略自定义 base，继续走官方登录入口。

## 开发

```bash
python3 tests/test_local_image_gen.py
python3 tests/test_prompt_compile.py
python3 scripts/local_image_gen.py --version
python3 scripts/local_image_gen.py doctor
```

核心功能没有第三方 Python 依赖。精确导出使用可选的 `requirements-artifacts.txt`，详见[本地入库与精确交付](docs/local-artifacts.md)。

## 许可证

[MIT](LICENSE)

## 相关兄弟项目

[`DyroEngineeringFlow`](https://github.com/DandreYang/DyroEngineeringFlow)（`dyro`）是可选的第一方交付控制面。同屋不是同一产品：本 CLI 不依赖它，装其中一个也不会装上另一个。如果已经在 Dyro 工作区里，省略 `-o` / `--out-dir`，图片会写到 `<workspace>/outputs/images`（软链到 `~/.local-image-gen/`）。
