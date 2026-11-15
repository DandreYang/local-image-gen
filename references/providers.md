# Provider catalog

The executable source of truth is `scripts/local_image_gen.py --list-models`. This page is the agent-facing summary.

## Backends

| `--provider` | Default model | Subscription | API key fallback |
| --- | --- | --- | --- |
| `grok` | `grok-imagine-image-2.0` | `~/.grok/auth.json` | `XAI_API_KEY` → official `https://api.x.ai/v1` or `XAI_BASE_URL` |
| `codex` | `codex-native-default` (Images 2.6 family) | `~/.codex/auth.json` (experimental unofficial ChatGPT backend) | none (use `openai` + `OPENAI_API_KEY` for the supported Images API) |
| `agy` / `antigravity` | `gemini-3.1-flash-image` | local `agy` CLI | none (explicit; no silent fallback) |
| `cursor` | `gemini-3-pro-image` | local `cursor-agent` | none |
| `gemini` | `gemini-3.1-flash-image` | none (official API only) | `GEMINI_API_KEY` / `GOOGLE_API_KEY` / `NANOBANANA_API_KEY` → official Gemini API or `GEMINI_BASE_URL` |
| `openai` | `gpt-image-2` | — | `OPENAI_API_KEY` → official `https://api.openai.com/v1` or `OPENAI_BASE_URL` |
| `xai` | `grok-imagine-image-2.0` | — | `XAI_API_KEY` → official `https://api.x.ai/v1` or `XAI_BASE_URL` |

Gemini CLI personal OAuth is not used. Antigravity/Cursor are explicit experimental workers requiring `--experimental-agent`. They are excluded from auto routing and do not silently fall back to one another. Studio keeps them disabled.

`auto` without a named model prefers Codex native `codex-native-default`, then Grok, Gemini, xAI and OpenAI as available. The current harness does not override this product default. An explicit provider or model family takes precedence; a failed generation is never silently retried on another route. A named Nano Banana model uses the official Gemini API. See `contracts/image-capabilities.v1.json` for the shared provider/model limits and verification status; a declared capability is not evidence a real image was generated this run.

## Codex native default: 2026-11-15

