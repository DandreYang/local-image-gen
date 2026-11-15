"""Brief, search, and split Studio jobs. Does not generate images."""

from __future__ import annotations

import json
import re
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

import local_image_gen as cli  # noqa: E402
from image_contract import provider_capability  # noqa: E402
from templates import (  # noqa: E402
    TEMPLATES,
    default_styles,
    infer_aspect_from_prompt,
    pick_template,
    split_count,
    subject_constraints,
)

OFFICIAL_GROK = "https://api.x.ai/v1"
MAX_BATCH_JOBS = 24
REFERENCE_ROLES = {"auto", "identity", "style", "layout", "product"}
_NO_PEOPLE = re.compile(r"(?:不要|不需要|不画|不含|没有|不出现|禁止)(?:出现|添加|加入|画出|任何|\s)*(?:人物|人像|人脸|人(?![机工生造]))|无(?:人物|人像|人脸)|无人(?!机|驾驶)|no\s+(?:people|persons?|humans?)|without\s+(?:people|persons?|humans?)", re.I)
_PORTRAIT = re.compile(r"肖像|人像|形象照|写真|她的?(?:脸|人脸)|他的?(?:脸|人脸)|保留.{0,6}(?:人脸|面容)|portrait|same\s+(?:face|person)", re.I)
_PAGE_REQUEST = re.compile(r"(?:\d+|[一二两三四五六七八九十])\s*页|多页|分页|PDF", re.I)


def candidate_count_from_prompt(prompt: str) -> Optional[int]:
    match = re.search(r"(-?\d+(?:\.\d+)?|[零〇一二两三四五六七八九十百千万]+)\s*(?:个|张|幅)?\s*(?:候选|备选)", prompt or "")
    if not match:
        return None
    value = match.group(1)
    if re.fullmatch(r"-?\d+", value):
        return int(value)
    digits = {"零": 0, "〇": 0, "一": 1, "二": 2, "两": 2, "三": 3, "四": 4, "五": 5, "六": 6, "七": 7, "八": 8, "九": 9}
    units = {"十": 10, "百": 100, "千": 1000, "万": 10000}
    total, digit = 0, 0
    for character in value:
        if character in digits:
            digit = digits[character]
        elif character in units:
            total += (digit or 1) * units[character]
            digit = 0
        else:
            return 0  # An explicit invalid count must not turn into default samples.
    return total + digit


def _research_token() -> Optional[Dict[str, str]]:
    if cli.grok_auth_available():
        token, _auth = cli.refresh_grok_auth()
        return {"token": token, "base_url": OFFICIAL_GROK}
    loaded = cli.env_search_files(None)
    key = cli.first_env(cli.ENV_KEY_NAMES["xai"], loaded)
    if not key:
        return None
    return {"token": key, "base_url": OFFICIAL_GROK}


def _response_text(payload: Any) -> str:
    if not isinstance(payload, dict):
        return ""
    text = payload.get("output_text")
    if isinstance(text, str) and text.strip():
        return text
    chunks: List[str] = []
    output = payload.get("output")
    if isinstance(output, list):
        for item in output:
            if not isinstance(item, dict):
                continue
            for content in item.get("content") or []:
                if isinstance(content, dict) and isinstance(content.get("text"), str):
                    chunks.append(content["text"])
    if chunks:
        return "\n".join(chunks)
    choices = payload.get("choices")
    if isinstance(choices, list) and choices and isinstance(choices[0], dict):
        message = choices[0].get("message")
        if isinstance(message, dict) and isinstance(message.get("content"), str):
            return message["content"]
    return ""


def _extract_json_object(text: str) -> Optional[Dict[str, Any]]:
    blob = (text or "").strip()
    if not blob:
        return None
    match = re.search(r"\{.*\}", blob, re.S)
    if not match:
        return None
    try:
        data = json.loads(match.group(0))
    except json.JSONDecodeError:
        return None
    return data if isinstance(data, dict) else None


def user_facts(prompt: str) -> List[Dict[str, str]]:
    lines = [line.strip(" -•\t") for line in (prompt or "").splitlines() if line.strip()]
    return [{"text": line, "source": "user"} for line in lines[:12]]


