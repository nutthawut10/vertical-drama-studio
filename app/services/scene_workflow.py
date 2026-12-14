"""Anti-hallucination engine for scenes / clips.

Pure functions (no DB) so they are easy to unit-test:
  validation -> grounding (speaker mapping) -> prompt lint -> retry loop -> fallback -> continuity check.
"""
from __future__ import annotations

import difflib
import json
import re
from typing import Any, Callable

from app.services.video_providers import VIDEO_PROVIDERS

MAX_DURATION = 30
MIN_SCENES = 1
MAX_SCENES = 12
MAX_SHOTS = 4
MAX_PROMPT_CHARS = 900
MAX_DIALOGUE_CHARS = 240
MAX_RETRIES = 2
LLM_TEMPERATURE = 0.2

PHOTO_SUFFIX = "live-action, photorealistic, cinematic lighting, natural skin texture, shot on cinema camera, vertical 9:16"
NEGATIVE_SUFFIX = "no text, no subtitles, no logos, no watermark"

_BANNED_TEXT_WORDS = re.compile(
    r"\b(subtitles?|captions?|on[- ]screen text|text overlay|overlay(?:ed)? text|title cards?|lower third|"
    r"logos?|watermarks?|brand name|typography|lettering|written text|text reading|signature)\b",
    re.I,
)
_BANNED_STYLE_WORDS = re.compile(
    r"\b(cartoons?|cartoonish|anime|manga|3d[- ]render(?:ed|ing)?|3d animation|cgi|animated|animation|"
    r"illustrations?|illustrated|pixar|disney|comic|sketch|painting|chibi|low[- ]poly|video game)\b",
    re.I,
)
_SAFE_CAPS = {
    "thai", "thailand", "bangkok", "korean", "japanese", "asian", "european", "american", "chinese",
    "character", "lock", "led", "hd", "uhd", "cctv", "tv", "pov", "ots", "ecu", "mcu", "cu", "ws",
    "a", "i", "the", "mrt", "bts", "atm", "vip", "ceo", "dslr", "imax",
}
_SPEAKER_NONE = {"", "none", "null", "n/a", "narrator", "unknown", "voiceover", "voice over", "-", "ผู้บรรยาย"}


# ---------------------------------------------------------------- grounding
def map_speaker(name: Any, known_names: list[str]) -> str | None:
    """Map LLM-provided speaker to a known series character, else None. Never invents characters."""
    raw = str(name or "").strip()
    if raw.lower() in _SPEAKER_NONE or not known_names:
        return None
    if raw in known_names:
        return raw
    lowered = {n.lower(): n for n in known_names}
    if raw.lower() in lowered:
        return lowered[raw.lower()]
    close = difflib.get_close_matches(raw, known_names, n=1, cutoff=0.6)
    if close:
        return close[0]
    close = difflib.get_close_matches(raw.lower(), list(lowered), n=1, cutoff=0.6)
    if close:
        return lowered[close[0]]
    for known in known_names:  # substring (e.g. "Khun Nida" vs "Nida")
        if known and (known.lower() in raw.lower() or raw.lower() in known.lower()) and len(raw) >= 2:
            return known
    return None


def allowed_durations(provider: str) -> tuple[int, ...]:
    spec = VIDEO_PROVIDERS.get(provider) or VIDEO_PROVIDERS["colab_wan21"]
    return tuple(d for d in spec.allowed_durations if d <= MAX_DURATION)


def snap_duration(provider: str, duration: int) -> int:
    allowed = allowed_durations(provider)
    return min(allowed, key=lambda d: (abs(d - duration), -d))


# --------------------------------------------------------------------- lint
def _strip_unknown_names(text: str, known_names: list[str]) -> str:
    known_lower = {n.lower() for n in known_names}
    known_tokens = {t.lower() for n in known_names for t in re.split(r"\s+", n) if t}

    def repl(m: re.Match) -> str:
        word = m.group(0)
        start = m.start()
        low = word.lower()
        if low in _SAFE_CAPS or low in known_lower or low in known_tokens:
            return word
        if word.isupper() or any(ch.isdigit() for ch in word):
            return word
        before = text[:start].rstrip()
        if not before or before[-1] in ".!?:;\n":  # sentence start
            return word
        return ""

    return re.sub(r"\b[A-Z][a-zA-Z]{2,}\b", repl, text)


