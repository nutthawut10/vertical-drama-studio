from __future__ import annotations

import base64
import hashlib
import io
import json
import math
import shutil
import threading
import time
from collections.abc import Callable
from pathlib import Path
from urllib.parse import urlparse

import httpx

from app.services import cancel_registry
from app.services.cancel_registry import JobCancelled
from app.services.ffmpeg_composer import (
    extract_last_frame,
    image_luma_stats,
    stitch_shots_crossfade,
    target_dimensions,
    upscale_and_match,
)

GATEWAY_ORIGIN = "https://ai.nutthawut.dev"

_GW_HTTP_LOCK = threading.Lock()
_GW_HTTP_CLIENT: httpx.Client | None = None


def _gw_http() -> httpx.Client:
    """Shared keep-alive HTTP client to eliminate repeated TLS handshakes across video polls & downloads."""
    global _GW_HTTP_CLIENT
    with _GW_HTTP_LOCK:
        if _GW_HTTP_CLIENT is None or _GW_HTTP_CLIENT.is_closed:
            _GW_HTTP_CLIENT = httpx.Client(
                limits=httpx.Limits(max_keepalive_connections=16, max_connections=32, keepalive_expiry=60.0),
                follow_redirects=True,
            )
        return _GW_HTTP_CLIENT

QUALITY_SETTINGS: dict[str, dict[str, float | int | bool]] = {
    "fast": {"steps": 20, "guidance_scale": 5.0, "i2v_guidance_scale": 2.9, "max_shot_sec": 2.8, "hd": False},
    "production": {"steps": 28, "guidance_scale": 5.5, "i2v_guidance_scale": 3.0, "max_shot_sec": 3.0, "hd": False},
    "ss_cinema": {"steps": 32, "guidance_scale": 5.5, "i2v_guidance_scale": 3.0, "max_shot_sec": 3.0, "hd": False},
    "a100_cinema": {"steps": 14, "guidance_scale": 5.0, "i2v_guidance_scale": 5.0, "max_shot_sec": 3.5, "hd": True},
    "rtx4090_48gb_cinema": {"steps": 14, "guidance_scale": 5.0, "i2v_guidance_scale": 5.0, "max_shot_sec": 4.0, "hd": True},
    "tela_h3_ref2va": {"steps": 12, "guidance_scale": 5.0, "i2v_guidance_scale": 5.0, "max_shot_sec": 3.5, "hd": True},
    "tela_h3_fl2va": {"steps": 12, "guidance_scale": 5.0, "i2v_guidance_scale": 5.0, "max_shot_sec": 3.5, "hd": True},
}

QUALITY_STEPS: dict[str, int] = {k: int(v["steps"]) for k, v in QUALITY_SETTINGS.items()}

NEGATIVE_PROMPT_DEFAULT = (
    "cartoon, anime, 3d render, cgi, illustration, painting, plastic skin, wax figure, "
    "beauty filter, airbrushed skin, overly smooth skin, glossy cgi, "
    "doll face, uncanny valley, deformed face, distorted anatomy, extra fingers, extra limbs, "
    "mutated hands, disembodied hand, extra arm, floating prop, crossed eyes, blurry, low resolution, "
    "compression artifacts, flicker, frozen still frame, static photograph, sideways, rotated, "
    "upside down, tilted horizon, morphing mouth, blurred jaw, watermark, text overlay, subtitles, "
    "caption, logo, oversaturated, neon glitch"
)

_SHOT_ANGLES = (
    "upright level-horizon vertical 9:16 medium establishing shot showing full upper-body posture, wardrobe, and environment set, neutral closed resting lips, steady framing, subtle organic handheld micro-movement",
    "upright level-horizon vertical 9:16 intimate close-up on face and expressive eyes, authentic micro-expression and breathing, neutral closed resting lips (clean canvas for lip-sync), no exaggerated mouth opening",
    "upright level-horizon vertical 9:16 reaction beat or dramatic prop and hands insert with subtle push-in, neutral resting expression, identical lighting and setting",
    "upright level-horizon vertical 9:16 reverse-beat listening reaction, natural blinking and quiet breathing, neutral closed resting lips, steady close-medium framing, identical environment",
    "upright level-horizon vertical 9:16 poised dramatic close-up finish, gentle micro push-in on expressive eyes, neutral closed resting lips, identical lighting and background",
)

_GLAM_SHOT_ANGLES = (
    "upright level-horizon vertical 9:16 medium establishing luxury shot showing sculpted silhouette, tailored wardrobe, and warm golden-hour marble and teakwood interior, neutral closed resting lips, smooth steadicam follow",
    "upright level-horizon vertical 9:16 soft-focus beauty close-up on face and luminous eyes, glass-skin catchlight, neutral closed resting lips (clean canvas for lip-sync), soft creamy 85mm f/1.4 bokeh",
    "upright level-horizon vertical 9:16 dramatic reaction or luxury prop/hands insert with slow push-in, poised breath, warm amber highlight glow, neutral resting expression, identical luxury interior",
    "upright level-horizon vertical 9:16 elegant upper-body high-fashion stance, subtle shoulder angle and refined gesture, neutral closed resting lips, identical luxury interior, smooth gentle glide",
    "upright level-horizon vertical 9:16 poised dramatic hold finish, slow graceful micro push-in on luminous expressive eyes, neutral closed resting lips, identical warm golden-hour lighting and background",
)


def derive_seed(prompt: str, appearance_notes: str = "", seed_key: str = "") -> int:
    """สร้าง deterministic seed ต่อฉาก เพื่อให้ทุก shot ในฉากเดียวกันมีโทนและแสงต่อเนื่อง."""
    raw = f"{seed_key}|{appearance_notes[:200]}|{prompt[:400]}"
    digest = hashlib.sha256(raw.encode("utf-8", errors="ignore")).digest()
    return int.from_bytes(digest[:4], "big") & 0x7FFFFFFF