def extract_headlines(prompt: str) -> Dict[str, str]:
    lines = [line.strip() for line in (prompt or "").splitlines() if line.strip()]
    found: Dict[str, str] = {}
    for index, line in enumerate(lines):
        if "主标题" in line and index + 1 < len(lines) and "主标题" not in lines[index + 1]:
            found["headline"] = re.sub(r"[*#]+", "", lines[index + 1]).strip()
        if "副标题" in line and index + 1 < len(lines) and "副标题" not in lines[index + 1]:
            found["subhead"] = re.sub(r"[*#]+", "", lines[index + 1]).strip()
    return found


def _noise_fact(text: str) -> bool:
    return any(token in text for token in ("商标", "Pantone", "潘通", "注册为颜色", "不对外公开", "1837 Blue"))


_IDENTITY_HINTS = ("创办", "创立了", "创始人", "法人", "商标持有", "品牌创始", "公司创始")
_PERSON_ROLE = re.compile(r"[\u4e00-\u9fff]{2,4}(?:女士|先生|老师|顾问|创始人|总裁|校长)")


def keep_search_fact(text: str, user: str) -> bool:
    """Drop search rows that introduce people or orgs the user did not name."""
    if not text or _noise_fact(text):
        return False
    if any(token in text for token in _IDENTITY_HINTS):
        for run in re.findall(r"[\u4e00-\u9fff]{2,4}", text):
            if run not in user:
                return False
    for match in _PERSON_ROLE.finditer(text):
        name = re.match(r"[\u4e00-\u9fff]{2,4}", match.group(0))
        if name and name.group(0) not in user:
            return False
    lead = re.match(r"^([\u4e00-\u9fff]{2,3})(?:是|为|任)", text.strip())
    if lead and lead.group(1) not in user:
        return False
    return True


REVISION_HEADER = "修改要求："
_LEGACY_CONSTRAINT = re.compile(r"^\s*Constraints:\s*(.+?)\s*$")
_NUMBERED = re.compile(r"^\s*\d+[.、)]\s*(.+?)\s*$")


def split_revision_draft(draft: str) -> Tuple[str, List[str]]:
    """Split a draft into its base text and the accumulated revision requirements.

    Understands both the numbered "修改要求：" block written by
    ``merge_revision_draft`` and legacy ``Constraints: …`` lines.
    """
    base_lines: List[str] = []
    reqs: List[str] = []
    in_block = False
    for line in (draft or "").splitlines():
        stripped = line.strip()
        legacy = _LEGACY_CONSTRAINT.match(line)
        if legacy:
            reqs.append(legacy.group(1))
            continue
        if stripped == REVISION_HEADER:
            in_block = True
            continue
        if in_block:
            numbered = _NUMBERED.match(line)
            if numbered:
                reqs.append(numbered.group(1))
            elif stripped:
                reqs.append(stripped)
            continue
        base_lines.append(line)
    base = "\n".join(base_lines).rstrip()
    deduped: List[str] = []
    for item in reqs:
        if item and item not in deduped:
            deduped.append(item)
    return base, deduped


def merge_revision_draft(draft: str, message: str) -> Tuple[str, List[str]]:
    """Rebuild the next-version draft: base text + one numbered requirement list.

    Requirements never repeat and never nest, so the Nth revision is the base
    plus N lines — not N copies of the previous draft.
    """
    base, reqs = split_revision_draft(draft)
    text = (message or "").strip()
    if text and text not in reqs:
        reqs.append(text)
    if not reqs:
        return base, []
    if not base:
        # An imported photo has no base description: the first instruction *is* the
        # picture description, later ones become the numbered requirements.
        base, listed = reqs[0], reqs[1:]
        if not listed:
            return base, reqs
        block = "\n".join(f"{index}. {item}" for index, item in enumerate(listed, start=1))
        return f"{base}\n{REVISION_HEADER}\n{block}", reqs
    block = "\n".join(f"{index}. {item}" for index, item in enumerate(reqs, start=1))
    return f"{base}\n{REVISION_HEADER}\n{block}", reqs


# Compatibility alias; values come from the same catalog as CLI and /api/models.
GPT_IMAGE_ASPECTS = {provider: tuple(provider_capability(provider).get("aspects") or ()) for provider in ("openai", "codex")}


def provider_allowed_aspects(provider: str) -> Tuple[str, ...]:
    """Aspects a Studio provider really draws; everything else falls back to the CLI list."""
    return tuple(provider_capability(str(provider or "")).get("aspects") or cli.SUPPORTED_ASPECTS)