OpenAI [announced Images 2.6 in Codex on November 4](https://openai.com/index/introducing-images-2-6/). This product follows that native service through `codex-native-default`, displayed as “GPT Image 2.6（Codex 原生默认）”. This selector is a provider-default intent, not a public API model ID or a verified Sunburst/Flare checkpoint.

| Layer | Meaning |
| --- | --- |
| User selection | `codex-native-default`; aliases `codex-image`, `gpt-image`, `gpt-image-2.6` |
| Product family | official Images 2.6 release; `image_family_evidence=official_announcement` |
| Transport | fixed OAuth `https://chatgpt.com/backend-api/codex/images/generations` or `/images/edits`, synchronous JSON |
| Compatibility wire model | `gpt-image-2`, exactly as the official Codex 0.169.0 native client sends; not actual-checkpoint evidence |
| Actual image model | unknown unless explicitly reported; `generation_id`, controller model, wire slug and product family do not fill it |

Native generation/edit requests use `model`, `prompt`, `background`, `quality`, `size`; edits use inline `images[].image_url`. `auto` quality stays auto. No text controller, SSE parser, polling, `n`, PNG-specific `output_format` or `response_format` is added. OAuth tokens stay on the fixed subscription host, redirects are disabled, and API base overrides do not redirect this transport. Reference inputs are bounded (five in CLI, four including series context in Studio, cumulative decoded 40 MiB); JSON, base64, actual container/MIME/pixels and single-output limits are checked before atomic save. Remote-only output URLs are rejected, not fetched. Official sources: [native tool and wire model](https://github.com/openai/codex/blob/rust-v0.169.0/codex-rs/ext/image-generation/src/tool.rs#L68), [request/response structures](https://github.com/openai/codex/blob/rust-v0.169.0/codex-rs/codex-api/src/images.rs#L7), [native endpoints](https://github.com/openai/codex/blob/rust-v0.169.0/codex-rs/codex-api/src/endpoint/images.rs#L62).

Explicit `--provider codex --model gpt-image-2` retains the legacy Responses compatibility route; it is not renamed to pretend that it pins 2.6. Native failure never falls back to that route or an API-key provider. To request an exact public model, use `--provider openai --model gpt-image-2.6-sunburst` or `gpt-image-2.6-flare`. The public API path remains separate. No new live subscription calls were made for this migration; `real_generation_verified=false` remains accurate.

## API bases (non-subscription)

API-key calls default to the official host. Custom proxies are explicit only.

| Provider | Official default | Custom override |
| --- | --- | --- |
| `openai` | `https://api.openai.com/v1` | `OPENAI_BASE_URL`, `OPENAI_API_BASE`, `--base-url` |
| `xai` / Grok API key | `https://api.x.ai/v1` | `XAI_BASE_URL`, `XAI_API_BASE`, `--base-url` |
| Gemini API key | `https://generativelanguage.googleapis.com/v1beta` | `GEMINI_BASE_URL`, `GEMINI_API_BASE`, `--base-url` |

Grok subscription, Antigravity, and Cursor stay on official login/CLI paths. A custom base never hijacks a local login.

The `codex` provider remains experimental: it reuses a local `codex auth login` session against the internal ChatGPT Codex backend. The default native request shape follows official Codex 0.169.0 source, which is distinct from a supported public API contract. Its actual account access and checkpoint remain unverified. Explicit legacy `--model gpt-image-2` still uses a separate Responses controller (`CODEX_RESPONSE_MODEL`, default `gpt-5.6-terra`); that controller is not part of native image generation. For exact public API model selection, use `openai` and `OPENAI_API_KEY`.

## Model aliases

| User says | `--model` |
| --- | --- |
| grok imagine / imagine 2 / 默认 Grok 生图 | `grok-imagine-image-2.0` |
| grok imagine quality / pro | retired; choose `grok-imagine-image-2.0` and quality explicitly |
| grok imagine 1 / 更快更便宜 | `grok-imagine-image` |
| Codex 原生默认 / gpt-image / gpt-image-2.6 | `codex-native-default` (provider-selected family, not an API ID) |
| explicit gpt-image-2 | `gpt-image-2` (legacy Responses compatibility on Codex; exact public API on OpenAI) |
| nano banana 2 / 默认 Antigravity 生图 | `gemini-3.1-flash-image` |
| nano banana pro | `gemini-3-pro-image` |
| nano banana v1 | `gemini-2.5-flash-image` (old preview name remains an alias) |
| nano banana lite | `gemini-3.1-flash-lite-image` |

## Model refresh: 2026-11-15

The shared catalog distinguishes active routes, retired IDs and pending adapters. `--list-models` includes lifecycle reasons; Studio offers active, implemented routes only. `gpt-image-*` names a family, not a literal model ID or a promise that every family member works through Codex.

- Codex now defaults to the standalone native Images transport described below. The official Images 2.6 rollout covers Codex; exact subscription checkpoint/variant remains unreported. Explicit `gpt-image-2` retains the legacy Responses adapter; only that route uses the separate `CODEX_RESPONSE_MODEL` controller.
- Official OpenAI Images API models now include `gpt-image-2.6-sunburst`, `gpt-image-2.6-flare`, the 2.5 Sunburst/Flare variants and dated snapshots, `gpt-image-2` and its snapshot, `gpt-image-1.5`, `gpt-image-1-mini`, and `chatgpt-image-latest`. New IDs use `--provider openai`, including under automatic family routing. `chatgpt-image-latest` is a moving alias and cannot pin an underlying version. This implementation exposes only its existing raster workflow and `low`/`medium`/`high`/`auto` quality subset; SVG, GIF, complexity and `xhigh`/`max` are not exposed. [Official API model list](https://developers.openai.com/api/reference/resources/images/methods/generate).
- `gpt-image-1` shut down on October 23; requests are rejected locally. The xAI quality/pro aliases refer to a retired slug since November 2; xAI redirects it to 2.0 at low quality. Local requests reject that old slug so a user can choose the replacement explicitly. Grok 1.0 remains listed. [xAI migration](https://docs.x.ai/developers/migration/imagine-image-quality-nov-2).
- Google GA names are canonical; old preview spellings remain compatibility aliases. Lite stays at 1K. `gemini-nano-banana-2.1` uses the synchronous Interactions adapter (`nano-banana-2.1` alias) on the official Gemini route. It is available in Studio when that route has an API key. Older Gemini models keep GenerateContent. This adapter sends a single image request with 1K/2K/4K, up to 14 reference images within the cumulative 40 MiB input budget, and the seven existing UI ratios supported by the model; other documented ratios are not exposed. The CLI adapter accepts up to 14 references. Studio keeps its current four-reference local limit in both the UI and confirmation API, including the previous series image. [Google image guide](https://aistudio.google.com/docs/image-generation).
- Cursor's installed native image tool schema has no model parameter. Its `--model` selector and the Grok/agy chat selectors identify controllers, not proven image model identities. Experimental agent providers remain excluded from automatic routing and Studio.

Documentation and request tests do not prove account access, actual output quality or the returned model identity. No live generation was performed for this refresh; unreported actual model IDs stay unknown.

## Nano Banana 2.1 adapter: 2026-11-15

The new adapter sends `POST /interactions` to the selected Gemini API base, with `Api-Revision: 2026-05-20` and the existing `x-goog-api-key` header. References are inline inputs. `response_format` requests one inline image; `store`, `background` and `stream` are false. Local parent/reference tracking continues to resend the chosen reference files, without a server-side conversation ID. The default remains Codex native image generation, independent of this Gemini adapter.

Only a completed Interaction's final `model_output` image is accepted. Thought images, text-only or incomplete results, remote-only URIs, multiple final images and malformed image data cause an explicit failure; the adapter does not fetch remote image URIs, retry, poll or switch providers. No tools, grounding or search are enabled. It records a reported image-model ID only when the response supplies one; otherwise actual identity stays unknown. Successful output MIME and pixel facts come from saved bytes. Resource/header/container checks are bounded validation, not a substitute for live visual quality review.

Studio normalizes quality to the selected model's visible choices: a model with no native quality tiers sends `auto`. The UI preserves an explicit default resolution as well as supported sizes; CLI `--quality high` keeps its documented size convenience mapping.

The implementation and mocked request/result tests do not verify account entitlement, actual provider behavior or visual quality. No new real image calls were made to implement this adapter. [Request and result schema](https://aistudio.google.com/api-reference/interactions-api/create-interaction), [storage behavior](https://aistudio.google.com/docs/interactions-overview#data-storage-retention).

## Parameter mapping

### Aspect

`square` → `1:1`, `landscape` → `16:9`, `portrait` → `9:16`.

| Backend | How aspect is sent |
| --- | --- |
| Grok Imagine | `aspect_ratio` |
| Codex | only three tool sizes: `1:1`→`1024x1024`, landscape→`1536x1024`, portrait→`1024x1536` |
| Antigravity | `generate_image.aspect_ratio`; resolution is asked in the worker prompt |
| Gemini API key | `generationConfig.imageConfig.aspectRatio` + `imageSize` |
| OpenAI Images | `size` as `WIDTHxHEIGHT` or `auto` |

### Quality and resolution

| User flag | Grok Imagine 2.0 | Codex / OpenAI Images | Antigravity / Gemini |
| --- | --- | --- | --- |
| `--quality low` | `quality=low` | `low` | `1K` |
| `--quality medium` / `auto` | `quality=medium` | `medium` / `auto` | `1K` |
| `--quality high` | `quality=medium` and `resolution=2k` if omitted | `high` | `2K` |
| `--resolution 1k` | `1k` | ignored | `1K` |
| `--resolution 2k` | `2k` | ignored | `2K` |
| `--resolution 4k` | error | error | `4K` |

`--quality high` is not a Grok Imagine enum. The script upgrades omitted resolution to `2k` and keeps Grok's maximum quality (`medium` on 2.0).

## Prompt compiler

See [`prompts.md`](prompts.md). `--optimize` talks to official text endpoints only (Grok chat, OpenAI chat, Gemini `generateContent`). It never launches `agy`, `cursor-agent`, or Codex.

`local-image-gen doctor` reports backends and whether this checkout is behind `main` (compares on-disk `__version__` to official GitHub raw). `local-image-gen update` runs `git pull --ff-only origin main` and then `install.sh`, only when `origin` is `github.com/DandreYang/local-image-gen` and HEAD is `main`/`master`. Dirty, unknown-dirty, and non-git trees refuse. Neither command is attached to a generate job. `--doctor` is an alias. `local-image-gen studio` starts the local web UI (`--lan` / `--daemon` / `--stop`); `studio --report --days N` reads local batch receipts and emits aggregate-only dogfood metrics. Neither mode is attached to a generate job.

| Image family | Preferred text backend | Default text model |
| --- | --- | --- |
| Imagine (`grok`, `xai`) | Grok login or `XAI_API_KEY` | `grok-4.6` |
| gpt-image-2 (`openai`) | `OPENAI_API_KEY` | `gpt-5.6-terra` |
| Nano Banana (`agy`, `cursor`, `gemini`) | `GEMINI_API_KEY` | `gemini-2.5-flash` |

`--provider codex` skips `--optimize`. Override models with `--optimize-model` or `LOCAL_IMAGE_GEN_OPTIMIZE_MODEL_*`.

Grok 4.6 chat defaults to high reasoning. The compiler sends `reasoning_effort=low` so a family rewrite does not stall. Fallback backends use that vendor's text model, not the image-family id. If the preferred text backend times out or a Grok login refresh fails, `--optimize auto` tries the next official text backend and then keeps the original prompt. `--optimize on` fails the job after every backend was attempted. Gemini keys go in `x-goog-api-key`, never in a logged URL.

## Edits and masks

| Backend | Reference images | Mask / inpaint |
| --- | --- | --- |
| Grok Imagine | at most 3 in this adapter; provider maximum not live-verified | not supported |
| Official OpenAI Images | multipart `image` files | `--mask` PNG, transparent = edit |
| Codex | `input_image` on the Responses request | not supported |
| Antigravity / Cursor / Gemini | passed as reference paths or inline parts | not supported |

## Login repair

| Backend | Repair |
| --- | --- |
| Grok | `grok login` |
| Codex (experimental) | `codex auth login`. If this backend fails, use `--provider openai` |
| Antigravity | install `agy`, then open `agy` and complete Google login. Override the binary with `AGY_BIN` |
| Cursor | `cursor-agent login`. Override the binary with `CURSOR_AGENT` |
| API key | export the matching env var or pass `--api-key-file` |

Optional dotenv files, first match wins after process env: `--api-key-file`, `./.env`, `~/.local-image-gen.env`, `~/.config/local-image-gen.env`.

## Identity and local processing

Receipts separate `model_requested`, `model_reported`, and `model_evidence`. No response evidence means `model_reported=null`; legacy `model` is requested metadata. `doctor` includes source revision/channel and bundled client identity. For native image registration and exact local exports without model calls, see [local artifacts](../docs/local-artifacts.md).
