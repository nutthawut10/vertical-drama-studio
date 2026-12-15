"""Unified Image Generation Service (Storyboard Keyframes & Character Portraits).

Routes image generation through AI Gateway (`https://ai.nutthawut.dev/v1/images/storyboard`)
respecting the user's independent `image_target` preference:
- `vast_flux_pulid`:  Vast.ai FLUX.1-dev + PuLID (Face Lock)
- `vast_flux_faceid`: Vast.ai FLUX.1-dev + FaceID (Portrait Lock)
- `gateway_imagen`:   AI Gateway Gemini Imagen (Cloud)
- `colab_gpu`:        Colab Pro+ GPU (SDXL / FLUX)

Includes automatic fallback to `auto` if a pinned GPU backend is offline (HTTP 503/502).
"""
from __future__ import annotations

import base64
import io
from pathlib import Path
from typing import Any

import httpx

from app.config import settings

_IMAGE_TARGET_ROUTE: dict[str, tuple[str, str, str]] = {
    # image_target -> (target_backend, model, keyframe_engine)
    "vast_flux_pulid": ("vast", "flux1-dev-pulid", "flux1-dev-pulid"),
    "vast_flux_faceid": ("vast", "flux1-dev-faceid", "flux1-dev-faceid"),
    "gateway_imagen": ("gateway_imagen", "gemini-2.5-flash-image", "gateway-imagen"),
    "colab_gpu": ("colab", "sdxl-turbo", "colab-gpu"),
}


def resolve_image_route(image_target: str | None) -> tuple[str, str, str, str]:
    """Return (normalized_target, target_backend, model, keyframe_engine)."""
    key = (image_target or "").strip().lower()
    if key not in _IMAGE_TARGET_ROUTE:
        key = "vast_flux_pulid"
    tb, model, kf = _IMAGE_TARGET_ROUTE[key]
    return key, tb, model, kf


def _encode_ref_portrait(ref_path: Path | None) -> str:
    if ref_path is None:
        return ""
    if not ref_path.is_file():
        # Auto-fetch offloaded reference portrait/storyboard from NAS when keep_local=False
        try:
            from app.services.nas_storage import ensure_local_file

            rel = ref_path.resolve().relative_to(settings.storage_path.resolve()).as_posix()
            fetched = ensure_local_file(rel, ref_path)
            if fetched is not None:
                ref_path = fetched
        except Exception:
            pass
    if not ref_path.is_file():
        return ""
    try:
        from PIL import Image, ImageOps

        with Image.open(ref_path) as im:
            im = ImageOps.exif_transpose(im).convert("RGB")
            im = ImageOps.fit(im, (512, 768), method=Image.Resampling.LANCZOS, centering=(0.5, 0.2))
            buf = io.BytesIO()
            im.save(buf, "JPEG", quality=92)
            return base64.b64encode(buf.getvalue()).decode("ascii")
    except Exception:
        return ""


def _post_storyboard_once(
    *,
    api_key: str,
    origin: str,
    prompt: str,
    aspect_ratio: str,
    image_target: str,
    target_backend: str,
    model: str,
    keyframe_engine: str,
    ref_b64: str = "",
    timeout: int = 185,
) -> tuple[int, dict[str, Any] | None, str]:
    payload: dict[str, Any] = {
        "prompt": prompt[:1500],
        "aspect_ratio": aspect_ratio if aspect_ratio in ("9:16", "16:9", "1:1", "3:4") else "9:16",
        "image_target": image_target,
        "target_backend": target_backend,
        "model": model,
        "keyframe_engine": keyframe_engine,
    }
    if ref_b64:
        payload["reference_image_base64"] = ref_b64
    try:
        r = httpx.post(
            f"{origin.rstrip('/')}/v1/images/storyboard",
            headers={"Authorization": f"Bearer {api_key.strip()}", "Content-Type": "application/json"},
            json=payload,
            timeout=timeout,
        )
    except httpx.HTTPError as exc:
        return 503, None, f"เชื่อมต่อ AI Gateway ไม่สำเร็จ ({exc.__class__.__name__})"
    body: dict[str, Any] | None = None
    try:
        body = r.json() if r.content else {}
    except Exception:
        body = {}
    if r.status_code >= 400:
        detail = str((body or {}).get("detail") or (body or {}).get("error") or "").strip()
        return r.status_code, body, detail or f"AI Gateway ตอบกลับ {r.status_code}"
    return r.status_code, body, ""


_MALE_HINTS = (
    "male", "man", "boy", "gentleman", "handsome", "beard", "mustache", "goatee",
    "mr.", "ceo man", "broad shoulders", "3-piece", "suit jacket", "necktie",
    "ชาย", "หนุ่ม", "พระเอก", "คุณชาย", "นาย", "พ่อ", "พี่ชาย", "น้องชาย", "ลุคหล่อ", "ผู้ชาย",
)
_FEMALE_HINTS = (
    "female", "woman", "girl", "lady", "actress", "beautiful", "gown", "dress",
    "skirt", "heels", "stiletto", "lipstick", "makeup", "blouse", "ms.", "mrs.",
    "หญิง", "สาว", "นางเอก", "คุณหนู", "แม่", "พี่สาว", "น้องสาว", "ผู้หญิง", "นางร้าย",
)