def aspect_warning(provider: str, aspect: str) -> Optional[str]:
    """gpt-image providers only draw a few canvases; say so before confirmation."""
    allowed = GPT_IMAGE_ASPECTS.get(provider)
    if not allowed or not aspect or aspect in allowed:
        return None
    return f"{provider} 只能出 {' / '.join(allowed)}；{aspect} 会被拒绝，请在设置里换一个比例。"


def coerce_aspect(provider: str, aspect: str, source: str) -> Tuple[str, str, Optional[str]]:
    """Keep the confirmation card confirmable: an aspect the provider cannot draw is
    replaced by the provider's first supported one, and the card says so.

    A ratio the CLI does not speak (a template's 4:5, say) is first mapped to
    the nearest supported canvas, exactly as the CLI itself maps it.

    Returns (aspect, aspect_source, note). Nothing changes for providers without limits.
    """
    if aspect and aspect not in cli.SUPPORTED_ASPECTS:
        mapped = None
        try:
            mapped = cli.normalize_aspect(aspect)
        except cli.ImageGenError:
            mapped = None
        if mapped:
            aspect = mapped
    allowed = provider_allowed_aspects(provider)
    if not aspect or aspect in allowed:
        return aspect, source, None
    fallback = allowed[0]
    origin = {"template": "模板默认", "prompt": "描述里的", "default": "默认", "user": "你选的"}.get(source, "原来的")
    note = f"{provider} 只能出 {' / '.join(allowed)}；{origin} {aspect} 已改为 {fallback}。"
    return fallback, "provider", note


def is_series_request(
    prompt: str,
    template_id: str = "",
    images: Optional[List[str]] = None,
) -> bool:
    text = prompt or ""
    if candidate_count_from_prompt(text) is not None or _PAGE_REQUEST.search(text):
        return False
    explicit = any(token in text for token in ("套图", "组图", "三视图", "四视图", "正侧背"))
    if images and not explicit:
        return False
    if explicit:
        return True
    if "一套" in text and "风格" not in text:
        return True
    if template_id in {"portrait", "period", "lookbook", "reel", "snapshot", "ccd"}:
        if any(token in text for token in ("三张", "四张", "一组", "多张")) and "风格" not in text:
            return True
    return False


def _series_count(prompt: str) -> int:
    text = prompt or ""
    if any(token in text for token in ("四视图", "四张", "四幅", "4张")):
        return 4
    if any(token in text for token in ("两张", "两幅", "2张", "两视图")):
        return 2
    return 3


def parse_beats(prompt: str, template_id: str = "") -> List[str]:
    text = prompt or ""
    if any(token in text for token in ("三视图", "正面侧面", "正侧背")):
        return ["正面全身", "侧面全身", "背面全身"]
    if "四视图" in text:
        return ["正面全身", "侧面全身", "背面全身", "四分之三侧"]
    count = _series_count(text)
    if template_id == "reel":
        presets = ("开场静帧", "中段静帧", "封面静帧", "细节静帧")
        return list(presets[:count])
    presets = ("正面主图", "侧面或四分之三", "场景或全身", "细节")
    return list(presets[:count])


REFERENCE_ROLE_NOTES = {
    "identity": "只参考人物身份，保持同一张脸和气质。",
    "style": "只参考视觉风格、色彩和质感，不要求参考人物入画。",
    "layout": "只参考构图和版式，不要求参考人物入画。",
    "product": "参考产品外形与细节，不要求参考人物入画。",
    "auto": "按画面描述使用参考，不自动将参考人物带入画面。",
}
_NO_PERSON_REFERENCE = "无人物要求优先，不将参考人物带入画面。"
_PORTRAIT_REFERENCE = "肖像要求：保持参考人物同一张脸和气质。"


def reference_notes(user: str, roles: List[str]) -> List[str]:
    no_people = bool(_NO_PEOPLE.search(user))
    portrait = not no_people and ("identity" in roles or bool(_PORTRAIT.search(user)))
    notes = []
    for index, role in enumerate(roles, 1):
        description = REFERENCE_ROLE_NOTES.get(role, REFERENCE_ROLE_NOTES["auto"])
        if role == "identity" and no_people:
            description = _NO_PERSON_REFERENCE
        elif role == "auto" and portrait:
            description = _PORTRAIT_REFERENCE
        notes.append(f"参考图 {index}：{description}")
    return notes


