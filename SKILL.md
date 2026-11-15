---
name: local-image-gen
description: "Generate or edit local images using Codex, Grok, or Gemini/Antigravity subscriptions when logged in, with optional API keys for the same models. Use when the user asks to 生图, 画图, 生成图片, 文生图, 改图, 编辑图片, 配图, 插图, 封面, 海报, image generation, image edit, inpaint, gpt-image-2, grok-imagine, nano banana, or wants to pick model, size, aspect ratio, quality, or resolution. Use when the user runs /local-image-gen."
---

# Local Image Gen

Turn local coding-agent subscriptions into a portable image CLI. Prefer a logged-in Codex / Grok / Gemini-Antigravity session over a paid API key. The user may still pin a provider, model, size, quality, or resolution.

Run the bundled script. Do not stop at command suggestions.

## Script

`scripts/local_image_gen.py` — core generation and ingest: Python 3.9+, stdlib only. Exact export optionally uses Pillow on Python 3.10+; see [local artifacts](docs/local-artifacts.md).

If the current working directory is not the skill root, call the script by absolute path.

```bash
python3 scripts/local_image_gen.py --list-providers
python3 scripts/local_image_gen.py --list-models
python3 scripts/local_image_gen.py doctor
python3 scripts/local_image_gen.py "蓝白极简课程封面，无文字" --aspect-ratio 1:1 --quality high -o outputs/cover.png
```

## When this skill is active

1. If the user named a provider or model, pass it through. Do not silently switch families.
2. If the user did not name one, run with `--provider auto`. Without a named model, auto prefers Codex native images (`codex-native-default`, official Images 2.6 family), then the other eligible logins/official API keys in the shared catalog order. A current harness does not override this default; `gpt-image-*` is a family description, never a literal ID. It never launches Antigravity or Cursor coding-agent workers. Those require an explicit provider and `--experimental-agent`; do not add that flag without an explicit request to use the experimental route.
3. If this session is Grok and the script's Grok backend fails with a login error, fall back to native `image_gen` / `image_edit`. Those native tools only expose `aspect_ratio`; they cannot honor `--quality`, `--resolution`, or a non-Grok model.
4. You own the last prompt the image model sees, unless the user gave a detailed one or asked for verbatim / `--raw`.
   - Write in the **target family's** craft from `references/prompts.md`. Do not use `$imagegen` labels for Grok or Nano Banana.
   - Imagine (Grok / xAI): 2–5 cinematic sentences, subject first. No `Use case:` labels.
   - gpt-image-2 / official OpenAI: filled `$imagegen` labeled lines, including Color / Materials / Text / Typography when they help.
   - Nano Banana (agy / Cursor / Gemini): director brief, strong verb, materials and camera. No `$imagegen` labels.
   - Grok Imagine API and Antigravity/Cursor workers do **not** rewrite. Short Grok/agy requests need `--optimize auto` or your own expansion.
   - Short or generic: expand yourself **or** `--optimize auto`. Do not do both.
   - Switching families: re-adapt the previous `prompt.used`. `--optimize auto` remaps labels ↔ prose. Imagine ↔ Nano Banana needs `--optimize on`.
   - Same language as the user. No Midjourney/SD tag soup. Do not invent brands, slogans, people, or extra objects.
   - Edits (`-i`): name what stays and what changes. Do not restyle the whole frame.
   - `--raw` stays verbatim. `--prompt-file` stays verbatim unless `auto` sees a wrong-family format. `--optimize` defaults to `off`; never pass `--optimize on` after you already expanded the prompt for this family.
   - `--provider codex` still compiles when `--optimize on|auto` (gpt-image family). Native Images requests do not add a Responses controller. The legacy explicit `--model gpt-image-2` route still uses that controller; Studio sends the compiled draft with `--raw` when it already compiled.
5. One image per run unless the user asks for variants (`--n`). Distinct assets are separate calls.
6. If `doctor` reports `install.update_available`, tell the user to run `local-image-gen update`. Do not `curl | bash`, and do not attach an update to a generate command.
7. Only start Studio when the user asks to open the UI. Run `local-image-gen studio` (or `python3 scripts/local_image_gen.py studio`). Do not attach it to a generate command.
8. For native harness images, use `ingest` with the explicit saved file to register it; never scan session directories for images. A caller's model label is requested metadata, not proof of actual model identity. For a required final pixel size or format, use local `export` after generation. Neither operation invokes a model.