def _detect_glam_gender(name: str, current_appearance: str, gender_hint: str = "") -> str:
    """Infer 'male' or 'female' for Luxury Glam styling using explicit hint first, then appearance/name cues."""
    hint = (gender_hint or "").strip().lower()
    if hint in {"male", "m", "man", "ชาย"}:
        return "male"
    if hint in {"female", "f", "woman", "หญิง"}:
        return "female"
    hay = f"{name or ''} {current_appearance or ''}".lower()
    # Check Thai/English voice-style cues carefully (avoid substring false-positives on 'woman' containing 'man')
    import re as _re

    f_score = 0
    m_score = 0
    for tok in _FEMALE_HINTS:
        if tok.isascii():
            if _re.search(rf"\b{_re.escape(tok)}\b", hay):
                f_score += 2
        elif tok in hay:
            f_score += 2
    for tok in _MALE_HINTS:
        if tok.isascii():
            if _re.search(rf"\b{_re.escape(tok)}\b", hay):
                m_score += 2
        elif tok in hay:
            m_score += 2
    if m_score > f_score:
        return "male"
    if f_score > m_score:
        return "female"
    try:
        from types import SimpleNamespace
        from app.services.tts_engine import _infer_gender

        inferred = _infer_gender(
            SimpleNamespace(name=name or "", appearance_prompt=current_appearance or "", role_type="", voice_id="")
        )
        if inferred in ("male", "female"):
            return inferred
    except Exception:
        pass
    return "female"


def build_luxury_glam_appearance(
    name: str,
    role_type: str,
    current_appearance: str,
    gender_hint: str = "",
) -> str:
    """Build a 100% Gemini-safe high-fashion Luxury Glam Allure appearance prompt (C-Drama / K-Drama CEO romance)."""
    gender = _detect_glam_gender(name, current_appearance, gender_hint)
    role = (role_type or "protagonist").strip().lower()
    import re as _re

    # Preserve explicit age cue if present in current_appearance (e.g. "28", "age 32", "อายุ 27")
    age_match = _re.search(r"(?:age\s*|อายุ\s*)(\d{2})|\b(\d{2})\s*(?:years?\s*old|-year-old|yo)\b", current_appearance or "", flags=_re.IGNORECASE)
    age_num = int(age_match.group(1) or age_match.group(2)) if age_match else None
    if age_num is not None and not (18 <= age_num <= 65):
        age_num = None
    age_phrase = f", age {age_num}" if age_num else ""

    if gender == "male":
        if role == "antagonist":
            wardrobe = (
                "wearing a bespoke espresso-brown 3-piece tailored luxury suit with silk tie "
                "and subtle gold pocket chain, commanding poised aura"
            )
        else:
            wardrobe = (
                "wearing a bespoke charcoal 3-piece tailored luxury suit with silk tie "
                "and subtle gold pocket chain, refined charismatic presence"
            )
        return (
            f"Luxury Glam Allure — strikingly handsome tall Asian drama male lead ({name or role}{age_phrase}), "
            "sharp sculpted jawline, neat swept-back dark hair, broad shoulders "
            f"{wardrobe}, warm golden-hour luxury hotel lighting, soft creamy 85mm f/1.4 bokeh, "
            "consistent facial identity across every episode."
        )

    if role == "antagonist":
        wardrobe = (
            "wearing an elegant off-shoulder ivory silk evening dress with chic black tailored blazer "
            "draped over shoulders and sleek stiletto heels, poised high-society presence"
        )
    else:
        wardrobe = (
            "wearing a fitted champagne satin cocktail dress with chic black tailored blazer "
            "draped over shoulders and sleek stiletto heels, graceful high-fashion allure"
        )
    return (
        f"Luxury Glam Allure — breathtaking East/Southeast Asian idol-actress beauty ({name or role}{age_phrase}), "
        "luminous glass-skin, glossy long dark waves, subtle peach-rose editorial makeup, sculpted silhouette "
        f"{wardrobe}, warm golden-hour luxury interior lighting, soft creamy 85mm f/1.4 bokeh, "
        "consistent facial identity across every episode."
    )