def snap_wan_frames(duration_sec: float, fps: int = 16) -> int:
    """แปลงความยาว (วินาที) เป็น num_frames ของ Wan2.1 (17–81, snap 4k+1)."""
    raw = max(17, min(int(round(max(1.0, float(duration_sec or 4.0)) * fps)) + 1, 81))
    snapped = ((raw - 1) // 4) * 4 + 1
    return max(17, min(snapped, 81))


def split_scene_durations(total_sec: float, max_shot_sec: float = 3.5) -> list[float]:
    """แบ่งฉากยาว (สูงสุด 30 วิ) เป็นหลาย shot ย่อยที่แต่ละ shot ไม่เกิน max_shot_sec (2.5–3.5s coherence window)."""
    total = max(2.0, min(float(total_sec or 3.2), 30.0))
    cap = max(1.5, float(max_shot_sec or 3.5))
    if total <= cap:
        return [round(total, 2)]
    count = int(math.ceil(total / cap))
    per_shot = round(total / count, 2)
    return [per_shot for _ in range(count)]


_DARK_SCENE_HINTS = (
    "night", "midnight", "dark", "darkness", "dungeon", "crypt", "cave", "abyss",
    "catacomb", "storm", "stormy", "rain", "rainy", "thunder", "lightning",
    "rooftop rain", "moonlight", "moonlit", "candlelight", "torchlight", "torch",
    "neon", "noir", "shadowy", "shadows", "alley", "blood moon", "underworld",
    "haunted", "foggy night", "misty night", "dusk", "twilight", "obsidian",
    "mana", "ruins", "lair", "throne room",
    "กลางคืน", "ยามค่ำ", "มืด", "ดันเจี้ยน", "ถ้ำ", "พายุ", "ฝนตก", "ฟ้าผ่า",
    "ดาดฟ้า", "แสงจันทร์", "แสงเทียน", "นีออน", "เงามืด", "ตรอกมืด",
)

_LUXURY_GLAM_HINTS = (
    "luxury glam",
    "glam",
    "c-drama",
    "k-drama",
    "ไฮแฟชั่น",
    "เซ็กซี่หรู",
    "champagne satin",
    "cocktail dress",
    "3-piece",
    "golden-hour luxury",
)

_LAKORN_NATURAL_LOOK = (
    "Raw candid 35mm live-action film still, natural unpolished daylight, "
    "authentic imperfect human skin pores and subtle texture, gentle organic handheld camera micro-movement, "
    "natural wardrobe, zero beauty filter, zero plastic skin."
)

_DARK_CINEMA_LOOK = (
    "Raw candid 35mm live-action night drama, motivated practical low-key rim lighting with clean natural shadows, "
    "authentic imperfect human skin pores and subtle texture, gentle organic handheld camera micro-movement, "
    "zero beauty filter, zero plastic skin."
)

_LUXURY_GLAM_LOOK = (
    "High-fashion C-Drama / K-Drama luxury live-action cinema, warm golden-hour teakwood and marble "
    "luxury villa and hotel interior lighting, luminous glass-skin East/Southeast Asian idol-actor beauty, "
    "sculpted jawline, glossy hair, high-fashion luxury wardrobe, soft creamy 85mm f/1.4 bokeh, "
    "subtle warm amber highlight glow, upright vertical 9:16, zero plastic skin."
)

_DARK_LUXURY_GLAM_LOOK = (
    "High-fashion C-Drama / K-Drama luxury night drama cinema, motivated practical low-key warm amber rim lighting "
    "with clean natural shadows, luminous glass-skin East/Southeast Asian idol-actor beauty, sculpted jawline, "
    "glossy hair, high-fashion luxury wardrobe, soft creamy 85mm f/1.4 bokeh, upright vertical 9:16, zero plastic skin."
)

_AI_GLOSS_TERMS = (
    "cinematic masterpiece",
    "volumetric rays",
    "volumetric light",
    "ethereal glow",
    "glamorous",
    "glowing",
    "airbrushed",
    "hyper-polished",
)


def is_luxury_glam_scene(*texts: str) -> bool:
    """Return True when the series style, character wardrobe, or scene prompt calls for Luxury Glam Allure."""
    hay = " ".join(str(t or "") for t in texts).lower()
    if not hay.strip():
        return False
    return any(tok in hay for tok in _LUXURY_GLAM_HINTS)


def strip_ai_gloss(text: str, *, dark_scene: bool = False, glam_scene: bool = False) -> str:
    """Remove glossy AI-looking buzzwords from normal daylight/interior prompts while preserving intentional Luxury Glam phrasing."""
    out = str(text or "")
    if not out.strip():
        return ""
    import re as _re

    if glam_scene:
        terms = ("cinematic masterpiece", "airbrushed", "hyper-polished")
    elif dark_scene:
        terms = ("cinematic masterpiece", "glamorous", "airbrushed", "hyper-polished")
    else:
        terms = _AI_GLOSS_TERMS
    for term in terms:
        out = _re.sub(rf"\b{_re.escape(term)}\b,?\s*", "", out, flags=_re.IGNORECASE)
    return _re.sub(r"\s{2,}", " ", out).strip(" ,")


def is_dark_cinematic_scene(*texts: str) -> bool:
    """Return True when the scene/location explicitly calls for dark, night, stormy, or dungeon lighting."""
    hay = " ".join(str(t or "") for t in texts).lower()
    if not hay.strip():
        return False
    return any(tok in hay for tok in _DARK_SCENE_HINTS)


def build_cinematic_video_prompt(
    visual_prompt: str,
    *,
    appearance_notes: str = "",
    dialogue_context: str = "",
    location_context: str = "",
    shot_hint: str = "",
    is_i2v: bool = False,
    visual_style: str = "",
) -> str:
    """Build a deterministic Thai TV lakorn / Luxury Glam / dark-cinema photorealistic video prompt."""
    parts = [(visual_prompt or "").strip()]
    loc_clean = (location_context or "").strip()
    dlg_clean = (dialogue_context or "").strip()
    app_clean = (appearance_notes or "").strip()
    if loc_clean and loc_clean.lower()[:32] not in (visual_prompt or "").lower():
        parts.append(f"Mandatory setting & environment lock: {loc_clean}")
    if dlg_clean:
        parts.append(f"Actor emotional performance & physical action matching spoken line: {dlg_clean[:260]}")
    if app_clean:
        parts.append(f"Character appearance lock: {app_clean}")
    if shot_hint:
        parts.append(f"Camera & shot direction: {shot_hint}")
    parts.append("Upright vertical 9:16 portrait orientation with level horizon; never rotate sideways or upside down, never invent extra hands or unrelated objects")
    deterministic_full = " | ".join(p for p in parts if p)
    dark_scene = is_dark_cinematic_scene(visual_prompt, location_context, dialogue_context, shot_hint)
    glam_scene = is_luxury_glam_scene(visual_style, visual_prompt, appearance_notes, location_context, dialogue_context, shot_hint)
    cleaned_full = strip_ai_gloss(deterministic_full, dark_scene=dark_scene, glam_scene=glam_scene)
    return _cinema_suffix(cleaned_full, is_i2v=is_i2v, dark_scene=dark_scene, glam_scene=glam_scene)[:760]


def enhance_prompt_via_gateway(
    *,
    api_key: str,
    visual_prompt: str,
    appearance_notes: str = "",
    dialogue_context: str = "",
    location_context: str = "",
    shot_hint: str = "",
    is_i2v: bool = False,
    origin: str = GATEWAY_ORIGIN,
    visual_style: str = "",
) -> str:
    """สร้าง SS-class photorealistic human cinema prompt ภาษาอังกฤษที่สอดคล้องกับบท ตัวละคร และสถานที่ 100% (ป้องกันการตัดคำจาก thinking tokens)."""
    dark_scene = is_dark_cinematic_scene(visual_prompt, location_context, dialogue_context, shot_hint)
    glam_scene = is_luxury_glam_scene(visual_style, visual_prompt, appearance_notes, location_context, dialogue_context, shot_hint)
    parts = [(visual_prompt or "").strip()]
    loc_clean = (location_context or "").strip()
    dlg_clean = (dialogue_context or "").strip()
    app_clean = (appearance_notes or "").strip()
    if loc_clean and loc_clean.lower()[:32] not in (visual_prompt or "").lower():
        parts.append(f"Mandatory setting & environment lock: {loc_clean}")
    if dlg_clean:
        parts.append(f"Actor emotional performance & physical action matching spoken line: {dlg_clean[:260]}")
    if app_clean:
        parts.append(f"Character appearance lock: {app_clean}")
    if shot_hint:
        parts.append(f"Camera & shot direction: {shot_hint}")
    deterministic_full = " | ".join(p for p in parts if p)
    if not api_key:
        return build_cinematic_video_prompt(
            visual_prompt,
            appearance_notes=appearance_notes,
            dialogue_context=dialogue_context,
            location_context=location_context,
            shot_hint=shot_hint,
            is_i2v=is_i2v,
            visual_style=visual_style,
        )
    motion_rule = (
        "CRITICAL FOR IMAGE-TO-VIDEO: The input image ALREADY defines the exact face, clothing, camera framing, and background. "
        "Keep UPRIGHT vertical 9:16 portrait orientation with level horizon at all times — NEVER rotate sideways or upside down, "
        "DO NOT change camera angle drastically, DO NOT zoom out from a close-up, and DO NOT invent extra people, disembodied hands, or props not already in the scene. "
        "Match the actor's facial expression and natural relaxed body language directly to the Thai dialogue emotion (neutral closed resting lips as a clean canvas for lip-sync, blinking, breathing, subtle head turn, gentle ambient motion like rain or hair) with a steady or slow-pushing camera. "
        if is_i2v
        else "Keep UPRIGHT vertical 9:16 portrait orientation with level horizon, exact setting and character appearance, ONE clear coherent physical action matching the dialogue emotion, and smooth steady camera motion without inventing extra people or random props. "
    )
    if glam_scene and dark_scene:
        cinematography_rule = (
            "3) High-fashion C-Drama / K-Drama luxury night drama lighting: motivated practical low-key warm amber rim lighting "
            "with clean natural shadows, luminous glass-skin East/Southeast Asian idol-actor beauty, sculpted jawline, glossy hair, "
            "high-fashion luxury wardrobe, soft creamy 85mm f/1.4 bokeh, upright vertical 9:16, zero plastic skin. "
        )
    elif glam_scene:
        cinematography_rule = (
            "3) High-fashion C-Drama / K-Drama Luxury Glam Allure: warm golden-hour teakwood and marble luxury villa or hotel interior lighting, "
            "luminous glass-skin East/Southeast Asian idol-actor beauty, sculpted jawline, glossy hair, high-fashion luxury wardrobe, "
            "soft creamy 85mm f/1.4 bokeh, subtle warm amber highlight glow, upright vertical 9:16, zero plastic skin. "
        )
    elif dark_scene:
        cinematography_rule = (
            "3) Rich practical low-key night/stormy live-action lighting with clean natural shadows, authentic imperfect human skin pores, raw candid 35mm texture, gentle organic handheld micro-movement, zero beauty filter, zero plastic skin. "
        )
    else:
        cinematography_rule = (
            "3) Raw candid 35mm live-action film still: natural unpolished daylight, authentic imperfect human skin pores and subtle texture, gentle organic handheld camera micro-movement, natural wardrobe, zero beauty filter, zero plastic skin. NEVER use glossy AI buzzwords like 'cinematic masterpiece', 'glowing', 'glamorous', or 'volumetric rays'. "
        )
    system_prompt = (
        "You are an elite short-drama director writing ONE ultra-crisp English video prompt (50-75 words MAX) "
        f"for a {'high-fashion luxury C-Drama / K-Drama' if glam_scene else 'raw live-action'} vertical short drama (ReelShort/DramaBox style). STRICT RULES: "
        "1) Keep the exact location, character identity, upright 9:16 framing, and facial emotion matching the Thai dialogue — never invent extra people, disembodied arms, or random objects. "
        "2) Focus on ONE clear continuous action per shot with stable upright framing so the video model never rotates, morphs, or teleports. "
        f"{cinematography_rule}"
        f"{motion_rule}"
        "No subtitles, no text on screen, no markdown. Output ONE concise paragraph ending with a period."
    )
    # Prefer gemini-2.5-flash first (fast, non-truncating) with high max_tokens=4096 so thinking models never cut off mid-sentence!
    for model_name in ("gemini-2.5-flash", "gemini-3-flash-preview", "openai/gpt-oss-120b", "auto"):
        try:
            resp = httpx.post(
                f"{origin.rstrip('/')}/v1/chat/completions",
                headers={"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"},
                json={
                    "model": model_name,
                    "messages": [
                        {"role": "system", "content": system_prompt},
                        {"role": "user", "content": deterministic_full[:2600]},
                    ],
                    "temperature": 0.35,
                    "max_tokens": 4096,
                },
                timeout=45,
            )
            if resp.status_code == 200:
                data = resp.json() if resp.content else {}
                choice = (data.get("choices") or [{}])[0]
                finish_reason = str(choice.get("finish_reason") or "").lower()
                content = str((choice.get("message") or {}).get("content") or "").strip()
                # Reject truncated outputs (e.g. finish_reason=='length' or <40 words or cut mid-sentence)
                if (
                    content
                    and finish_reason != "length"
                    and len(content.split()) >= 25
                    and content[-1] in ".!?"
                ):
                    cleaned_content = strip_ai_gloss(content, dark_scene=dark_scene, glam_scene=glam_scene)
                    return _cinema_suffix(cleaned_content, is_i2v=is_i2v, dark_scene=dark_scene, glam_scene=glam_scene)[:720]
        except httpx.HTTPError:
            continue
    return build_cinematic_video_prompt(
        visual_prompt,
        appearance_notes=appearance_notes,
        dialogue_context=dialogue_context,
        location_context=location_context,
        shot_hint=shot_hint,
        is_i2v=is_i2v,
        visual_style=visual_style,
    )


def _cinema_suffix(
    prompt: str,
    is_i2v: bool = False,
    dark_scene: bool | None = None,
    glam_scene: bool | None = None,
) -> str:
    lower = prompt.lower()
    is_dark = is_dark_cinematic_scene(prompt) if dark_scene is None else bool(dark_scene)
    is_glam = is_luxury_glam_scene(prompt) if glam_scene is None else bool(glam_scene)
    if "zero plastic skin" in lower or "raw candid 35mm" in lower or "luminous glass-skin" in lower:
        extra = ""
    elif is_glam and is_dark:
        extra = f" {_DARK_LUXURY_GLAM_LOOK}"
    elif is_glam:
        extra = f" {_LUXURY_GLAM_LOOK}"
    else:
        extra = f" {_DARK_CINEMA_LOOK if is_dark else _LAKORN_NATURAL_LOOK}"
    if is_i2v and not any(k in lower for k in ("head turn", "blink", "breathing", "camera slowly", "dolly", "handheld", "steadicam")):
        extra += " Natural continuous subtle human motion, gentle blinking, expressive eye micro-expressions, soft breathing, slight head movement, gentle organic camera micro-movement."
    return f"{prompt}{extra}".strip()


def _allowed_url(url: str, origin: str) -> bool:
    parsed = urlparse(url)
    expected = urlparse(origin)
    return parsed.scheme in {"https", "http"} and parsed.hostname == expected.hostname


def _encode_reference_image(image_path: Path | None, aspect_ratio: str = "9:16") -> str:
    """แปลงรูป Avatar ตัวละครให้พอดีสัดส่วน (เช่น 512×896 หรือ 480×832) และเข้ารหัสเป็น JPEG base64 สำหรับ I2V."""
    if image_path is None or not image_path.is_file():
        return ""
    target = {"16:9": (896, 512), "1:1": (640, 640)}.get(aspect_ratio, (512, 896))
    try:
        from PIL import Image, ImageOps

        with Image.open(image_path) as im:
            im = ImageOps.exif_transpose(im).convert("RGB")
            im = ImageOps.fit(im, target, method=Image.Resampling.LANCZOS, centering=(0.5, 0.22))
            buf = io.BytesIO()
            im.save(buf, "JPEG", quality=94)
            return base64.b64encode(buf.getvalue()).decode("ascii")
    except Exception:
        return ""


def _is_cancelled(cancel_check: Callable[[], bool] | None) -> bool:
    try:
        if cancel_check is not None and cancel_check():
            return True
    except Exception:
        pass
    return cancel_registry.is_cancelled()


def _sleep_interruptible(seconds: float, cancel_check: Callable[[], bool] | None, step: float = 0.5) -> bool:
    """Sleep in small steps; return True if cancelled while waiting."""
    end = time.monotonic() + max(0.0, seconds)
    while True:
        if _is_cancelled(cancel_check):
            return True
        remaining = end - time.monotonic()
        if remaining <= 0:
            return False
        time.sleep(min(step, remaining))


def cancel_gateway_job(job_id: str, *, api_key: str, origin: str = GATEWAY_ORIGIN) -> bool:
    """Best-effort DELETE /v1/videos/{job_id} so the Colab GPU stops working on a cancelled job."""
    if not job_id or not api_key:
        return False
    try:
        resp = httpx.delete(
            f"{origin.rstrip('/')}/v1/videos/{job_id}",
            headers={"Authorization": f"Bearer {api_key}"},
            timeout=6,
        )
        return resp.status_code == 200
    except httpx.HTTPError:
        return False


def _generate_single_shot(
    *,
    api_key: str,
    prompt: str,
    duration_sec: float,
    destination: Path,
    aspect_ratio: str,
    num_steps: int,
    guidance_scale: float,
    seed: int | None,
    origin: str,
    max_wait_sec: int,
    poll_interval_sec: int,
    reference_image_b64: str = "",
    quality: str = "ss_cinema",
    target_backend: str = "auto",
    video_model: str = "",
    keyframe_engine: str = "flux1-dev-pulid",
    lipsync_engine: str = "latentsync",
    upscale_engine: str = "seedvr2",
    upscale_res: str = "1080p",
    negative_prompt_extra: str = "",
    cancel_check: Callable[[], bool] | None = None,
) -> tuple[bool, str, str, bool]:
    """คืน (ok, message, job_id, retryable)."""
    if _is_cancelled(cancel_check):
        raise JobCancelled("ยกเลิกโดยผู้ใช้")
    headers = {"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"}
    num_frames = snap_wan_frames(duration_sec)
    if quality in ("tela_h3_ref2va", "rtx4090_48gb_cinema"):
        locked_model = "tela-minimax-h3-ref2va"
    elif quality == "tela_h3_fl2va":
        locked_model = "tela-minimax-h3-fl2va"
    else:
        locked_model = (video_model or "").strip() or (
            "ltx-2.5-22b" if quality == "a100_cinema"
            else ("wan2.2-i2v-14b" if reference_image_b64 else "ltx-video-0.9.7")
        )
    min_steps = (
        6
        if (quality in ("tela_h3_ref2va", "tela_h3_fl2va", "a100_cinema", "rtx4090_48gb_cinema") or locked_model.startswith("tela-"))
        else 12
    )
    payload: dict[str, object] = {
        "model": locked_model,
        "video_model": locked_model,
        "keyframe_engine": keyframe_engine or "flux1-dev-pulid",
        "lipsync_engine": lipsync_engine or "latentsync",
        "upscale_engine": upscale_engine or "seedvr2",
        "upscale_res": upscale_res or "1080p",
        "quality": quality,
        "prompt": prompt,
        "aspect_ratio": aspect_ratio if aspect_ratio in {"9:16", "16:9", "1:1"} else "9:16",
        "num_frames": num_frames,
        "num_steps": max(min_steps, min(int(num_steps or 12), 50)),
        "guidance_scale": round(max(2.0, min(float(guidance_scale or 5.5), 9.0)), 2),
        "decode_timestep": 0.05,
        "decode_noise_scale": 0.025,
        "negative_prompt": (f"{NEGATIVE_PROMPT_DEFAULT}, {negative_prompt_extra}" if negative_prompt_extra else NEGATIVE_PROMPT_DEFAULT),
        "enhance_prompt": False,
        "target_backend": target_backend if target_backend in ("auto", "split", "colab", "vast") else "auto",
    }
    if seed is not None:
        payload["seed"] = int(seed)
    if reference_image_b64:
        payload["reference_image_base64"] = reference_image_b64
    try:
        submitted = _gw_http().post(f"{origin}/v1/videos", headers=headers, json=payload, timeout=45)
    except httpx.HTTPError as exc:
        return False, f"ติดต่อ AI Gateway ไม่สำเร็จ ({exc.__class__.__name__})", "", True

    if submitted.status_code == 503:
        detail = ""
        try:
            detail = str((submitted.json() or {}).get("detail") or "")
        except Exception:
            pass
        bk_label = {"vast": "Vast.ai GPU Node", "colab": "Colab Video Node"}.get(
            str(payload.get("target_backend") or ""), "GPU Video Node"
        )
        return False, f"{bk_label} ออฟไลน์ ({detail or 'กำลังปลุกเครื่อง'})", "", True
    if submitted.status_code in {400, 401, 403, 404}:
        return False, f"AI Gateway ปฏิเสธคำขอ ({submitted.status_code})", "", False
    if submitted.status_code >= 400:
        return False, f"AI Gateway ตอบ {submitted.status_code}", "", True

    try:
        job = submitted.json() if submitted.content else {}
    except ValueError:
        return False, "AI Gateway ตอบกลับรูปแบบไม่ถูกต้อง (non-JSON)", "", True
    job_id = str(job.get("id") or "")
    polling_url = str(job.get("polling_url") or "")
    if polling_url.startswith("/"):
        polling_url = f"{origin}{polling_url}"
    if not polling_url or not _allowed_url(polling_url, origin):
        return False, "AI Gateway ไม่คืนที่อยู่ติดตามงาน", job_id, False

    if _is_cancelled(cancel_check):
        cancel_gateway_job(job_id, api_key=api_key, origin=origin)
        raise JobCancelled("ยกเลิกโดยผู้ใช้")
    eff_poll = min(poll_interval_sec, 2) if quality in ("rtx4090_48gb_cinema", "tela_h3_ref2va", "tela_h3_fl2va") else poll_interval_sec
    deadline = time.monotonic() + max_wait_sec
    while time.monotonic() < deadline:
        if _sleep_interruptible(eff_poll, cancel_check):
            cancel_gateway_job(job_id, api_key=api_key, origin=origin)
            raise JobCancelled("ยกเลิกโดยผู้ใช้")
        try:
            polled = _gw_http().get(polling_url, headers=headers, timeout=30)
        except httpx.HTTPError:
            continue
        if polled.status_code in {401, 403, 404}:
            return False, f"AI Gateway ปฏิเสธการติดตามงาน ({polled.status_code})", job_id, False
        if polled.status_code >= 400:
            continue
        try:
            body = polled.json() if polled.content else {}
        except ValueError:
            continue
        status = str(body.get("status") or "")
        if status in {"failed", "cancelled", "expired"}:
            err = str(body.get("error") or status)[:140]
            node_err = str(body.get("node_name") or "GPU Node")
            err_low = err.lower()
            is_deterministic_worker_bug = any(
                tok in err_low
                for tok in ("has no attribute", "no module named", "importerror", "syntaxerror", "nameerror")
            )
            return False, f"{node_err} จบงานไม่สำเร็จ ({err})", job_id, (status != "cancelled" and not is_deterministic_worker_bug)
        if status != "completed":
            continue

        video_url = str(body.get("video_url") or "")
        if video_url.startswith("/"):
            video_url = f"{origin}{video_url}"
        if not video_url or not _allowed_url(video_url, origin):
            return False, "AI Gateway ไม่คืนลิงก์วิดีโอ", job_id, False
        try:
            dl = _gw_http().get(video_url, headers=headers, timeout=180)
            dl.raise_for_status()
        except httpx.HTTPError:
            return False, "ดาวน์โหลดไฟล์จาก AI Gateway ไม่สำเร็จ", job_id, True
        if len(dl.content) < 1000:
            return False, "ไฟล์วิดีโอจาก AI Gateway มีขนาดผิดปกติ", job_id, True

        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.write_bytes(dl.content)
        dur = body.get("duration_s")
        node = body.get("node_name") or "gpu-video-node"
        mode_tag = "I2V" if body.get("mode") == "i2v" else "T2V"
        return True, f"{node} [{mode_tag}] ({dur or duration_sec}s)", job_id, False

    cancel_gateway_job(job_id, api_key=api_key, origin=origin)
    return False, f"รอผลจาก GPU Node เกินเวลา ({max_wait_sec // 60} นาที)", job_id, False


def _shot_manifest_hash(
    prompt: str,
    duration_sec: float,
    steps: int,
    guidance: float,
    seed: int,
    has_ref: bool,
    ratio: str,
    ref_sig: str = "",
    quality: str = "",
    video_model: str = "",
) -> str:
    raw = json.dumps([prompt, round(duration_sec, 2), steps, round(guidance, 2), seed, has_ref, ratio, ref_sig, quality, video_model], ensure_ascii=False)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]