def lint_prompt(
    prompt: str,
    *,
    appearance_lock: str = "",
    known_names: list[str] | None = None,
    visual_style: str = "",
    max_chars: int = MAX_PROMPT_CHARS,
) -> str:
    """Return a safe live-action prompt. Idempotent."""
    known_names = known_names or []
    text = str(prompt or "")
    text = re.sub(r"Character lock:.*?(?=\.\s|$)", "", text, flags=re.S | re.I)
    text = re.sub(r"\bNo text, no subtitles, no logos, no watermark\b\.?", "", text, flags=re.I)
    text = text.replace(PHOTO_SUFFIX, "")
    # drop clauses asking for on-screen text / logos
    clauses = re.split(r"(?<=[.;,])\s+|\n+", text)
    kept = [c for c in clauses if c.strip() and not _BANNED_TEXT_WORDS.search(c)]
    text = " ".join(kept)
    text = _BANNED_STYLE_WORDS.sub("", text)
    text = _strip_unknown_names(text, known_names)
    text = re.sub(r"\s+", " ", text)
    text = re.sub(r"\s+([.,;])", r"\1", text)
    text = re.sub(r"([.,;])(\s*[.,;])+", r"\1", text).strip(" ,;.")
    if not text:
        text = "vertical drama scene"
    tail_parts = []
    lock = re.sub(r"\s+", " ", str(appearance_lock or "")).strip(" .")
    lock = _BANNED_STYLE_WORDS.sub("", lock).strip()
    if lock:
        tail_parts.append(f"Character lock: {lock}")
    if visual_style.strip():
        vs = _BANNED_STYLE_WORDS.sub("", visual_style).strip(" .")
        if vs and vs.lower() not in text.lower():
            tail_parts.append(vs)
    tail_parts.append(PHOTO_SUFFIX)
    tail_parts.append(NEGATIVE_SUFFIX)
    tail = ". ".join(tail_parts)
    if len(tail) > max_chars - 40:
        tail = tail[: max(40, max_chars - 40)].rsplit(" ", 1)[0].strip(" ,;.")
    budget = max(40, max_chars - len(tail) - 2)
    if len(text) > budget:
        text = text[:budget].rsplit(" ", 1)[0].strip(" ,;.") or text[:budget]
    out = f"{text}. {tail}"
    return out[:max_chars] if len(out) > max_chars else out


# -------------------------------------------------------------- JSON utils
def extract_json(text: str) -> Any | None:
    text = str(text or "").strip()
    fence = re.search(r"```(?:json)?\s*(.*?)```", text, re.S | re.I)
    if fence:
        text = fence.group(1).strip()
    for pattern in (r"\{.*\}", r"\[.*\]"):
        m = re.search(pattern, text, re.S)
        if m:
            try:
                return json.loads(m.group(0))
            except json.JSONDecodeError:
                continue
    return None


# --------------------------------------------------------- script validation
def validate_script(data: Any, known_names: list[str]) -> tuple[list[dict], list[str]]:
    """Strict check of an episode script reply. Returns (clean_scenes, errors).

    clean scene keys: scene_order, duration_sec, camera_movement, dialogue_text, speaker_name, visual_prompt.
    duration_sec is kept as the LLM value (validated 1..30); caller snaps it to the provider.
    """
    errors: list[str] = []
    if not isinstance(data, dict):
        return [], ["reply is not a JSON object"]
    scenes = data.get("scenes")
    if not isinstance(scenes, list):
        return [], ["'scenes' must be a list"]
    if not (MIN_SCENES <= len(scenes) <= MAX_SCENES):
        errors.append(f"scene count {len(scenes)} outside {MIN_SCENES}-{MAX_SCENES}")
    if not isinstance(data.get("title", ""), str):
        errors.append("'title' must be string")
    clean: list[dict] = []
    for idx, item in enumerate(scenes[:MAX_SCENES], start=1):
        if not isinstance(item, dict):
            errors.append(f"scene {idx}: must be an object")
            continue
        dur = item.get("duration_sec", 4)
        if isinstance(dur, bool) or not isinstance(dur, (int, float)):
            errors.append(f"scene {idx}: duration_sec must be a number")
            dur = 4
        elif dur < 1 or dur > MAX_DURATION:
            errors.append(f"scene {idx}: duration_sec {dur} outside 1-{MAX_DURATION}")
            dur = max(1, min(MAX_DURATION, dur))
        elif dur > 10:
            errors.append(f"scene {idx}: duration_sec {dur} too long for one clip (max 10)")
            dur = 10
        vp = item.get("visual_prompt")
        if not isinstance(vp, str) or len(vp.strip()) < 8:
            errors.append(f"scene {idx}: visual_prompt must be a descriptive string")
            vp = ""
        dialogue = item.get("dialogue_text", "")
        if dialogue is None:
            dialogue = ""
        if not isinstance(dialogue, str):
            errors.append(f"scene {idx}: dialogue_text must be string")
            dialogue = ""
        if len(dialogue) > MAX_DIALOGUE_CHARS:
            errors.append(f"scene {idx}: dialogue_text longer than {MAX_DIALOGUE_CHARS} chars")
            dialogue = dialogue[:MAX_DIALOGUE_CHARS]
        cam = item.get("camera_movement", "static")
        cam = cam.strip()[:100] if isinstance(cam, str) and cam.strip() else "static"
        order = item.get("scene_order")
        order = int(order) if isinstance(order, (int, float)) and not isinstance(order, bool) and order >= 1 else idx
        clean.append(
            {
                "scene_order": order,
                "duration_sec": int(round(dur)),
                "camera_movement": cam,
                "dialogue_text": dialogue.strip(),
                "speaker_name": map_speaker(item.get("speaker_name"), known_names) or "",
                "visual_prompt": vp.strip(),
            }
        )
    return clean, errors