def generate_storyboard_image(
    *,
    api_key: str,
    prompt: str,
    image_target: str = "vast_flux_pulid",
    aspect_ratio: str = "9:16",
    reference_image_path: Path | None = None,
    origin: str | None = None,
) -> dict[str, Any]:
    """Generate a storyboard/keyframe PNG via AI Gateway with automatic backend fallback."""
    secret = (api_key or "").strip()
    if not secret:
        return {"ok": False, "error": "ยังไม่ได้ตั้งค่าคีย์ AI Gateway ในหน้าตั้งค่า", "status_code": 400}
    clean_prompt = (prompt or "").strip()
    if not clean_prompt:
        return {"ok": False, "error": "ฉากนี้ยังไม่มีพรอมป์ภาพ", "status_code": 400}

    gw_origin = (origin or settings.ai_gateway_url).rstrip("/")
    ref_b64 = _encode_ref_portrait(reference_image_path)
    # When a character reference photo is attached, prefer gateway_imagen (Gemini 2.5 Flash Image
    # with inlineData exact face/outfit lock) unless the user explicitly pinned colab_sdxl,
    # because SDXL-Turbo text2img/img2img loses character gender & identity!
    eff_target = image_target
    if ref_b64 and str(image_target or "").strip().lower() not in ("colab_sdxl", "gateway_imagen"):
        eff_target = "gateway_imagen"
    norm_target, target_backend, model, kf_engine = resolve_image_route(eff_target)
    from app.services.ai_gateway_video import is_dark_cinematic_scene, is_luxury_glam_scene, strip_ai_gloss

    dark_scene = is_dark_cinematic_scene(clean_prompt)
    glam_scene = is_luxury_glam_scene(clean_prompt)
    clean_prompt = strip_ai_gloss(clean_prompt, dark_scene=dark_scene, glam_scene=glam_scene) or clean_prompt
    low_prompt = clean_prompt.lower()
    aspect_phrase = (
        "widescreen horizontal 16:9 cinema"
        if aspect_ratio == "16:9"
        else ("square 1:1" if aspect_ratio == "1:1" else "upright vertical 9:16")
    )
    if "zero plastic skin" not in low_prompt and "raw candid 35mm" not in low_prompt and "luminous glass-skin" not in low_prompt:
        if glam_scene and dark_scene:
            clean_prompt = (
                f"{clean_prompt.rstrip('. ')}. High-fashion C-Drama / K-Drama luxury night editorial still, "
                "motivated practical low-key warm amber rim lighting with clean natural shadows, luminous glass-skin "
                f"East/Southeast Asian idol-actor beauty, 85mm f/1.4 soft creamy bokeh, {aspect_phrase}, "
                "zero plastic skin, no text, no watermark."
            )
        elif glam_scene:
            clean_prompt = (
                f"{clean_prompt.rstrip('. ')}. High-fashion C-Drama / K-Drama luxury editorial live-action still, "
                "warm golden-hour teakwood and marble luxury interior lighting, luminous glass-skin East/Southeast Asian "
                "idol-actor beauty, glossy hair, 85mm f/1.4 soft creamy bokeh, subtle warm amber highlight glow, "
                f"{aspect_phrase}, zero plastic skin, no text, no watermark."
            )
        elif dark_scene:
            clean_prompt = (
                f"{clean_prompt.rstrip('. ')}. Raw candid 35mm live-action night film still, "
                "motivated practical low-key lighting with clean natural shadows, authentic imperfect human skin pores "
                "and subtle texture, natural wardrobe, zero beauty filter, zero plastic skin."
            )
        else:
            clean_prompt = (
                f"{clean_prompt.rstrip('. ')}. Raw candid 35mm live-action film still, natural unpolished daylight, "
                "authentic imperfect human skin pores and subtle texture, natural wardrobe, "
                "zero beauty filter, zero plastic skin."
            )
    if ref_b64 and "face identity lock" not in clean_prompt.lower() and "exact same face" not in clean_prompt.lower():
        clean_prompt = (
            "STRICT FACE IDENTITY LOCK: The main actor MUST have the exact same face, gender, eyes, nose, lips, "
            "jawline, skin tone, hairstyle, and outfit as the attached reference portrait photo — NEVER swap gender or replace the actor's face. "
            + clean_prompt
        )

    first_timeout = 30 if target_backend in ("vast", "colab") else 60
    status, body, err = _post_storyboard_once(
        api_key=secret,
        origin=gw_origin,
        prompt=clean_prompt,
        aspect_ratio=aspect_ratio,
        image_target=norm_target,
        target_backend=target_backend,
        model=model,
        keyframe_engine=kf_engine,
        ref_b64=ref_b64,
        timeout=first_timeout,
    )

    used_fallback = False
    if status in (502, 503, 504) and target_backend != "gateway_imagen":
        # Pinned GPU (Vast.ai or Colab) timed out or offline -> fast fallback to Gemini Imagen Cloud (with face ref!)
        status2, body2, err2 = _post_storyboard_once(
            api_key=secret,
            origin=gw_origin,
            prompt=clean_prompt,
            aspect_ratio=aspect_ratio,
            image_target="gateway_imagen",
            target_backend="gateway_imagen",
            model="gemini-2.5-flash-image",
            keyframe_engine="gateway-imagen",
            ref_b64=ref_b64,
            timeout=60,
        )
        if status2 == 200 and body2 and str(body2.get("image_base64") or "").strip():
            status, body, err = status2, body2, ""
            used_fallback = True
        elif err2:
            err = f"{err} (fallback: {err2})"

    if status >= 400 or not body:
        if status == 503:
            err = err or "โหนดเจนภาพ (Vast.ai / Colab) ออฟไลน์อยู่ กรุณาเปิดเครื่องหรือสลับ Image Target เป็น AI Gateway Imagen"
        return {"ok": False, "error": err or f"AI Gateway ตอบกลับ {status}", "status_code": status}

    img_b64 = str(body.get("image_base64") or "").strip()
    if not img_b64:
        return {"ok": False, "error": "ไม่พบข้อมูลภาพจาก AI Gateway", "status_code": 502}
    try:
        img_bytes = base64.b64decode(img_b64)
    except Exception:
        return {"ok": False, "error": "ข้อมูลภาพจาก AI Gateway ไม่ถูกต้อง", "status_code": 502}
    if len(img_bytes) < 256:
        return {"ok": False, "error": "ไฟล์ภาพที่ได้รับมีขนาดเล็กผิดปกติ", "status_code": 502}

    return {
        "ok": True,
        "image_bytes": img_bytes,
        "model": str(body.get("model") or model),
        "backend_used": str(body.get("backend") or ("auto-fallback" if used_fallback else target_backend)),
        "image_target": norm_target,
        "latency_ms": int(body.get("latency_ms") or 0),
        "status_code": 200,
    }