def strip_reference_notes(draft: str) -> str:
    # Only remove exact compiler-owned sentences; user edits after them survive.
    notes = [*REFERENCE_ROLE_NOTES.values(), _NO_PERSON_REFERENCE, _PORTRAIT_REFERENCE,
             "只参考人物身份；如描述要求无人物，则不将人物带入画面。"]
    pattern = r"参考图 \d+：(?:" + "|".join(re.escape(note) for note in notes) + ")"
    return re.sub(pattern, "", draft).strip()


def build_job_prompt(
    user: str,
    template_id: str,
    style: str,
    facts: List[Dict[str, str]],
    *,
    images: Optional[List[str]] = None,
    reference_roles: Optional[List[str]] = None,
    beat: str = "",
    series_index: int = 0,
    series_total: int = 0,
) -> str:
    template = TEMPLATES[template_id]
    headlines = extract_headlines(user)
    # `facts` stays in the signature for callers, but the draft never echoes the
    # user's own lines back as "事实：" — the draft is exactly what gets sent.
    del facts
    no_people = bool(_NO_PEOPLE.search(user))
    roles = reference_roles or ["auto"] * len(images or [])
    identity = not no_people and ("identity" in roles or bool(_PORTRAIT.search(user)))
    parts = [user.strip(), f"风格：{style}。" if style and style != "主风格" else "", subject_constraints(template_id, identity=identity)]
    if beat and series_total:
        parts.append(
            f"这一张是套图第 {series_index}/{series_total}，只画「{beat}」。"
            + ("锁住同一张脸、发型和身份，不要换人。" if identity else "保持主体、配色与视觉风格一致。")
            + "不要拼图、不要四宫格。其它张会单独出，这一张只要这一个机位。"
        )
        if series_index == 1 and not images and identity:
            parts.append("这一张为后面的套图定身份。")
        if series_index > 1:
            parts.append("必须锁住上一张的脸和服装主色，只换机位或场景。" if identity else "沿用上一张的主体和视觉风格，只换构图或场景。")
    if headlines.get("headline"):
        parts.append(f'Text (verbatim) 主标题大字："{headlines["headline"]}"')
    if headlines.get("subhead"):
        parts.append(f'Text (verbatim) 副标题小字："{headlines["subhead"]}"')
    if images or (series_index > 1 and series_total):
        # The previous result will be reference 1 at execution. Show the same
        # numbering now, before the user confirms the exact sent draft.
        sent_roles = (["auto"] if series_index > 1 and series_total else []) + roles
        parts.extend(reference_notes(user, sent_roles))
    if no_people:
        parts.append("无人物：不得添加人物、人像或人脸，此要求优先于参考图。")
    return " ".join(part for part in parts if part)