# ----------------------------------------------------- storyboard / shot plan
def _clean_str(v: Any, limit: int) -> str:
    return re.sub(r"\s+", " ", str(v or "")).strip()[:limit]


def validate_shot_plan(item: Any, scene_duration: int) -> tuple[dict | None, list[str]]:
    """Validate one scene's shot plan: {"shots":[...], "continuity":{...}}."""
    errors: list[str] = []
    if not isinstance(item, dict):
        return None, ["shot plan must be an object"]
    shots_raw = item.get("shots")
    if not isinstance(shots_raw, list) or not shots_raw:
        return None, ["'shots' must be a non-empty list"]
    if len(shots_raw) > MAX_SHOTS:
        errors.append(f"too many shots ({len(shots_raw)} > {MAX_SHOTS})")
        shots_raw = shots_raw[:MAX_SHOTS]
    shots: list[dict] = []
    for i, s in enumerate(shots_raw, start=1):
        if not isinstance(s, dict):
            errors.append(f"shot {i} must be an object")
            continue
        shot = {k: _clean_str(s.get(k), 160) for k in ("framing", "camera", "action", "emotion")}
        for k in ("framing", "camera", "action"):
            if not shot[k]:
                errors.append(f"shot {i}: '{k}' missing")
        d = s.get("duration")
        if isinstance(d, bool) or not isinstance(d, (int, float)):
            errors.append(f"shot {i}: duration must be a number")
            d = None
        elif d <= 0 or d > MAX_DURATION:
            errors.append(f"shot {i}: duration {d} outside 0-{MAX_DURATION}")
            d = None
        shot["duration"] = float(d) if d else 0.0
        shots.append(shot)
    cont_raw = item.get("continuity")
    if not isinstance(cont_raw, dict):
        errors.append("'continuity' must be an object")
        cont_raw = {}
    cont = {k: _clean_str(cont_raw.get(k), 120) for k in ("location", "time_of_day", "wardrobe", "mood")}
    for k in ("location", "wardrobe"):
        if not cont[k]:
            errors.append(f"continuity.{k} missing")
    if errors:
        return None, errors
    total = sum(s["duration"] for s in shots)
    if total <= 0 or total > scene_duration * 1.5:
        errors.append(f"shot durations sum {total:g}s does not fit scene {scene_duration}s")
        return None, errors
    scale = scene_duration / total  # normalise deterministically
    for s in shots:
        s["duration"] = round(s["duration"] * scale, 1)
    return {"shots": shots, "continuity": cont}, []


def fallback_shot_plan(scene: dict, prev_continuity: dict | None = None) -> dict:
    """Deterministic plan from scene text only (no LLM)."""
    dur = max(1, int(scene.get("duration_sec") or 4))
    has_dialogue = bool((scene.get("dialogue_text") or "").strip())
    cam = _clean_str(scene.get("camera_movement"), 100) or "static"
    prev = prev_continuity or {}
    action = _clean_str(scene.get("visual_prompt"), 160).split(". Character lock")[0] or "character performs the scene"
    if has_dialogue and dur >= 4:
        a = round(dur * 0.4, 1)
        shots = [
            {"framing": "wide establishing", "camera": cam, "action": action, "emotion": "neutral", "duration": a},
            {"framing": "medium close-up", "camera": "static", "action": "speaker delivers the line", "emotion": "tense", "duration": round(dur - a, 1)},
        ]
    else:
        shots = [{"framing": "medium shot", "camera": cam, "action": action, "emotion": "neutral", "duration": float(dur)}]
    return {
        "shots": shots,
        "continuity": {
            "location": prev.get("location") or "same location as previous scene",
            "time_of_day": prev.get("time_of_day") or "unchanged",
            "wardrobe": prev.get("wardrobe") or "same wardrobe as character lock",
            "mood": prev.get("mood") or "dramatic",
        },
    }