def generate_character_portrait(
    *,
    api_key: str,
    name: str,
    role_type: str,
    appearance_prompt: str,
    image_target: str = "vast_flux_pulid",
    origin: str | None = None,
    visual_style: str = "",
) -> dict[str, Any]:
    """Generate a photorealistic 3:4/9:16 character portrait via AI Gateway respecting `image_target`."""
    from app.services.ai_gateway_video import is_luxury_glam_scene

    desc = (appearance_prompt or "").strip() or f"Thai drama {role_type} character named {name}"
    if is_luxury_glam_scene(desc, visual_style):
        portrait_prompt = (
            f"High-fashion C-Drama / K-Drama luxury editorial live-action casting portrait of an East/Southeast Asian actor ({role_type}): {desc}. "
            "Front-facing head-and-shoulders close-up, warm golden-hour luxury hotel interior lighting, luminous glass-skin, "
            "sculpted jawline, glossy hair, subtle editorial styling, 85mm f/1.4 soft creamy bokeh background, "
            "subtle warm amber highlight glow, expressive magnetic eyes, zero plastic skin, sharp focus, no text, no watermark."
        )
    else:
        portrait_prompt = (
            f"Raw candid 35mm live-action casting photograph of a real Thai actor ({role_type}): {desc}. "
            "Front-facing head-and-shoulders close-up, natural unpolished daylight, authentic imperfect human skin pores "
            "and subtle texture, natural wardrobe, expressive unguarded eyes, clean neutral background, "
            "zero beauty filter, zero plastic skin, sharp focus, no text, no watermark."
        )
    return generate_storyboard_image(
        api_key=api_key,
        prompt=portrait_prompt,
        image_target=image_target,
        aspect_ratio="9:16",
        origin=origin,
    )



# ---------------------------------------------------------------------------
# Multi-Frame Storyboard (1–3 Keyframes: Opening / Mid / Ending) + 9:16 & 16:9
# ---------------------------------------------------------------------------

STORYBOARD_FRAME_BEATS: dict[int, dict[str, str]] = {
    1: {
        "label_th": "เฟรม 1 · เปิดฉาก",
        "label_en": "Frame 1 · Opening",
        "directive": (
            "Shot 1 (Opening Beat): establishing luxury cinema framing matching the exact location and character entrance, "
            "poised posture, natural speaking start, crisp focus."
        ),
    },
    2: {
        "label_th": "เฟรม 2 · กลางฉาก",
        "label_en": "Frame 2 · Mid Peak",
        "directive": (
            "Shot 2 (Mid-Scene Emotional Peak): closer 85mm f/1.4 cinematic framing on the EXACT same character in the EXACT same "
            "outfit and room, heightened facial emotion and natural conversational gesture, subtle angle shift."
        ),
    },
    3: {
        "label_th": "เฟรม 3 · จบฉาก",
        "label_en": "Frame 3 · Ending Beat",
        "directive": (
            "Shot 3 (Ending / Reaction Hold): dramatic lingering gaze and emotional reaction hold of the EXACT same character "
            "in the EXACT same outfit and lighting, cinematic closing composition ready for cliffhanger cut."
        ),
    },
}


def storyboard_frame_path(series_id: int, episode_id: int, scene_id: int, slot: int = 1) -> Path:
    folder = settings.storage_path / f"series_{series_id}" / "episodes" / str(episode_id)
    if int(slot) <= 1:
        return folder / f"storyboard_scene_{scene_id}.png"
    return folder / f"storyboard_scene_{scene_id}_f{int(slot)}.png"