def _load_manifest(path: Path) -> dict[str, str]:
    try:
        if path.is_file():
            data = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                return {str(k): str(v) for k, v in data.items()}
    except Exception:
        pass
    return {}


def _save_manifest(path: Path, data: dict[str, str]) -> None:
    try:
        path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    except Exception:
        pass


def try_generate_colab_video(
    *,
    api_key: str,
    prompt: str,
    duration_sec: float,
    destination: Path,
    appearance_notes: str = "",
    dialogue_context: str = "",
    location_context: str = "",
    shot_plan: list[str] | None = None,
    reference_image_path: Path | None = None,
    character_portrait_path: Path | None = None,
    shot_keyframes: list[Path] | None = None,
    aspect_ratio: str = "9:16",
    num_steps: int | None = None,
    quality: str = "ss_cinema",
    seed: int | None = None,
    seed_key: str = "",
    origin: str = GATEWAY_ORIGIN,
    max_wait_sec: int = 2400,
    poll_interval_sec: int = 12,
    retries: int = 3,
    on_progress: Callable[[str], None] | None = None,
    cancel_check: Callable[[], bool] | None = None,
    chain_frames: bool = True,
    target_backend: str = "auto",
    video_model: str = "",
    keyframe_engine: str = "flux1-dev-pulid",
    lipsync_engine: str = "latentsync",
    upscale_engine: str = "seedvr2",
    upscale_res: str = "1080p",
    visual_style: str = "",
    glam_grade: bool | None = None,
) -> tuple[bool, str]:
    """สร้างวิดีโอระดับ Production ผ่าน ai.nutthawut.dev: I2V, Multi-shot ต่อเนื่อง, Seed lock, Shot resume และ Color grade ครั้งเดียว."""
    api_key = (api_key or "").strip()
    if not api_key:
        return False, "ยังไม่มีคีย์ AI Gateway (ai.nutthawut.dev) จึงเรนเดอร์พรีวิวในเครื่อง"

    origin = (origin or GATEWAY_ORIGIN).rstrip("/")
    preset = QUALITY_SETTINGS.get(quality, QUALITY_SETTINGS["ss_cinema"])
    steps = int(num_steps if num_steps is not None else preset["steps"])
    # ALWAYS prioritize the scene's face-locked 3-frame Storyboard keyframes first (Frame 1 -> Shot 1,
    # Frame 2 -> Shot 2, Frame 3 -> Shot 3) so Wan 2.2 I2V-A14B / Tela animates the EXACT storyboard
    # location, outfit, lighting, and camera angle — NEVER replacing it with a studio headshot!
    valid_keyframes = [p for p in (shot_keyframes or []) if p is not None and p.is_file()]
    primary_ref_path = (
        valid_keyframes[0]
        if valid_keyframes
        else (
            reference_image_path
            if (reference_image_path is not None and reference_image_path.is_file())
            else (character_portrait_path if (character_portrait_path is not None and character_portrait_path.is_file()) else None)
        )
    )
    ref_b64 = _encode_reference_image(primary_ref_path, aspect_ratio=aspect_ratio)
    is_i2v = bool(ref_b64)
    guidance = float(preset["i2v_guidance_scale"] if is_i2v else preset["guidance_scale"])
    max_shot_sec = float(preset["max_shot_sec"])
    base_seed = int(seed) if seed is not None else derive_seed(prompt, appearance_notes, seed_key)
    target_w, target_h = target_dimensions(aspect_ratio, hd=bool(preset.get("hd", False)))
    shot_durations = split_scene_durations(duration_sec, max_shot_sec=max_shot_sec)

    if not (prompt or "").strip():
        return False, "พรอมป์ฉากว่าง ไม่ส่งให้โมเดลวิดีโอ"
    if _is_cancelled(cancel_check):
        raise JobCancelled("ยกเลิกโดยผู้ใช้")
    glam_scene = is_luxury_glam_scene(visual_style, prompt, appearance_notes, location_context, dialogue_context)
    use_glam_grade = glam_scene if glam_grade is None else bool(glam_grade)
    # Emotion-disciplined acting guard: forbid smiling/grinning on cold, angry, sad, or tense dialogue scenes!
    _dlg_low = f"{dialogue_context or ''} {prompt or ''}".lower()
    _is_happy_dlg = any(k in _dlg_low for k in ("ยิ้ม", "ดีใจ", "หัวเราะ", "มีความสุข", "ขำ", "happy", "smile", "smiling", "joyful", "laugh"))
    _neg_acting = "" if _is_happy_dlg else "smiling, grinning, laughing, happy grin, comedic expression, wide open laughing mouth"
    # Enhance prompt ONCE with full Story + Location + Character + Dialogue context
    base_en_prompt = enhance_prompt_via_gateway(
        api_key=api_key,
        visual_prompt=prompt,
        appearance_notes=appearance_notes,
        dialogue_context=dialogue_context,
        location_context=location_context,
        shot_hint=(shot_plan[0] if (shot_plan and len(shot_durations) == 1) else ""),
        is_i2v=is_i2v,
        origin=origin,
        visual_style=visual_style,
    )
    if aspect_ratio == "16:9":
        base_en_prompt = (
            base_en_prompt
            .replace("Upright vertical 9:16 portrait orientation", "Widescreen horizontal 16:9 cinema framing")
            .replace("upright vertical 9:16", "widescreen horizontal 16:9 cinema")
            .replace("vertical 9:16", "widescreen 16:9")
            .replace("Vertical 9:16", "Widescreen 16:9")
            .replace("upright 9:16 framing", "widescreen 16:9 cinema framing")
        )
        if "16:9" not in base_en_prompt:
            base_en_prompt = f"Widescreen horizontal 16:9 cinema framing, level horizon. {base_en_prompt}"
    ref_sig = hashlib.sha256(ref_b64[:4096].encode("ascii")).hexdigest()[:10] if ref_b64 else "noref"

    if len(shot_durations) == 1:
        if on_progress:
            on_progress(f"กำลังเรนเดอร์ฉาก ({steps} steps · {'I2V' if is_i2v else 'T2V'})")
        raw_tmp = destination.with_suffix(".raw.mp4")
        ok, info, job_id, retryable = False, "", "", True
        eff_backend = target_backend
        for attempt in range(max(1, retries)):
            ok, info, job_id, retryable = _generate_single_shot(
                api_key=api_key,
                prompt=base_en_prompt,
                duration_sec=shot_durations[0],
                destination=raw_tmp,
                aspect_ratio=aspect_ratio,
                num_steps=steps,
                guidance_scale=guidance,
                seed=base_seed,
                origin=origin,
                max_wait_sec=max_wait_sec,
                poll_interval_sec=poll_interval_sec,
                reference_image_b64=ref_b64,
                quality=quality,
                target_backend=eff_backend,
                video_model=video_model,
                keyframe_engine=keyframe_engine,
                lipsync_engine=lipsync_engine,
                upscale_engine=upscale_engine,
                upscale_res=upscale_res,
                negative_prompt_extra=_neg_acting,
                cancel_check=cancel_check,
            )
            if ok or not retryable:
                break
            if eff_backend == "split" and "ออฟไลน์" in info:
                eff_backend = "auto"
            if attempt + 1 < retries and _sleep_interruptible(min(30, 5 * (2 ** attempt)), cancel_check):
                raise JobCancelled("ยกเลิกโดยผู้ใช้")
        if not ok:
            raw_tmp.unlink(missing_ok=True)
            return False, f"{info} ใช้พรีวิวในเครื่อง"
        try:
            upscale_and_match(raw_tmp, duration_sec, destination, target_w, target_h, grade=True, crf=18, glam_grade=use_glam_grade)
        except JobCancelled:
            raise
        except Exception:
            if raw_tmp.is_file():
                shutil.move(str(raw_tmp), str(destination))
        finally:
            raw_tmp.unlink(missing_ok=True)
        return True, f"Production {info} ({steps} steps · seed {base_seed} · job {job_id[:8]})"

    # Multi-shot chaining พร้อม checkpoint/resume เพื่อไม่เสีย shot ที่เรนเดอร์เสร็จแล้วถ้า shot ถัดไปล้ม
    work_dir = destination.parent / f".shots_{destination.stem}"
    work_dir.mkdir(parents=True, exist_ok=True)
    manifest_path = work_dir / "manifest.json"
    manifest = _load_manifest(manifest_path)
    shot_paths: list[Path] = []
    job_ids: list[str] = []
    reused = 0
    succeeded_all = False
    try:
        shot_angles = _GLAM_SHOT_ANGLES if glam_scene else _SHOT_ANGLES
        n_shots = len(shot_durations)
        n_kfs = len(valid_keyframes)
        for idx, dur in enumerate(shot_durations):
            if _is_cancelled(cancel_check):
                raise JobCancelled("ยกเลิกโดยผู้ใช้")
            angle = shot_angles[idx % len(shot_angles)]
            if aspect_ratio == "16:9":
                angle = (
                    angle.replace("upright level-horizon vertical 9:16", "widescreen horizontal 16:9 level-horizon")
                    .replace("vertical 9:16", "widescreen 16:9")
                    .replace("upright level-horizon", "widescreen horizontal 16:9 level-horizon")
                )
            beat = str(shot_plan[idx]).strip() if (shot_plan and idx < len(shot_plan) and str(shot_plan[idx]).strip()) else ""
            frame_orient = "Widescreen 16:9 cinema framing" if aspect_ratio == "16:9" else "Upright vertical framing"
            if beat:
                shot_prompt = f"{base_en_prompt} Action: {beat}. Motion: {angle}. {frame_orient}, identical setting and props."[:860]
            else:
                shot_prompt = f"{base_en_prompt} Motion: {angle}. {frame_orient}, identical setting and props."[:860]
            shot_seed = (base_seed + idx * 7919) & 0x7FFFFFFF
            shot_raw = work_dir / f"shot_{idx + 1:02d}_raw.mp4"
            shot_up = work_dir / f"shot_{idx + 1:02d}.mp4"

            # Resolve dedicated Multi-Frame Storyboard keyframe BEFORE computing checkpoint hash
            # so Frame 1 -> Shot 1, Frame 2 -> Shot 2, Frame 3 -> Shot 3 are never bypassed by stale cache!
            shot_ref_b64 = ref_b64
            sb_used = False
            sb_slot_num = 0
            # 1 Master Storyboard + Last-Frame Chain mode (n_kfs == 1):
            # Use Master Storyboard for Shot 1 (idx == 0), then let Shot 2+ chain seamlessly from Shot 1's last frame
            # so wardrobe, lighting, rain/weather, and character face stay 100% consistent across the entire scene!
            if n_kfs == 1:
                if idx == 0:
                    kf_b64 = _encode_reference_image(valid_keyframes[0], aspect_ratio=aspect_ratio)
                    if kf_b64:
                        shot_ref_b64 = kf_b64
                        sb_used = True
                        sb_slot_num = 1
            elif n_kfs > 1:
                if n_shots <= n_kfs:
                    kf_idx = idx
                elif idx == 0:
                    kf_idx = 0
                elif idx == n_shots - 1:
                    kf_idx = n_kfs - 1
                else:
                    # Distribute middle shots across middle keyframes without jumping back to Frame 1
                    kf_idx = min(n_kfs - 1, max(1, int(round(idx * (n_kfs - 1) / max(1, n_shots - 1)))))
                kf_p = valid_keyframes[kf_idx]
                kf_b64 = _encode_reference_image(kf_p, aspect_ratio=aspect_ratio)
                if kf_b64:
                    shot_ref_b64 = kf_b64
                    sb_used = True
                    sb_slot_num = kf_idx + 1

            shot_is_i2v = bool(shot_ref_b64)
            shot_guidance = float(preset["i2v_guidance_scale"] if shot_is_i2v else preset["guidance_scale"])
            shot_ref_sig = hashlib.sha256(shot_ref_b64[:4096].encode("ascii")).hexdigest()[:10] if shot_ref_b64 else "noref"
            sig = _shot_manifest_hash(
                shot_prompt,
                dur,
                steps,
                shot_guidance,
                shot_seed,
                shot_is_i2v,
                aspect_ratio,
                ref_sig=shot_ref_sig,
                quality=quality,
                video_model=video_model,
            )
            key = f"shot_{idx + 1:02d}"

            if shot_up.is_file() and shot_up.stat().st_size > 10_000 and manifest.get(key) == sig:
                reused += 1
                shot_paths.append(shot_up)
                job_ids.append("cached")
                if on_progress:
                    on_progress(f"ใช้ช็อต {idx + 1}/{n_shots} เดิม (checkpoint)")
                continue

            chained = False
            # Chain Shot 2+ from the crisp last frame of Shot 1 (anchored to primary_ref luminance)
            # whenever 1 Master Storyboard mode is active (no separate Frame 2/3) or FL2VA is used.
            allow_chain = bool(chain_frames) and not sb_used
            if allow_chain and shot_paths:
                last_png = work_dir / f"shot_{idx:02d}_last.png"
                anchor_luma, _ = image_luma_stats(primary_ref_path)
                if extract_last_frame(shot_paths[-1], last_png, ref_luma=anchor_luma):
                    chained_b64 = _encode_reference_image(last_png, aspect_ratio=aspect_ratio)
                    if chained_b64:
                        shot_ref_b64 = chained_b64
                        shot_is_i2v = True
                        shot_guidance = float(preset["i2v_guidance_scale"])
                        chained = True
            mode_label = f"I2V-SB{sb_slot_num}" if sb_used else ("I2V-chain" if chained else ("I2V" if shot_ref_b64 else "T2V"))
            if on_progress:
                on_progress(f"กำลังเรนเดอร์ช็อต {idx + 1}/{n_shots} ({steps} steps · {mode_label})")
            ok, info, job_id, retryable = False, "", "", True
            eff_shot_backend = target_backend
            for attempt in range(max(1, retries)):
                ok, info, job_id, retryable = _generate_single_shot(
                    api_key=api_key,
                    prompt=shot_prompt,
                    duration_sec=dur,
                    destination=shot_raw,
                    aspect_ratio=aspect_ratio,
                    num_steps=steps,
                    guidance_scale=shot_guidance,
                    seed=shot_seed,
                    origin=origin,
                    max_wait_sec=max_wait_sec,
                    poll_interval_sec=poll_interval_sec,
                    reference_image_b64=shot_ref_b64,
                    quality=quality,
                    cancel_check=cancel_check,
                    target_backend=eff_shot_backend,
                    video_model=video_model,
                    keyframe_engine=keyframe_engine,
                    lipsync_engine=lipsync_engine,
                    upscale_engine=upscale_engine,
                    upscale_res=upscale_res,
                    negative_prompt_extra=_neg_acting,
                )
                if ok or not retryable:
                    break
                if eff_shot_backend == "split" and "ออฟไลน์" in info:
                    eff_shot_backend = "auto"
                if attempt + 1 < retries and _sleep_interruptible(min(30, 5 * (2 ** attempt)), cancel_check):
                    raise JobCancelled("ยกเลิกโดยผู้ใช้")
            if not ok:
                # Keep work_dir intact so next retry resumes from the failed shot!
                return False, f"Shot {idx + 1}/{len(shot_durations)} ไม่สำเร็จ ({info}) ใช้พรีวิวในเครื่อง"

            try:
                upscale_and_match(shot_raw, dur, shot_up, target_w, target_h, grade=True, crf=18, glam_grade=use_glam_grade)
            except JobCancelled:
                raise
            finally:
                shot_raw.unlink(missing_ok=True)
            manifest[key] = sig
            _save_manifest(manifest_path, manifest)
            shot_paths.append(shot_up)
            job_ids.append(job_id[:6])

        if _is_cancelled(cancel_check):
            raise JobCancelled("ยกเลิกโดยผู้ใช้")
        # Shot-to-Shot DI Color & Exposure Continuity Match: gently align Shot 2..N RGB balance toward Shot 1
        # so multi-shot cuts within the same scene NEVER jump between cold cyan-blue and warm amber!
        if len(shot_paths) >= 2:
            try:
                from PIL import Image, ImageStat
                from app.services.ffmpeg_composer import ffmpeg_path, _run as _ff_run

                def _sample_mid_rgb(vp: Path) -> tuple[float, float, float] | None:
                    tmp_jpg = vp.with_suffix(".mid_probe.jpg")
                    try:
                        _ff_run([ffmpeg_path(), "-y", "-ss", "0.5", "-i", str(vp), "-frames:v", "1", "-vf", "scale=160:-2", str(tmp_jpg)])
                        if tmp_jpg.is_file():
                            with Image.open(tmp_jpg) as im_p:
                                st = ImageStat.Stat(im_p.convert("RGB"))
                                return float(st.mean[0]), float(st.mean[1]), float(st.mean[2])
                    except Exception:
                        pass
                    finally:
                        tmp_jpg.unlink(missing_ok=True)
                    return None

                anchor_rgb = _sample_mid_rgb(shot_paths[0])
                if anchor_rgb is not None:
                    ar, ag, ab = anchor_rgb
                    for s_idx in range(1, len(shot_paths)):
                        cur_rgb = _sample_mid_rgb(shot_paths[s_idx])
                        if cur_rgb is None:
                            continue
                        cr, cg, cb = cur_rgb
                        # Compute normalized R/B temperature shift (only apply if noticeable color-temp jump > 10/255)
                        dr = (ar - cr) / 255.0
                        dg = (ag - cg) / 255.0
                        db_ = (ab - cb) / 255.0
                        if max(abs(dr), abs(db_)) >= 0.045:
                            rs = max(-0.22, min(0.22, dr * 0.65))
                            gs = max(-0.18, min(0.18, dg * 0.55))
                            bs = max(-0.22, min(0.22, db_ * 0.65))
                            graded_p = shot_paths[s_idx].with_suffix(".di_match.mp4")
                            vf_di = f"colorbalance=rm={rs:.3f}:gm={gs:.3f}:bm={bs:.3f}:rh={rs*0.7:.3f}:bh={bs*0.7:.3f},format=yuv420p"
                            _ff_run([
                                ffmpeg_path(), "-y", "-i", str(shot_paths[s_idx]),
                                "-vf", vf_di, "-c:v", "libx264", "-preset", "veryfast", "-crf", "17",
                                "-c:a", "copy", str(graded_p),
                            ])
                            if graded_p.is_file() and graded_p.stat().st_size > 10_000:
                                graded_p.replace(shot_paths[s_idx])
                            else:
                                graded_p.unlink(missing_ok=True)
            except Exception:
                pass
        if on_progress:
            on_progress(f"กำลังตัดต่อรวม {len(shot_paths)} ช็อต (Hard Cut)")
        stitch_shots_crossfade(shot_paths, destination, fade_sec=0.0)
        succeeded_all = True
        reuse_note = f", cached {reused}" if reused else ""
        return (
            True,
            f"Multi-Shot Production ({len(shot_paths)} shots{reuse_note} · {duration_sec:.1f}s · {steps} steps · seed {base_seed} · jobs {','.join(job_ids)})",
        )
    finally:
        if succeeded_all:
            shutil.rmtree(work_dir, ignore_errors=True)