def _norm(s: str) -> str:
    return re.sub(r"[^\w]+", " ", (s or "").lower()).strip()


def continuity_warnings(plans: list[tuple[int, dict]], script_text: dict[int, str] | None = None) -> dict[int, list[str]]:
    """Compare consecutive plans; warn when location/wardrobe change without hint in scene text."""
    out: dict[int, list[str]] = {}
    script_text = script_text or {}
    prev: dict | None = None
    for sid, plan in plans:
        cont = (plan or {}).get("continuity") or {}
        warns: list[str] = []
        if prev:
            text = _norm(script_text.get(sid, ""))
            for key, label in (("location", "สถานที่"), ("wardrobe", "ชุด")):
                a, b = _norm(prev.get(key, "")), _norm(cont.get(key, ""))
                if a and b and a != b and difflib.SequenceMatcher(None, a, b).ratio() < 0.6:
                    if not any(w in text for w in b.split() if len(w) > 3):
                        warns.append(f"{label}เปลี่ยนจาก '{prev.get(key)}' เป็น '{cont.get(key)}' โดยบทไม่ระบุ")
        if warns:
            out[sid] = warns
        prev = cont or prev
    return out


# ------------------------------------------------------------- LLM plumbing
ChatFn = Callable[[list[dict]], str]


def gateway_chat_fn(
    api_key: str,
    origin: str = "https://ai.nutthawut.dev",
    timeout: int = 60,
    model: str = "",
) -> ChatFn:
    import httpx

    candidates: list[str] = []
    for m in (model.strip(), "gemini-3-flash-preview", "gemini-2.5-flash", "auto"):
        if m and m not in candidates:
            candidates.append(m)

    def chat(messages: list[dict]) -> str:
        for model_name in candidates:
            try:
                resp = httpx.post(
                    f"{origin.rstrip('/')}/v1/chat/completions",
                    headers={"Authorization": f"Bearer {api_key.strip()}", "Content-Type": "application/json"},
                    json={"model": model_name, "messages": messages, "temperature": LLM_TEMPERATURE},
                    timeout=timeout,
                )
                if resp.status_code != 200:
                    continue
                return str(resp.json()["choices"][0]["message"]["content"])
            except (httpx.HTTPError, KeyError, IndexError, ValueError, TypeError):
                continue
        return ""

    return chat


def call_with_retries(
    chat: ChatFn,
    messages: list[dict],
    check: Callable[[Any], tuple[Any, list[str]]],
    retries: int = MAX_RETRIES,
) -> tuple[Any | None, list[str]]:
    """Call LLM, validate with check(data)->(result, errors); on errors feed them back (max `retries` times)."""
    msgs = list(messages)
    last_errors: list[str] = []
    for attempt in range(retries + 1):
        reply = chat(msgs)
        data = extract_json(reply)
        if data is None:
            last_errors = ["reply was not valid JSON"]
        else:
            result, errs = check(data)
            if not errs:
                return result, []
            last_errors = errs
        msgs = list(messages) + [
            {"role": "assistant", "content": str(reply)[:3000]},
            {
                "role": "user",
                "content": "ผลลัพธ์ไม่ผ่านการตรวจ แก้ให้ถูกและตอบเป็น JSON เท่านั้น ข้อผิดพลาด: " + "; ".join(last_errors[:8]),
            },
        ]
    return None, last_errors