## Parameters the user can specify

| Intent | Flag | Notes |
| --- | --- | --- |
| Provider | `--provider auto\|grok\|codex\|agy\|antigravity\|cursor\|gemini\|openai\|xai` | `agy`/`cursor` require `--experimental-agent`; auto excludes them. Gemini uses its official API. |
| Model | `--model` | See `--list-models` and lifecycle status. Codex native default uses `codex-native-default` (`gpt-image-2.6` is a native-family alias); exact Sunburst/Flare API IDs require the official `openai` route; retired/pending IDs fail before generation. Examples: `grok-imagine-image-2.0`, `gpt-image-2`, `gemini-3.1-flash-image` |
| Aspect | `--aspect-ratio` / `--aspect` | `1:1`, `16:9`, `9:16`, `4:3`, `3:4`, `3:2`, `2:3`, `2:1`, `1:2`, or `square` / `landscape` / `portrait`. Grok sends `aspect_ratio` to the official xAI API (it rejects a pixel `size`); custom OpenAI-compatible bases also get an explicit `size` (9:16 at 2k → `1152x2048`). The script fails if the saved file is a different ratio |
| Exact size | `--size WIDTHxHEIGHT` | Used when the backend accepts pixel sizes (Codex / OpenAI-compatible). Do not combine with `--aspect-ratio` |
| Quality | `--quality auto\|low\|medium\|high` | Mapped per backend |
| Clarity / resolution | `--resolution 1k\|2k\|4k` | Grok Imagine: `1k`/`2k`. Gemini: `1K`/`2K`/`4K`. High quality with no resolution becomes `2k` |
| Edit / reference | `-i` / `--image` (repeatable) | Local path, `http(s)` URL, or `data:image/...`. This Grok adapter currently accepts at most 3; this is an implementation limit, not a verified provider maximum. |
| Inpaint mask | `--mask` | PNG whose transparent regions are edited. **Only** `--provider openai`. |
| Prompt profile | `--prompt-profile cover\|poster\|portrait\|product\|edit` | Deterministic template. No text-model call. |
| Optimize prompt | `--optimize off\|on\|auto` | Target-family text model, frozen system prompt, no tools. Default `off`. `auto` rewrites short/generic prompts and remaps a prompt written for another family. |
| Verbatim | `--raw` | Skip profile and optimize. |
| Output | `-o` / `--output` | Existing files become `name-v2.png` unless `--overwrite` |
| Keys file | `--api-key-file` | Optional dotenv with `XAI_API_KEY`, `OPENAI_API_KEY`, `GEMINI_API_KEY`, `GOOGLE_API_KEY`, plus optional `*_BASE_URL` |
| API base | `--base-url` / `--api-base` | API-key path only. Defaults to the official host. Also `XAI_BASE_URL`, `OPENAI_BASE_URL`, `GEMINI_BASE_URL` |
| Diagnose | `doctor` (`--doctor`) | Backends, optional Dyro detection, and whether `main` is newer. Does not spend quota |
| Self-update | `update` | `git pull --ff-only origin main` plus `install.sh`. Official `github.com` origin only; `main`/`master` only. Dirty / unknown / non-git fail. |
| Studio UI | `studio` | Start the local web UI. `--lan` / `--port` / `--host` / `--no-open` / `--daemon` / `--stop` / `--stop --force-stop`; `--fixture` runs the whole UI without quota in an isolated `fixture-outputs` store; `--report --days N` prints aggregate-only dogfood evidence. Closing the foreground terminal stops it. |

Nano Banana 2.1 uses `--provider gemini --model gemini-nano-banana-2.1` with an official Gemini key. Its synchronous Interactions adapter is separate from older Gemini GenerateContent models; model access and real quality remain unverified until an authorized live check.

Details and mapping tables live in `references/providers.md`. Prompt grammar lives in `references/prompts.md`. The script is the source of truth — run `--list-models` rather than inventing IDs.

## Typical calls

Generate with auto routing:

```bash
python3 scripts/local_image_gen.py "极简科技插图，无文字" --aspect-ratio 1:1 --quality high --optimize auto -o outputs/tech.png
```

Force Codex ChatGPT login (native service default):

```bash
python3 scripts/local_image_gen.py "商务封面，克制，无文字" --provider codex --aspect landscape --quality high -o outputs/cover.png
```

Force Grok Imagine 2.0:

```bash
python3 scripts/local_image_gen.py "电影感城市夜景" --provider grok --model grok-imagine-image-2.0 --aspect-ratio 16:9 --resolution 2k --quality medium --optimize auto -o outputs/city.png
```

Force Antigravity Nano Banana (`agy`):

```bash
python3 scripts/local_image_gen.py "水彩狐狸在雪林里" --provider agy --experimental-agent --model gemini-3.1-flash-image --aspect-ratio 3:4 --resolution 2k --optimize auto -o outputs/fox.png
```

Edit:

```bash
python3 scripts/local_image_gen.py "保留主体，改成干净的白板商业插图" -i draft.png --aspect-ratio 16:9 --prompt-profile edit -o outputs/edited.png
```

OpenAI inpaint (official Images API only):

```bash
python3 scripts/local_image_gen.py "只把透明区域换成干净白墙" --provider openai -i room.png --mask room-mask.png -o outputs/inpaint.png
```

Diagnose without spending quota:

```bash
python3 scripts/local_image_gen.py doctor
python3 scripts/local_image_gen.py "test" --dry-run --aspect-ratio 1:1
python3 scripts/local_image_gen.py studio
python3 scripts/local_image_gen.py studio --lan --daemon
python3 scripts/local_image_gen.py studio --stop
python3 scripts/local_image_gen.py studio --report --days 7
```

Update this install:

```bash
python3 scripts/local_image_gen.py update --dry-run
python3 scripts/local_image_gen.py update
```

## Auth the script will reuse

- Grok: `~/.grok/auth.json` from `grok login`. Refreshes via `https://auth.x.ai/oauth2/token` and writes tokens back with mode `0600`.
- Codex (experimental): `~/.codex/auth.json` from `codex auth login`. Uses an unofficial ChatGPT Codex image backend. It may break without notice; prefer `openai` + `OPENAI_API_KEY` when you need a supported path.
- Antigravity: local `agy` CLI. The script asks `agy --print` to call `generate_image`.
- Cursor: explicit `--provider cursor --experimental-agent` only; never an automatic fallback.
- API keys: `XAI_API_KEY`, `OPENAI_API_KEY`, `GEMINI_API_KEY`, `GOOGLE_API_KEY`, `NANOBANANA_API_KEY`, plus `--api-key-file` and `~/.local-image-gen.env`. Gemini routes directly to its API.
- API bases (API-key path only): official defaults are `https://api.x.ai/v1`, `https://api.openai.com/v1`, and `https://generativelanguage.googleapis.com/v1beta`. Override with `--base-url` or `XAI_BASE_URL` / `OPENAI_BASE_URL` / `GEMINI_BASE_URL`. Unofficial routers are never the default. Subscriptions keep their official endpoints and ignore a custom base.
- Dyro is optional. If the current directory is inside a Dyro workspace (`dyro.toml`) and the user did not pass `-o` / `--out-dir`, write images to `<workspace>/outputs/images`, a symlink to `~/.local-image-gen/`. Never require the `dyro` CLI.

Never print tokens or keys. If a subscription file is missing, tell the user the matching login command instead of asking for a key first.

## Success report

The script prints one JSON object. Report to the user:

- saved path(s)
- provider and whether it used `subscription` or `api_key`
- `model_requested`, `model_reported` (unknown if null), and `model_evidence`; never describe legacy `model` as verified actual identity
- actual MIME/pixels alongside requested aspect, quality and resolution
- whether reference images were used
- `prompt.original` vs `prompt.used` when they differ, and whether `--optimize` ran
- for `doctor`: build identity (revision/channel/client build) and `install.version`, `install.latest`, `install.update_available`; a checkout is not proof the installed skill has updated

## Failures

- Grok 401 → `grok login`
- Codex 401 → `codex auth login`
- Codex 403 → unofficial backend rejected the client headers, or the session is missing `ChatGPT-Account-ID`. This path is experimental.
- Antigravity missing → install `agy` or set `AGY_BIN`; no automatic Cursor fallback
- Antigravity not logged in → open `agy` and complete Google login
- Cursor missing / not logged in → `cursor-agent login`, or set `CURSOR_AGENT`
- Agent CLI finished with no image → the wrapper skipped `generate_image`; retry inside `agy` or Cursor
- No backend → run `--list-providers` and show the empty rows
- `update` refuses dirty / unknown git status / non-git / unofficial origin / non-main branch → report the error; do not `curl | bash`