def brief(
    prompt: str,
    *,
    provider: str = "auto",
    template_id: str = "",
    aspect: str = "",
    quality: str = "high",
    resolution: str = "2k",
    model: str = "",
    images: Optional[List[str]] = None,
    reference_roles: Optional[List[str]] = None,
    candidate_count: Optional[int] = None,
) -> Dict[str, Any]:
    text = (prompt or "").strip()
    if not text:
        return {"success": False, "error": "请先写一句要画什么。"}
    if _PAGE_REQUEST.search(text):
        return {"success": False, "code": "PAGE_MODE_DEFERRED", "error": "本轮暂不支持多页/PDF；请将各页内容分开创建，逐稿确认。", "jobs": []}
    roles = list(reference_roles) if isinstance(reference_roles, list) else ["auto"] * len(images or [])
    if (reference_roles is not None and not isinstance(reference_roles, list)) or len(roles) != len(images or []) or any(not isinstance(role, str) or role not in REFERENCE_ROLES for role in roles):
        return {"success": False, "error": "参考角色须与图片同序，且为 auto/identity/style/layout/product。"}
    requested_count = candidate_count if candidate_count is not None else candidate_count_from_prompt(text)
    if requested_count is not None and (isinstance(requested_count, bool) or not isinstance(requested_count, int) or not 1 <= requested_count <= MAX_BATCH_JOBS):
        return {"success": False, "error": f"候选数须为 1–{MAX_BATCH_JOBS} 的整数。"}
    chosen = pick_template(text, template_id)
    template = TEMPLATES[chosen]
    prompt_aspect = infer_aspect_from_prompt(text)
    if aspect:
        wanted_aspect, aspect_source = aspect, "user"
    elif template.get("aspect"):
        wanted_aspect, aspect_source = str(template["aspect"]), "template"
    elif prompt_aspect:
        wanted_aspect, aspect_source = prompt_aspect, "prompt"
    else:
        wanted_aspect, aspect_source = "1:1", "default"
    wanted_aspect, aspect_source, aspect_note = coerce_aspect(provider, wanted_aspect, aspect_source)
    # The confirmation card is a consent boundary. Building it must be local:
    # no web search, no text-model rewrite, and no cross-provider fallback.
    facts = user_facts(text)
    warnings: List[str] = ["确认前未调用外部文本或搜索模型"]
    if aspect_note:
        warnings.append(aspect_note)
    if chosen in {"calendar-poster", "invite"}:
        warnings.append("二维码请后贴真码。模型画出来的码不能扫。")
    if chosen == "reel":
        warnings.append("只出静帧，不会生成视频。")
    series = requested_count is None and is_series_request(text, chosen, images=images)
    jobs: List[Dict[str, Any]] = []
    if series:
        beats = parse_beats(text, chosen)
        mode = "series"
        warnings.append(
            f"套图 {len(beats)} 张，串行保持主体与风格一致，后面带上一张当参考。不会拼成一张。"
        )
        for index, beat in enumerate(beats, start=1):
            job_prompt = build_job_prompt(
                text,
                chosen,
                beat,
                facts,
                images=images,
                reference_roles=roles,
                beat=beat,
                series_index=index,
                series_total=len(beats),
            )
            jobs.append(
                {
                    "id": str(index),
                    "style": beat,
                    "beat": beat,
                    "mode": mode,
                    "aspect": wanted_aspect,
                    "profile": template["profile"],
                    "prompt": job_prompt,
                    "draft": job_prompt,
                    "user_prompt": text,
                    "provider": provider,
                    "model": model,
                    "quality": quality,
                    "resolution": resolution,
                    "images": list(images or []),
                    "reference_roles": list(roles),
                    "chain_prev": index > 1,
                }
            )
    else:
        count = 1 if requested_count is not None else split_count(text)
        if count > 1:
            styles = default_styles(count)
            mode = "variants"
            warnings.append(
                f"已拆成 {count} 张独立单图，每种风格一次，最多两路同时出。不会做拼图。"
            )
            for index, style in enumerate(styles, start=1):
                job_prompt = build_job_prompt(text, chosen, style, facts, images=images, reference_roles=roles)
                jobs.append(
                    {
                        "id": str(index),
                        "style": style,
                        "mode": mode,
                        "aspect": wanted_aspect,
                        "profile": template["profile"],
                        "prompt": job_prompt,
                        "draft": job_prompt,
                        "user_prompt": text,
                        "provider": provider,
                        "model": model,
                        "quality": quality,
                        "resolution": resolution,
                        "images": list(images or []),
                        "reference_roles": list(roles),
                    }
                )
        else:
            mode = "candidates"
            suggested = requested_count if requested_count is not None else (1 if (chosen == "edit" or images) else 2)
            job_prompt = build_job_prompt(text, chosen, "", facts, images=images, reference_roles=roles)
            for index in range(1, suggested + 1):
                jobs.append(
                    {
                        "id": str(index),
                        "style": "",
                        "mode": mode,
                        "aspect": wanted_aspect,
                        "profile": template["profile"],
                        "prompt": job_prompt,
                        "draft": job_prompt,
                        "user_prompt": text,
                        "provider": provider,
                        "model": model,
                        "quality": quality,
                        "resolution": resolution,
                        "images": list(images or []),
                        "reference_roles": list(roles),
                    }
                )
    return {
        "success": True,
        "template": chosen,
        "template_label": template["label"],
        "overlay_slot": template.get("overlay_slot"),
        "mode": mode,
        "aspect_source": aspect_source,
        "preflight": "local",
        "suggested_candidates": len(jobs),
        "candidate_count": len(jobs) if mode == "candidates" else None,
        "images": list(images or []),
        "reference_roles": list(roles),
        "searched": False,
        "search_error": None,
        "facts": facts,
        "jobs": jobs,
        "warnings": warnings,
    }
