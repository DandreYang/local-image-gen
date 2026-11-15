<p align="center">
  <img src="docs/logo.jpg" width="168" alt="local-image-gen logo: a viewfinder framing a generated landscape, with a CLI caret">
</p>

<h1 align="center">local-image-gen</h1>

<p align="center">
  Generate or edit images from the coding-agent subscriptions already on your machine.<br>
  Official API keys are a fallback, not a prerequisite.
</p>

<p align="center"><a href="README.zh-CN.md">中文说明</a></p>

<p align="center">
  <img src="docs/cover.jpg" width="100%" alt="Cover: Generate with the coding-agent login you already have. No extra API Key">
</p>

Core generation and ingest use Python 3.9+ and the standard library. Exact exports optionally use Pillow (Python 3.10+). Works as a CLI and as a portable agent skill (`SKILL.md`) for Claude, Codex, Grok, Cursor, Gemini, and similar tools.

## Internal preview: 0.2.0-preview.1

This source is being frozen as an internal preview for single-image creation, candidates, revisions, explicit ingest and exact local export. It is not a stable-release readiness claim. Codex native Images 2.6 and Nano Banana 2.1 have local adapters and offline protocol tests; live account access, output quality and the specific returned model remain unverified. The six-case quality evaluation and target-platform/device acceptance are still pending. Multi-page/multi-asset workflows, task manifests, deterministic composition primitives and image-only coding-agent isolation are outside this preview. See [fixed preview packages and rollback](docs/local-candidate.md#internal-preview-020-preview1).

## Why this exists

Most image skills ask for a paid API key first. If you already ran `grok login`, `codex auth login`, Antigravity `agy`, or `cursor-agent login`, that session should be enough. This project routes to the local login when it can, then to the matching official API.

It does **not** ship unofficial proxy hosts. API-key calls default to:

| Provider | Official default |
| --- | --- |
| xAI / Grok key | `https://api.x.ai/v1` |
| OpenAI | `https://api.openai.com/v1` |
| Gemini key | `https://generativelanguage.googleapis.com/v1beta` |

Override only when you set `--base-url` or `XAI_BASE_URL` / `OPENAI_BASE_URL` / `GEMINI_BASE_URL`.

Default automatic routing prefers **Codex native images (official Images 2.6 family)** through `codex-native-default`. Explicit provider/model choices take precedence. The native service selects the underlying model; its compatibility wire slug does not pin Sunburst or Flare. Exact API model IDs use the official OpenAI route. See the [model catalog](references/providers.md#codex-native-default-2026-11-15).

## Disclaimer

- This is a local orchestrator for **your** login or **your** official key. It is not a free image gateway.
- Image generation consumes the quota or billed usage of the backend you selected.
- The `codex` provider is **experimental**. It reuses `~/.codex/auth.json` through a local adapter for the subscription Images endpoint used by the official Codex client. The official Images 2.6 product announcement does not validate this adapter or this account. The endpoint may change without notice; use `--provider openai` with `OPENAI_API_KEY` when you need the public API path.
- Review the terms of xAI, OpenAI, Google, and Cursor before you rely on a subscription path.

## Install

The following command installs from `main`; it does **not** install this internal preview. For a fixed preview, use the [candidate procedure](docs/local-candidate.md#internal-preview-020-preview1). It clones or updates `~/.local/share/local-image-gen`, puts `local-image-gen` on your PATH, and links the skill into any coding agent already on this machine (Codex, Claude, Cursor, Grok, Gemini, Trae, Hermes, DeepSeek Harness, OpenCode, and the shared Agents root):

```bash
curl -fsSL https://raw.githubusercontent.com/DandreYang/local-image-gen/main/install.sh | bash
local-image-gen doctor
```

If `~/.local/bin` is not on your PATH, the installer prints the one `export` to add.

Previous stable tagged release: [v0.1.5](https://github.com/DandreYang/local-image-gen/releases/tag/v0.1.5) ([all releases](https://github.com/DandreYang/local-image-gen/releases)).

From a git checkout, `./install.sh` uses that checkout instead of cloning again. The installer only creates symlinks; it will not replace an existing real skill directory.

Already installed:

```bash
local-image-gen doctor    # backends, Dyro, and whether main is newer
local-image-gen update    # git pull --ff-only, then refresh the wrapper and skill links
local-image-gen studio            # open the local Studio UI (opens a browser)
local-image-gen studio --lan --daemon   # detach on a Linux host; then --stop
local-image-gen studio --report --days 7  # aggregate-only local dogfood evidence
```

Studio is the future-tech local creation workspace for the same CLI. `local-image-gen studio` serves the bundled React client and API from one loopback process at `127.0.0.1:8765`, then opens the browser after bind. Building the confirmation card is local and quota-free; no search or text model runs before explicit confirmation. The UI records requested settings separately from the image's decoded MIME type and pixel dimensions. Settings list providers discovered locally and the request options declared in the shared model catalog. These options are implementation capabilities, not live availability or output-quality evidence; native Codex canvas/quality requests still require live acceptance. The receipt records the actual returned pixels and MIME separately. The confirmation card sends exactly the draft it shows; `用 AI 改写终稿` on that card is the only text-model call before generation, and only when you click it.

Studio currently enables direct/sandboxed paths only: Grok login, experimental Codex login, and official Gemini/OpenAI/xAI API keys when configured. Antigravity and Cursor remain available in the standalone CLI, but Studio hides them until their coding-agent workers can be restricted to an image-only permission boundary. `--fixture` runs the complete UI without model quota and keeps its canned images in `<share home>/fixture-outputs`, never in your real library. A machine with no login sees a 接通一条通路 panel with the exact command per provider and a 重新检测 button instead of a dead screen. `--no-open` skips the browser. `--daemon` waits for the server to bind before reporting success; `--stop` refuses to interrupt an active batch, while `--stop --force-stop` is the explicit emergency override. `--lan` requires the random Studio token printed by the server and must only be used on a trusted network; it does not add TLS.

`studio --report --days 7` summarizes local dogfood completion, interruption, first-image latency, provider/model success, and actual MIME/pixel coverage. It is aggregate-only and omits prompts, paths, filenames, batch IDs, and failure text.

`update` refuses a dirty checkout, a tree whose git status cannot be read, a non-git copy, a non-official `origin`, and any branch other than `main`/`master`. It only runs `git pull --ff-only origin main`. It does not run `curl | bash`. Generate commands never check GitHub for a new version. `LOCAL_IMAGE_GEN_SKIP_UPDATE_CHECK=1` skips the doctor freshness GET (Dyro's 5s spawn should set this).


## Reliable tasks and local delivery

Each intentional generation has a request ID. Reconnects reuse that ID; partial batches keep successful images and retry only unfinished work. Calls interrupted by restart have an unknown outcome and require explicit consent before a potentially billable retry. Drafts are edited individually, and references can identify a person, style, layout, or product. A no-people request takes precedence. Multi-page/PDF creation remains separate work.

Receipts distinguish `model_requested` from `model_reported`; actual identity is unknown without server evidence. Pixels and MIME come from the file. `doctor` includes checkout revision/channel and client build identity to distinguish harness installs; source changes do not update a global installation.

Use explicit `ingest` to register native harness images and local `export` for exact pixels and PNG/JPEG/WebP delivery. Neither invokes a model or refreshes login. See [commands and optional dependency](docs/local-artifacts.md).

For a fixed runtime and skill snapshot with file checksums, build a [local candidate ZIP](docs/local-candidate.md). Building and verifying a candidate does not install it or publish a release.

## Optional Dyro

This project does **not** require [Dyro](https://github.com/DandreYang/DyroEngineeringFlow). It stays a standalone CLI and skill.

If you run it inside a Dyro workspace (an ancestor `dyro.toml`) and omit `-o` / `--out-dir`, images go to `<workspace>/outputs/images`. That path is a symlink to `~/.local-image-gen/`, so blobs live in a user-level store (same idea as Codex `~/.codex/generated_images`) instead of `repositories/` or a task worktree. `-o` always wins. Override the store with `LOCAL_IMAGE_GEN_OUTPUTS`.

`local-image-gen doctor` reports backends, whether a Dyro CLI or workspace is present, and whether this install is behind `main`. It does not generate an image. `--doctor` is an alias.

## Usage

```bash
# See what this machine can use
python3 scripts/local_image_gen.py --list-providers
python3 scripts/local_image_gen.py --list-models

# Auto: prefer Codex native images, then other eligible catalog routes
python3 scripts/local_image_gen.py "minimal tech cover, no text" \
  --aspect-ratio 16:9 --quality high --optimize auto -o outputs/cover.png

# Grok Imagine 2.0 via grok login
python3 scripts/local_image_gen.py "cinematic night city" \
  --provider grok --model grok-imagine-image-2.0 \
  --aspect-ratio 16:9 --resolution 2k --quality medium -o outputs/city.png

# Nano Banana via Antigravity
python3 scripts/local_image_gen.py "watercolor fox in snow" \
  --provider agy --experimental-agent --model gemini-3.1-flash-image \
  --aspect-ratio 3:4 --resolution 2k -o outputs/fox.png

# Official OpenAI Images API
python3 scripts/local_image_gen.py "clean product still" \
  --provider openai --model gpt-image-2 --aspect-ratio 1:1 -o outputs/still.png

# Diagnose without spending quota
python3 scripts/local_image_gen.py doctor
python3 scripts/local_image_gen.py "test" --dry-run --aspect-ratio 1:1
```

Agents that have the skill installed should run `scripts/local_image_gen.py` instead of only suggesting a command.

## Providers

| `--provider` | Default model | Subscription / CLI | Official API key |
| --- | --- | --- | --- |
| `auto` | chosen by routing | yes | yes |
| `grok` | `grok-imagine-image-2.0` | `grok login` → `~/.grok/auth.json` | `XAI_API_KEY` |
| `agy` / `antigravity` | `gemini-3.1-flash-image` | local `agy` | — |
| `cursor` | `gemini-3-pro-image` | local `cursor-agent` | — |
| `gemini` | `gemini-3.1-flash-image` | official Gemini API only | `GEMINI_API_KEY` |
| `codex` | `codex-native-default` (Images 2.6 family) | experimental `codex auth login` | — (use `openai`) |
| `openai` | `gpt-image-2` | — | `OPENAI_API_KEY` |
| `xai` | `grok-imagine-image-2.0` | — | `XAI_API_KEY` |

Without an explicit model, `auto` prefers Codex native images, then eligible Grok, Gemini, xAI and OpenAI routes in catalog order. The current harness does not override this default; explicit provider/model choices take precedence. It never launches Antigravity/Cursor coding-agent workers. Those require explicit `--provider agy|cursor --experimental-agent` and remain subject to host permission and sandbox checks. Automatic Nano Banana routing and explicit `--provider gemini` use the official Gemini API.

Parameter mapping lives in [`references/providers.md`](references/providers.md). `--list-models` is the executable catalog.

## Prompts

Most people (and most coding agents) do not write a production image prompt. The CLI will not silently rewrite you.

| Flag | What it does |
| --- | --- |
| `--raw` | Send the prompt unchanged |
| `--prompt-profile cover\|poster\|portrait\|product\|edit` | Wrap a short request in a deterministic template. No extra model call |
| `--optimize auto` | Compile short/generic prompts, and remap a prompt written for a different image family. Family-matched text model (Grok login / official keys). Frozen system prompt, no tools, no `agy`/`cursor-agent` |
| `--optimize on` | Always compile for the target family, unless `--raw`. Use this when switching Imagine ↔ Nano Banana |
| `--optimize off` | Default. Transport the prompt as given |

`--dry-run --optimize auto` can call the **text** model so you can read `prompt.used` without spending an image. The JSON always includes `prompt.original`, `prompt.used`, and `prompt.optimize`. If you omit `-o`, the default filename hash is the original prompt.

Grammar and examples: [`references/prompts.md`](references/prompts.md).

`--mask` is official OpenAI Images inpaint only (`--provider openai`). Grok Imagine edits take at most 3 reference images.

## Configuration

Keys and optional custom bases, first match wins after process env:

1. `--api-key-file`
2. `./.env`
3. `~/.local-image-gen.env`
4. `~/.config/local-image-gen.env`

See [`.env.example`](.env.example). Never commit a real env file.

CLI override for one request: `--base-url` / `--api-base`. Subscriptions ignore a custom base and keep their official login endpoint.

## Development

```bash
python3 tests/test_local_image_gen.py
python3 tests/test_prompt_compile.py
python3 scripts/local_image_gen.py --version
python3 scripts/local_image_gen.py doctor
```

No third-party Python dependencies for core features. Exact exports use optional `requirements-artifacts.txt`; see [local artifact delivery](docs/local-artifacts.md).

## License

[MIT](LICENSE)

## Related sibling

[`DyroEngineeringFlow`](https://github.com/DandreYang/DyroEngineeringFlow) (`dyro`) is an optional first-party delivery control plane. Same house, not the same product: this CLI does not require it, and installing one does not install the other. If you already have a Dyro workspace, omit `-o` / `--out-dir` and images go to `<workspace>/outputs/images` (a symlink to `~/.local-image-gen/`).