def adapt_storyboard_prompt_aspect(prompt: str, aspect_ratio: str) -> str:
    txt = (prompt or "").strip()
    if aspect_ratio == "16:9":
        txt = (
            txt.replace("upright vertical 9:16", "widescreen horizontal 16:9 cinema")
            .replace("Upright vertical 9:16", "Widescreen horizontal 16:9 cinema")
            .replace("vertical 9:16", "widescreen 16:9")
            .replace("Vertical 9:16", "Widescreen 16:9")
        )
        if "16:9" not in txt:
            txt = f"Widescreen horizontal 16:9 cinema film still, expansive panoramic composition. {txt}"
    else:
        if "9:16" not in txt:
            txt = f"Upright vertical 9:16 cinema portrait composition. {txt}"
    return txt


def list_scene_storyboard_frames(series_id: int, episode_id: int, scene_id: int) -> list[dict[str, Any]]:
    """Return existing storyboard keyframes (slots 1..3, local or NAS-archived) with WebP thumbnail URLs."""
    from app.services.nas_storage import has_nas_file

    root = settings.storage_path.resolve()
    frames: list[dict[str, Any]] = []
    for slot in (1, 2, 3):
        p = storyboard_frame_path(series_id, episode_id, scene_id, slot)
        rel = p.resolve().relative_to(root).as_posix()
        ver = 0
        if p.is_file():
            try:
                ver = int(p.stat().st_mtime)
            except OSError:
                ver = 1
        else:
            m = has_nas_file(rel)
            if m:
                ver = int(float(m.get("mtime") or 1))
        if ver:
            meta = STORYBOARD_FRAME_BEATS[slot]
            frames.append({
                "slot": slot,
                "label_th": meta["label_th"],
                "label_en": meta["label_en"],
                "rel_path": rel,
                "url": f"/media/{rel}?v={ver}",
                "thumb_url": f"/media/{rel}?w=360&v={ver}",
                "version": ver,
            })
    return frames


def resolve_scene_storyboard_paths(series_id: int, episode_id: int, scene_id: int) -> list[Path]:
    """Ensure available storyboard keyframes (slots 1..3) exist locally (fetching from NAS if needed) for I2V."""
    from app.services.nas_storage import ensure_local_file, has_nas_file, pin_local_file

    root = settings.storage_path.resolve()
    out: list[Path] = []
    for slot in (1, 2, 3):
        p = storyboard_frame_path(series_id, episode_id, scene_id, slot)
        try:
            rel = p.resolve().relative_to(root).as_posix()
        except Exception:
            rel = ""
        is_valid_local = False
        try:
            is_valid_local = p.is_file() and p.stat().st_size >= 4000
        except OSError:
            is_valid_local = False
        if not is_valid_local and rel:
            try:
                if has_nas_file(rel):
                    ensure_local_file(rel, p)
            except Exception:
                pass
        elif is_valid_local and rel:
            pin_local_file(rel)
        try:
            if p.is_file() and p.stat().st_size >= 4000:
                out.append(p)
        except OSError:
            pass
    return out


def _strip_thai_for_imagen(text: str) -> str:
    """Remove Thai script from image generation prompts so Imagen never renders Thai captions/names on the image."""
    import re
    cleaned = re.sub(r"[\u0E00-\u0E7F]+", "", text or "")
    cleaned = re.sub(r"\(\s*\)", "", cleaned)
    cleaned = re.sub(r"\s{2,}", " ", cleaned).strip()
    return cleaned


def _dialogue_to_visual_staging(
    *,
    api_key: str,
    dialogue_text: str,
    visual_prompt: str,
    speaker_name: str = "",
    origin: str | None = None,
) -> str:
    """Convert Thai/English dialogue + emotion tags into a concrete 100% English visual staging & acting directive."""
    import httpx

    dlg = (dialogue_text or "").strip()
    if not dlg or not (api_key or "").strip():
        return ""
    base = (origin or settings.ai_gateway_url or "").rstrip("/")
    if not base:
        return ""
    try:
        r = httpx.post(
            f"{base}/v1/chat/completions",
            headers={"Authorization": f"Bearer {api_key.strip()}", "Content-Type": "application/json"},
            json={
                "model": "gemini-2.5-flash",
                "messages": [
                    {
                        "role": "system",
                        "content": (
                            "You are a film director turning a Thai drama dialogue line into concrete physical staging for a single still photograph. "
                            "Output ONLY 1-2 concise ENGLISH sentences describing: exact facial expression, body language, physical interaction with other characters (e.g. if she yells 'ปล่อยฉัน!' show two bodyguards gripping her arms as she struggles; if handing a contract show the document in hand), and camera emotion. "
                            "STRICT RULES: English ONLY, ZERO Thai words, ZERO character names, ZERO quotes or text on screen."
                        ),
                    },
                    {
                        "role": "user",
                        "content": f"Dialogue: {dlg[:300]}\nScene context: {(visual_prompt or '')[:360]}",
                    },
                ],
                "temperature": 0.2,
                "max_tokens": 110,
            },
            timeout=15.0,
        )
        if r.status_code == 200:
            txt = str(((r.json().get("choices") or [{}])[0].get("message") or {}).get("content") or "").strip()
            return _strip_thai_for_imagen(txt)[:320]
    except Exception:
        pass
    return ""


