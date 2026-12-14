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
    if ref_path is None or not ref_path.is_file():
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
    norm_target, target_backend, model, kf_engine = resolve_image_route(image_target)
    from app.services.ai_gateway_video import is_dark_cinematic_scene, strip_ai_gloss

    dark_scene = is_dark_cinematic_scene(clean_prompt)
    clean_prompt = strip_ai_gloss(clean_prompt, dark_scene=dark_scene) or clean_prompt
    low_prompt = clean_prompt.lower()
    if "zero plastic skin" not in low_prompt and "raw candid 35mm" not in low_prompt:
        if dark_scene:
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
    ref_b64 = _encode_ref_portrait(reference_image_path)
    if ref_b64 and "face identity lock" not in clean_prompt.lower() and "exact same face" not in clean_prompt.lower():
        clean_prompt = (
            "STRICT FACE IDENTITY LOCK: The main actor MUST have the exact same face, eyes, nose, lips, "
            "jawline, skin tone, and hairstyle as the attached reference portrait photo — do not alter or replace their face. "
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
) -> dict[str, Any]:
    """Generate a photorealistic 3:4/9:16 character portrait via AI Gateway respecting `image_target`."""
    desc = (appearance_prompt or "").strip() or f"Thai drama {role_type} character named {name}"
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