def build_storyboard_messages(
    scenes: list[dict],
    characters: list[dict],
    previous_recap: str = "",
    visual_style: str = "",
) -> list[dict]:
    bible = [{"name": c["name"], "look": c.get("appearance_prompt", "")} for c in characters]
    payload = [
        {
            "scene_order": s["scene_order"],
            "duration_sec": s["duration_sec"],
            "speaker": s.get("speaker_name") or None,
            "dialogue": s.get("dialogue_text") or "",
            "visual": (s.get("visual_prompt") or "")[:400],
        }
        for s in scenes
    ]
    system = (
        "คุณเป็น storyboard artist ของซีรีส์แนวตั้ง live-action สมจริง ตอบเป็น JSON เท่านั้น ห้าม markdown. "
        "ห้ามสร้างตัวละครใหม่ ใช้เฉพาะตัวละครในรายการ ห้ามขอข้อความ/คำบรรยาย/โลโก้บนภาพ ห้ามสไตล์การ์ตูน/อนิเมะ/3D."
    )
    user = (
        'schema: {"scenes":[{"scene_order":int,"shots":[{"framing":str,"camera":str,"action":str,"emotion":str,"duration":number}],'
        '"continuity":{"location":str,"time_of_day":str,"wardrobe":str,"mood":str}}]}\n'
        f"กฎ: 1-{MAX_SHOTS} shots ต่อฉาก ผลรวม duration ของ shots = duration_sec ของฉาก; "
        "location/wardrobe ต้องคงเดิมจากฉากก่อนหน้า เว้นแต่บทระบุให้เปลี่ยน; ตอบ English สำหรับ framing/camera/action/emotion.\n"
        f"Character bible: {json.dumps(bible, ensure_ascii=False)}\n"
        f"สรุปตอนก่อนหน้า: {previous_recap or '(ไม่มี)'}\n"
        f"สไตล์: {visual_style or 'live-action cinematic'}\n"
        f"ฉาก: {json.dumps(payload, ensure_ascii=False)}"
    )
    return [{"role": "system", "content": system}, {"role": "user", "content": user}]


def generate_storyboard(
    scenes: list[dict],
    characters: list[dict],
    *,
    chat: ChatFn | None,
    previous_recap: str = "",
    visual_style: str = "",
) -> dict[int, dict]:
    """scenes: dicts with id, scene_order, duration_sec, dialogue_text, speaker_name, visual_prompt, camera_movement.

    Returns {scene_id: {"plan": dict, "source": "llm"|"fallback", "warnings": [str]}}.
    Every scene always gets a validated plan (fallback if LLM fails).
    """
    by_order = {s["scene_order"]: s for s in scenes}
    ok_plans: dict[int, dict] = {}
    errors_all: list[str] = []

    def check(data: Any) -> tuple[dict[int, dict], list[str]]:
        if not isinstance(data, dict) or not isinstance(data.get("scenes"), list):
            return {}, ["'scenes' list missing"]
        good: dict[int, dict] = {}
        errs: list[str] = []
        for item in data["scenes"]:
            order = item.get("scene_order") if isinstance(item, dict) else None
            if order not in by_order:
                errs.append(f"unknown scene_order {order}")
                continue
            plan, e = validate_shot_plan(item, int(by_order[order]["duration_sec"]))
            if plan is None:
                errs.extend(f"scene {order}: {x}" for x in e)
            else:
                good[order] = plan
        missing = [o for o in by_order if o not in good]
        if missing:
            errs.append(f"missing valid plans for scenes {missing}")
        ok_plans.update(good)  # keep partial successes
        return good, errs

    if chat is not None and scenes:
        _, errors_all = call_with_retries(chat, build_storyboard_messages(scenes, characters, previous_recap, visual_style), check)
    result: dict[int, dict] = {}
    prev_cont: dict | None = None
    for s in sorted(scenes, key=lambda x: x["scene_order"]):
        plan = ok_plans.get(s["scene_order"])
        if plan is not None:
            result[s["id"]] = {"plan": plan, "source": "llm", "warnings": []}
        else:
            plan = fallback_shot_plan(s, prev_cont)
            result[s["id"]] = {"plan": plan, "source": "fallback", "warnings": []}
        prev_cont = plan["continuity"]
    ordered = [(s["id"], result[s["id"]]["plan"]) for s in sorted(scenes, key=lambda x: x["scene_order"])]
    texts = {s["id"]: f"{s.get('dialogue_text') or ''} {s.get('visual_prompt') or ''}" for s in scenes}
    for sid, warns in continuity_warnings(ordered, texts).items():
        result[sid]["warnings"] = warns
    return result


def format_qa_notes(source: str, warnings: list[str]) -> str:
    parts = []
    if source == "fallback":
        parts.append("storyboard: ใช้แผนสำรอง (LLM ไม่ผ่านการตรวจ)")
    parts.extend(warnings)
    return "; ".join(parts)[:500]