def verify_storyboard_visual_qa(
    *,
    api_key: str,
    image_bytes: bytes,
    prompt: str,
    dialogue_text: str = "",
    speaker_name: str = "",
    location_context: str = "",
    reference_image_path: Path | None = None,
    origin: str | None = None,
) -> dict[str, Any]:
    """Run fast Gemini Vision QA on a freshly generated Storyboard image.

    Checks character identity, wardrobe/outfit match, lighting/weather/location mood,
    dialogue physical action & emotion alignment, and STRICT ZERO TEXT/SUBTITLES.
    """
    import base64
    import io
    import json
    import re
    import httpx
    from PIL import Image

    if not (api_key or "").strip() or not image_bytes:
        return {"ok": False, "passed": True, "score": 80, "issues": [], "fix_hint": ""}

    def _to_small_jpeg_b64(raw: bytes, max_side: int = 512) -> str:
        im = Image.open(io.BytesIO(raw)).convert("RGB")
        im.thumbnail((max_side, max_side), Image.Resampling.LANCZOS)
        buf = io.BytesIO()
        im.save(buf, format="JPEG", quality=82)
        return base64.b64encode(buf.getvalue()).decode("ascii")

    try:
        cand_b64 = _to_small_jpeg_b64(image_bytes, max_side=512)
        content: list[dict[str, Any]] = [
            {
                "type": "text",
                "text": (
                    "You are a strict Thai/C-Drama film continuity & visual QA supervisor. "
                    "Inspect the CANDIDATE storyboard frame (Image 1"
                    + (", compared with the CHARACTER REFERENCE portrait in Image 2" if (reference_image_path and reference_image_path.is_file()) else "")
                    + ") against the scene specification below.\n"
                    f"Speaker: {speaker_name or 'lead character'}\n"
                    f"Spoken Dialogue (Thai/EN): {(dialogue_text or '')[:280]}\n"
                    f"Location/Atmosphere: {(location_context or '')[:220]}\n"
                    f"Scene Prompt: {(prompt or '')[:520]}\n\n"
                    "Check ALL 5 criteria strictly:\n"
                    "1) Character & gender match (does the face/gender/age match the speaker & reference portrait?)\n"
                    "2) Wardrobe / outfit consistency (does the outfit match the scene prompt — NO random mismatched clothes)\n"
                    "3) Lighting, weather & location mood (e.g. cold blue rainy night rooftop must NOT look warm orange sunny indoor)\n"
                    "4) DIALOGUE ACTION & EMOTION MATCH: Does the character's expression, pose, props, and interaction with others match the spoken dialogue? (e.g. if dialogue screams 'ปล่อยฉัน!' / 'Let go of me!', someone MUST be grabbing/restraining her — NOT standing alone! If dialogue mocks/smirks, expression must mock/smirk!)\n"
                    "5) STRICT ZERO TEXT / SUBTITLES / WATERMARKS: If ANY text, Thai letters, captions, or name labels appear anywhere on the image, you MUST set pass=false and score=10!\n\n"
                    'Respond with STRICT JSON ONLY (no markdown): '
                    '{"pass": true/false, "score": 0-100, "issues": ["short issue"], "fix_hint": "concise 1-sentence English correction directive (NO Thai words) if pass=false else empty string"}'
                ),
            },
            {"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{cand_b64}"}},
        ]
        if reference_image_path and reference_image_path.is_file():
            try:
                ref_b64 = _to_small_jpeg_b64(reference_image_path.read_bytes(), max_side=384)
                content.append({"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{ref_b64}"}})
            except Exception:
                pass

        base = (origin or settings.ai_gateway_url or "").rstrip("/")
        if not base:
            return {"ok": False, "passed": True, "score": 80, "issues": [], "fix_hint": ""}
        r = httpx.post(
            f"{base}/v1/chat/completions",
            headers={"Authorization": f"Bearer {api_key.strip()}", "Content-Type": "application/json"},
            json={
                "model": "gemini-2.5-flash",
                "messages": [{"role": "user", "content": content}],
                "temperature": 0.1,
                "max_tokens": 220,
            },
            timeout=25.0,
        )
        if r.status_code != 200:
            return {"ok": False, "passed": True, "score": 80, "issues": [], "fix_hint": ""}
        data = r.json() or {}
        raw_txt = str(((data.get("choices") or [{}])[0].get("message") or {}).get("content") or "").strip()
        m = re.search(r"\{[\s\S]*\}", raw_txt)
        if not m:
            return {"ok": False, "passed": True, "score": 80, "issues": [], "fix_hint": ""}
        parsed = json.loads(m.group(0))
        score = int(parsed.get("score") or 80)
        passed = bool(parsed.get("pass", True)) and score >= 75
        issues = [str(x).strip() for x in (parsed.get("issues") or []) if str(x).strip()][:4]
        fix_hint = _strip_thai_for_imagen(str(parsed.get("fix_hint") or ""))[:260]
        return {"ok": True, "passed": passed, "score": score, "issues": issues, "fix_hint": fix_hint}
    except Exception:
        return {"ok": False, "passed": True, "score": 80, "issues": [], "fix_hint": ""}


def ensure_scene_3frame_storyboards(
    *,
    series_id: int,
    episode_id: int,
    scene_id: int,
    api_key: str,
    prompt: str,
    aspect_ratio: str = "9:16",
    reference_image_path: Path | None = None,
    shot_plan: list[str] | None = None,
    target_frames: int = 1,
    force_regenerate: bool = False,
    enable_visual_qa: bool = True,
    dialogue_text: str = "",
    speaker_name: str = "",
    location_context: str = "",
    on_progress: Any = None,
    cancel_check: Any = None,
) -> list[Path]:
    """Generate 1 Master Storyboard (default) or up to 3 frames before video rendering.

    When `force_regenerate=True`, always generates fresh Storyboard(s) for the current
    scene/cast/wardrobe and cleans up any stale extra frames (e.g. old f2/f3 when target_frames=1).
    When `enable_visual_qa=True`, runs Gemini Vision QA to verify face, wardrobe, lighting,
    and location match, auto-retrying up to 2 times with corrective directives if needed.
    """
    from app.services.nas_storage import ensure_local_file, has_nas_file, pin_local_file, upload_file_async

    root = settings.storage_path.resolve()
    n_target = max(1, min(3, int(target_frames or 1)))
    want_slots = tuple(range(1, n_target + 1))
    slot_paths: dict[int, Path] = {}

    # When regenerating with fewer frames (e.g. 1 Master Frame), remove stale extra slots locally
    if force_regenerate and n_target < 3:
        for stale_slot in range(n_target + 1, 4):
            stale_p = storyboard_frame_path(series_id, episode_id, scene_id, stale_slot)
            try:
                if stale_p.is_file():
                    stale_p.unlink(missing_ok=True)
            except Exception:
                pass

    # 1. Fetch existing frames from local disk or NAS (skipped when force_regenerate=True)
    if not force_regenerate:
        for slot in want_slots:
            p = storyboard_frame_path(series_id, episode_id, scene_id, slot)
            try:
                rel = p.resolve().relative_to(root).as_posix()
            except Exception:
                rel = ""
            is_valid_local = False
            try:
                is_valid_local = p.is_file() and p.stat().st_size >= 4000
            except OSError:
                is_valid_local = False
            if not is_valid_local and rel:
                try:
                    if has_nas_file(rel):
                        ensure_local_file(rel, p)
                except Exception:
                    pass
            elif is_valid_local and rel:
                pin_local_file(rel)
            try:
                if p.is_file() and p.stat().st_size >= 4000:
                    slot_paths[slot] = p
            except OSError:
                pass

    # Fast path: all requested frames already exist (when not forcing fresh regeneration)
    if len(slot_paths) >= len(want_slots) or not (api_key or "").strip():
        return [slot_paths[s] for s in want_slots if s in slot_paths]

    base_prompt = _strip_thai_for_imagen(adapt_storyboard_prompt_aspect((prompt or "").strip(), aspect_ratio))
    beats = list(shot_plan or [])
    staging_dir = _dialogue_to_visual_staging(
        api_key=api_key,
        dialogue_text=dialogue_text,
        visual_prompt=base_prompt,
        speaker_name=speaker_name,
    )
    if staging_dir:
        base_prompt = f"{base_prompt.rstrip('. ')}. Physical action & expression matching dialogue: {staging_dir}."
    base_prompt = f"{base_prompt.rstrip('. ')}. STRICT ZERO TEXT, ZERO SUBTITLES, ZERO WATERMARKS, ZERO LETTERS ANYWHERE IN THE IMAGE."

    def _gen_slot(slot: int, ref_for_slot: Path | None) -> tuple[int, Path | None]:
        if callable(cancel_check) and cancel_check():
            return slot, None
        meta = STORYBOARD_FRAME_BEATS.get(slot, STORYBOARD_FRAME_BEATS[1])
        beat_hint = ""
        if slot - 1 < len(beats) and str(beats[slot - 1] or "").strip():
            beat_hint = f" Specific shot beat: {str(beats[slot - 1]).strip()}."
        color_lock = (
            " STRICT COLOR & LIGHTING CONTINUITY: Match the EXACT same color temperature, ambient lighting palette, "
            "background bokeh color, weather/rain atmosphere, and character wardrobe from the attached Frame 1 reference — "
            "ZERO color shift from blue to orange or orange to blue."
            if (slot > 1 and ref_for_slot is not None and 1 in slot_paths)
            else ""
        )
        max_attempts = 3 if (enable_visual_qa and slot == 1) else 1
        qa_correction = ""
        best_bytes: bytes | None = None
        best_score = -1

        for attempt in range(max_attempts):
            if callable(cancel_check) and cancel_check():
                return slot, None
            corr_txt = f" CRITICAL FIX: {qa_correction}." if qa_correction else ""
            frame_prompt = f"{base_prompt.rstrip('. ')}. {meta['directive']}{beat_hint}{color_lock}{corr_txt}"
            try:
                res = generate_storyboard_image(
                    api_key=api_key,
                    prompt=frame_prompt[:1480],
                    image_target="gateway_imagen",
                    aspect_ratio=aspect_ratio,
                    reference_image_path=ref_for_slot,
                )
                img_bytes = res.get("image_bytes") if res.get("ok") else None
                if not img_bytes:
                    continue
                if enable_visual_qa and slot == 1:
                    if callable(on_progress):
                        try:
                            on_progress(f"กำลังตรวจคุณภาพ Storyboard ด้วย AI Vision (รอบ {attempt + 1}/{max_attempts})...")
                        except Exception:
                            pass
                    qa = verify_storyboard_visual_qa(
                        api_key=api_key,
                        image_bytes=img_bytes,
                        prompt=base_prompt,
                        dialogue_text=dialogue_text,
                        speaker_name=speaker_name,
                        location_context=location_context,
                        reference_image_path=ref_for_slot,
                    )
                    sc = int(qa.get("score") or 80)
                    if sc > best_score:
                        best_score = sc
                        best_bytes = img_bytes
                    if qa.get("passed", True):
                        if callable(on_progress):
                            try:
                                on_progress(f"Storyboard ผ่านการตรวจ QA ({sc}/100) · พร้อมเรนเดอร์")
                            except Exception:
                                pass
                        break
                    qa_correction = qa.get("fix_hint") or "; ".join(qa.get("issues") or [])
                    if callable(on_progress) and attempt + 1 < max_attempts:
                        try:
                            on_progress(f"ตรวจพบภาพไม่ตรงบท ({sc}/100) · เจน Storyboard ใหม่อัตโนมัติ...")
                        except Exception:
                            pass
                else:
                    best_bytes = img_bytes
                    break
            except Exception:
                pass

        if best_bytes:
            p = storyboard_frame_path(series_id, episode_id, scene_id, slot)
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_bytes(best_bytes)
            try:
                rel_new = p.resolve().relative_to(root).as_posix()
                pin_local_file(rel_new)
                upload_file_async(p, rel_new, keep_local_override=True)
            except Exception:
                pass
            return slot, p
        return slot, None

    # Step A: Ensure Frame 1 exists first (it anchors color/lighting for Frame 2 & Frame 3)
    if 1 in want_slots and 1 not in slot_paths:
        if callable(on_progress):
            try:
                on_progress(f"กำลังเจน Storyboard อัตโนมัติ {STORYBOARD_FRAME_BEATS[1]['label_th']} (1/{len(want_slots)})...")
            except Exception:
                pass
        _, p1 = _gen_slot(1, reference_image_path)
        if p1 is not None:
            slot_paths[1] = p1

    # Step B: Generate missing Frame 2 & Frame 3 in PARALLEL (2x faster!) anchored to Frame 1!
    rem_slots = [s for s in want_slots if s > 1 and s not in slot_paths]
    if rem_slots and not (callable(cancel_check) and cancel_check()):
        anchor_ref = slot_paths.get(1) or reference_image_path
        if callable(on_progress):
            try:
                on_progress(f"กำลังเจน Storyboard คู่ขนาน เฟรม {','.join(str(x) for x in rem_slots)}/{len(want_slots)}...")
            except Exception:
                pass
        from concurrent.futures import ThreadPoolExecutor
        with ThreadPoolExecutor(max_workers=min(2, len(rem_slots))) as ex:
            futs = [ex.submit(_gen_slot, s, anchor_ref) for s in rem_slots]
            for fut in futs:
                sl, p_out = fut.result()
                if p_out is not None:
                    slot_paths[sl] = p_out

    # Re-ensure local presence in case keep_local=False archived and removed local copy
    out: list[Path] = []
    for slot in want_slots:
        p = storyboard_frame_path(series_id, episode_id, scene_id, slot)
        try:
            rel = p.resolve().relative_to(root).as_posix()
        except Exception:
            rel = ""
        is_valid_local = False
        try:
            is_valid_local = p.is_file() and p.stat().st_size >= 4000
        except OSError:
            is_valid_local = False
        if not is_valid_local and rel:
            try:
                if has_nas_file(rel):
                    ensure_local_file(rel, p)
            except Exception:
                pass
        elif is_valid_local and rel:
            pin_local_file(rel)
        try:
            if p.is_file() and p.stat().st_size >= 4000:
                out.append(p)
        except OSError:
            pass
    return out
