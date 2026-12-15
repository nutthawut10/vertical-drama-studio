"""Compute Engine Router, 4-Stage Production Pipeline & Vast-Primary / Colab-Offload Controller.

Production SS-Grade Pipeline (Vast.ai Primary A100 80GB / RTX 5090 32GB + Colab Pro+ Helper):
1. Character Keyframe: FLUX.1-dev + PuLID / FaceID
2. Motion (Video Gen): LTX-2.5 (22B) or Wan 2.2 (I2V-14B)
3. Voice & Lip-Sync:   ElevenLabs (Multilingual v2 / Flash v2.5) or Qwen3-TTS + LatentSync / Wan-Animate-2
4. Post-Processing:    SeedVR2 or Real-ESRGAN (1080p–4K)

Smart Offload:
- Vast.ai (Primary): Hero close-ups, dialogue scenes, Face-Lock, Lip-Sync, SeedVR2/Real-ESRGAN 4K upscale
- Colab Pro+ (Helper): B-roll, wide establishing shots, transitions, non-dialogue cutaways
"""
from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any

import httpx

from app.config import settings

VALID_BACKENDS = ("auto", "split", "vast", "colab")

VIDEO_TARGET_CHOICES: tuple[tuple[str, str], ...] = (
    ("split", "Vast.ai Primary + Colab Offload (Split 2x)"),
    ("vast", "Vast.ai Cloud GPU Only (RTX 4090 48GB / A100 / L40S)"),
    ("colab", "Colab Pro+ (A100 / L4) Only"),
    ("auto", "Auto (Vast.ai Primary -> Colab Fallback)"),
)
VALID_VIDEO_TARGETS = {k for k, _ in VIDEO_TARGET_CHOICES}

# Dedicated Vast.ai GPU Hardware Profiles (User-selectable option in Drama Studio & Queue Cluster)
VAST_GPU_PROFILES: dict[str, dict[str, Any]] = {
    "rtx_4090_48gb": {
        "label": "RTX 4090 48GB (sm_89 · Tela 720p 24fps · เร็วกว่า A100 7 เท่า · แนะนำ)",
        "short_label": "RTX 4090 48GB",
        "vast_gpu_name": "RTX 4090",
        "min_vram_gb": 44,
        "disk_gb": 130,
        "max_price_usd": 0.95,
        "recommended_video_model": "tela-minimax-h3-ref2va",
        "recommended_quality": "rtx4090_48gb_cinema",
        "recommended_image_target": "vast_flux_pulid",
        "recommended_voice_target": "elevenlabs_v2",
        "recommended_lipsync": "latentsync",
        "recommended_upscale": "realesrgan",
        "highlights": "Tela MiniMax-H3 14-step 720p 24fps (42GB budget) + FLUX.1-schnell BF16 + Wav2Lip+CodeFormer + Real-ESRGAN x2 + NVENC",
    },
    "l40s_48gb": {
        "label": "L40S 48GB ECC (sm_89 Enterprise · Tela 720p 24fps · เสถียร 99.6%)",
        "short_label": "L40S 48GB",
        "vast_gpu_name": "L40S",
        "min_vram_gb": 44,
        "disk_gb": 130,
        "max_price_usd": 1.10,
        "recommended_video_model": "tela-minimax-h3-ref2va",
        "recommended_quality": "rtx4090_48gb_cinema",
        "recommended_image_target": "vast_flux_pulid",
        "recommended_voice_target": "elevenlabs_v2",
        "recommended_lipsync": "latentsync",
        "recommended_upscale": "realesrgan",
        "highlights": "Enterprise Ada 48GB ECC + Tela MiniMax-H3 14-step 720p 24fps + FLUX.1-schnell BF16 + CodeFormer + NVENC",
    },
    "a100_80gb": {
        "label": "A100 SXM4 80GB (sm_80 · Wan 2.2 I2V-A14B Full BF16 Resident)",
        "short_label": "A100 80GB",
        "vast_gpu_name": "A100 SXM4",
        "min_vram_gb": 76,
        "disk_gb": 150,
        "max_price_usd": 1.65,
        "recommended_video_model": "wan2.2-i2v-14b",
        "recommended_quality": "a100_cinema",
        "recommended_image_target": "vast_flux_pulid",
        "recommended_voice_target": "elevenlabs_v2",
        "recommended_lipsync": "latentsync",
        "recommended_upscale": "realesrgan",
        "highlights": "Wan 2.2 I2V-A14B Full BF16 GPU-Resident (22 steps) + FLUX.1-schnell BF16 + CodeFormer + Real-ESRGAN tile=1280",
    },
    "a100_40gb": {
        "label": "A100 SXM4 40GB (sm_80 · Wan 2.2 NF4 ประหยัด)",
        "short_label": "A100 40GB",
        "vast_gpu_name": "A100 SXM4",
        "min_vram_gb": 38,
        "disk_gb": 120,
        "max_price_usd": 1.20,
        "recommended_video_model": "wan2.2-i2v-14b",
        "recommended_quality": "a100_cinema",
        "recommended_image_target": "gateway_imagen",
        "recommended_voice_target": "elevenlabs_v2",
        "recommended_lipsync": "latentsync",
        "recommended_upscale": "realesrgan",
        "highlights": "Wan 2.2 I2V-A14B NF4 + Wav2Lip+CodeFormer + Real-ESRGAN x2",
    },
}
VAST_GPU_PROFILE_CHOICES: tuple[tuple[str, str], ...] = tuple(
    (k, str(v["label"])) for k, v in VAST_GPU_PROFILES.items()
)
VALID_VAST_GPU_PROFILES = set(VAST_GPU_PROFILES.keys())

VOICE_TARGET_CHOICES: tuple[tuple[str, str], ...] = (
    ("elevenlabs_v2", "ElevenLabs Multilingual v2 (Thai Cinema)"),
    ("elevenlabs_flash", "ElevenLabs Flash v2.5 (Fast Expressive)"),
    ("qwen3_vast", "Qwen3-TTS (Vast.ai GPU Voice Clone)"),
    ("gemini_pro", "Gemini 2.5 Pro TTS (AI Gateway)"),
    ("colab_f5", "Colab F5-TTS-Thai (Colab Pro+ GPU)"),
)
VALID_VOICE_TARGETS = {k for k, _ in VOICE_TARGET_CHOICES}

IMAGE_TARGET_CHOICES: tuple[tuple[str, str], ...] = (
    ("vast_flux_pulid", "Vast.ai FLUX.1-dev + PuLID (Face Lock)"),
    ("vast_flux_faceid", "Vast.ai FLUX.1-dev + FaceID (Portrait Lock)"),
    ("gateway_imagen", "AI Gateway Gemini Imagen (Cloud)"),
    ("colab_gpu", "Colab Pro+ GPU (SDXL / FLUX)"),
)
VALID_IMAGE_TARGETS = {k for k, _ in IMAGE_TARGET_CHOICES}

VOICE_TARGET_TO_TTS_MODEL: dict[str, str] = {
    "elevenlabs_v2": "eleven_multilingual_v2",
    "elevenlabs_flash": "eleven_flash_v2_5",
    "qwen3_vast": "qwen3-tts",
    "gemini_pro": "gemini-2.5-pro-preview-tts",
    "colab_f5": "colab-f5-tts",
}
TTS_MODEL_TO_VOICE_TARGET: dict[str, str] = {
    "eleven_multilingual_v2": "elevenlabs_v2",
    "eleven_flash_v2_5": "elevenlabs_flash",
    "qwen3-tts": "qwen3_vast",
    "gemini-2.5-pro-preview-tts": "gemini_pro",
    "gemini-2.5-flash-preview-tts": "gemini_pro",
    "colab-f5-tts": "colab_f5",
}

IMAGE_TARGET_TO_KEYFRAME: dict[str, str] = {
    "vast_flux_pulid": "flux1-dev-pulid",
    "vast_flux_faceid": "flux1-dev-faceid",
    "gateway_imagen": "gateway-imagen",
    "colab_gpu": "colab-gpu",
}
KEYFRAME_TO_IMAGE_TARGET: dict[str, str] = {
    "flux1-dev-pulid": "vast_flux_pulid",
    "flux1-dev-faceid": "vast_flux_faceid",
    "gateway-imagen": "gateway_imagen",
    "colab-gpu": "colab_gpu",
}

KEYFRAME_ENGINE_CHOICES: tuple[tuple[str, str], ...] = (
    ("flux1-dev-pulid", "FLUX.1-dev + PuLID (Cinema Face Lock)"),
    ("flux1-dev-faceid", "FLUX.1-dev + FaceID (Portrait Lock)"),
    ("gateway-imagen", "AI Gateway Gemini Imagen (Cloud)"),
    ("colab-gpu", "Colab Pro+ GPU (SDXL / FLUX)"),
    ("off", "Use Uploaded Character Portrait Only"),
)
VALID_KEYFRAME_ENGINES = {k for k, _ in KEYFRAME_ENGINE_CHOICES}

VIDEO_MODEL_CHOICES: tuple[tuple[str, str], ...] = (
    ("tela-minimax-h3-ref2va", "Tela MiniMax-H3 Ref2VA (INT4 · L4/A100 Character Lock)"),
    ("tela-minimax-h3-fl2va", "Tela MiniMax-H3 FL2VA (INT4 · L4/A100 Keyframe I2V)"),
    ("ltx-2.5-22b", "LTX-2.5 (22B) — Primary Cinema Motion (Vast.ai A100/5090)"),
    ("wan2.2-i2v-14b", "Wan 2.2 (I2V-14B) — Face-Locked Character Motion"),
    ("wan2.1-i2v-14b-720p", "Wan 2.1 (I2V-14B 720P)"),
    ("ltx-video-0.9.7", "LTX-Video 0.9.7 (Colab A100/L4 Fast I2V)"),
)
VALID_VIDEO_MODELS = {k for k, _ in VIDEO_MODEL_CHOICES}

LLM_MODEL_CHOICES: tuple[tuple[str, str], ...] = (
    ("gemini-3-flash-preview", "Gemini 3 Flash Preview (Recommended · Thai Drama)"),
    ("gemini-2.5-pro", "Gemini 2.5 Pro (Deep Script & Plot)"),
    ("gemini-2.5-flash", "Gemini 2.5 Flash (Fast)"),
    ("openai/gpt-oss-120b", "GPT-OSS 120B (Groq)"),
    ("auto", "Gateway Auto Failover"),
)
VALID_LLM_MODELS = {k for k, _ in LLM_MODEL_CHOICES}

TTS_MODEL_CHOICES: tuple[tuple[str, str], ...] = (
    ("eleven_multilingual_v2", "ElevenLabs Multilingual v2 (Thai Cinema Voice)"),
    ("eleven_flash_v2_5", "ElevenLabs Flash v2.5 (Fast Expressive Thai)"),
    ("qwen3-tts", "Qwen3-TTS (Vast.ai GPU Voice Clone)"),
    ("gemini-2.5-pro-preview-tts", "Gemini 2.5 Pro TTS (Google AI)"),
    ("gemini-2.5-flash-preview-tts", "Gemini 2.5 Flash TTS (Fast)"),
    ("colab-f5-tts", "Colab F5-TTS-Thai (Colab Pro+ GPU)"),
)
VALID_TTS_MODELS = {k for k, _ in TTS_MODEL_CHOICES}

LIPSYNC_ENGINE_CHOICES: tuple[tuple[str, str], ...] = (
    ("latentsync", "LatentSync (Cinema Lip-Sync · Vast.ai)"),
    ("wan-animate-2", "Wan-Animate-2 (Full Face + Lip Animation)"),
    ("off", "Off (Skip Lip-Sync)"),
)
VALID_LIPSYNC_ENGINES = {k for k, _ in LIPSYNC_ENGINE_CHOICES}

UPSCALE_ENGINE_CHOICES: tuple[tuple[str, str], ...] = (
    ("seedvr2", "SeedVR2 (Skin & Hair Detail 1080p–4K)"),
    ("realesrgan", "Real-ESRGAN (Crisp 1080p–4K)"),
    ("off", "Off (Native 1080p FFmpeg Grade)"),
)
VALID_UPSCALE_ENGINES = {k for k, _ in UPSCALE_ENGINE_CHOICES}

UPSCALE_RES_CHOICES: tuple[tuple[str, str], ...] = (
    ("1080p", "1080p Full HD (Fast)"),
    ("4k", "4K UHD (Production Master)"),
)
VALID_UPSCALE_RES = {k for k, _ in UPSCALE_RES_CHOICES}

_VAST_CACHE: dict[str, tuple[float, dict[str, Any]]] = {}

_BROLL_HINTS = (
    "establishing", "wide shot", "aerial", "drone", "skyline", "cityscape",
    "exterior", "building", "hallway", "empty room", "rain on window",
    "b-roll", "cutaway", "insert shot", "clock", "car driving", "street",
    "landscape", "sunset", "transition", "panning across", "rooftop view",
)


def classify_scene_server(
    *,
    visual_prompt: str = "",
    dialogue_text: str = "",
    camera_movement: str = "",
    has_character_ref: bool = False,
) -> tuple[str, str]:
    """Smart Vast-Primary / Colab-Offload classifier.

    Returns (target_backend, reason):
    - `"vast"`: Hero character close-ups, dialogue/lip-sync scenes, face-locked acting
    - `"colab"`: Establishing shots, wide/aerial B-roll, cutaways, non-dialogue transitions
    """
    dlg = (dialogue_text or "").strip()
    hay = f"{visual_prompt or ''} {camera_movement or ''}".lower()
    if not dlg:
        return "colab", "Offload B-roll / No-dialogue"
    if any(k in hay for k in _BROLL_HINTS) and not any(w in hay for w in ("close-up", "closeup", "portrait", "face", "eyes")):
        return "colab", "Offload Establishing / Wide"
    if has_character_ref or len(dlg) >= 12:
        return "vast", "Hero Face-Lock + Lip-Sync"
    return "vast", "Primary Cinema Scene"


VALID_ASPECT_MODES = {"9:16", "16:9", "both"}
ASPECT_MODE_CHOICES: list[tuple[str, str, str]] = [
    ("9:16", "9:16 แนวตั้ง (TikTok / Reels / Shorts)", "Vertical 9:16 (TikTok / Reels)"),
    ("16:9", "16:9 แนวนอน (YouTube / Cinema)", "Landscape 16:9 (YouTube / Cinema)"),
    ("both", "ทั้งสองแนว 9:16 + 16:9 (Dual Format)", "Both 9:16 + 16:9 (Dual Format)"),
]


def normalize_aspect_mode(mode: str | None) -> str:
    m = str(mode or "").strip().lower()
    if m in VALID_ASPECT_MODES:
        return m
    if m in {"vertical", "portrait"}:
        return "9:16"
    if m in {"horizontal", "landscape", "wide", "widescreen"}:
        return "16:9"
    if m in {"dual", "all", "9:16+16:9"}:
        return "both"
    return "9:16"


def parse_render_aspect_mode(task_id: str | None) -> str:
    """Extract aspect_mode ('9:16' | '16:9' | 'both') encoded as `#<mode>` in celery_task_id."""
    raw = str(task_id or "").strip()
    if "#" in raw:
        tail = raw.rsplit("#", 1)[1].strip().lower()
        return normalize_aspect_mode(tail)
    return "9:16"


def parse_render_task_id(task_id: str | None) -> tuple[bool, str, str]:
    """Parse RenderJob.celery_task_id -> (is_local, quality, target_backend_override)."""
    raw = str(task_id or "").strip()
    if "#" in raw:
        raw = raw.split("#", 1)[0].strip()
    if raw == "local-preview":
        return True, "fast", "local"
    if raw.startswith("colab-gpu"):
        rest = raw.split(":", 1)[1] if ":" in raw else "a100_cinema"
        if "@" in rest:
            qual, bk = rest.split("@", 1)
            bk = bk.strip().lower()
            if bk not in VALID_BACKENDS:
                bk = ""
            return False, (qual.strip() or "a100_cinema"), bk
        return False, (rest.strip() or "a100_cinema"), ""
    return False, "ss_cinema", ""


def format_render_task_id(quality: str, backend: str = "", aspect_mode: str = "9:16") -> str:
    q = (quality or "a100_cinema").strip() or "a100_cinema"
    bk = (backend or "").strip().lower()
    am = normalize_aspect_mode(aspect_mode)
    base = f"colab-gpu:{q}@{bk}" if bk in VALID_BACKENDS else f"colab-gpu:{q}"
    return f"{base}#{am}" if am != "9:16" else base


def _prefs_path(user_id: int) -> Path:
    d = settings.storage_path / ".prefs"
    d.mkdir(parents=True, exist_ok=True)
    return d / f"compute_u{int(user_id)}.json"


def load_compute_prefs(user_id: int | None) -> dict[str, Any]:
    default = {
        "backend": "split",
        "video_target": "split",
        "voice_target": "elevenlabs_v2",
        "image_target": "vast_flux_pulid",
        "keyframe_engine": "flux1-dev-pulid",
        "video_model": "ltx-2.5-22b",
        "llm_model": "gemini-3-flash-preview",
        "tts_model": "eleven_multilingual_v2",
        "lipsync_engine": "latentsync",
        "upscale_engine": "seedvr2",
        "upscale_res": "1080p",
        "colab_offload": True,
        "upscale_4k": False,
        "aspect_mode": "9:16",
        "vast_gpu_profile": "rtx_4090_48gb",
    }
    if not user_id:
        return default
    p = _prefs_path(user_id)
    if not p.is_file():
        return default
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
        out = dict(default)
        raw_vt = str(data.get("video_target") or "").strip().lower()
        raw_bk = str(data.get("backend") or "").strip().lower()
        if raw_vt in VALID_VIDEO_TARGETS:
            out["video_target"] = raw_vt
            out["backend"] = raw_vt
        elif raw_bk in VALID_BACKENDS:
            out["backend"] = raw_bk
            out["video_target"] = raw_bk
        if str(data.get("keyframe_engine") or "").strip() in VALID_KEYFRAME_ENGINES:
            out["keyframe_engine"] = str(data["keyframe_engine"]).strip()
        if str(data.get("video_model") or "").strip() in VALID_VIDEO_MODELS:
            out["video_model"] = str(data["video_model"]).strip()
        if str(data.get("llm_model") or "").strip() in VALID_LLM_MODELS:
            out["llm_model"] = str(data["llm_model"]).strip()
        if str(data.get("tts_model") or "").strip() in VALID_TTS_MODELS:
            out["tts_model"] = str(data["tts_model"]).strip()
        raw_voice = str(data.get("voice_target") or "").strip().lower()
        if raw_voice in VALID_VOICE_TARGETS:
            out["voice_target"] = raw_voice
            if "tts_model" not in data:
                out["tts_model"] = VOICE_TARGET_TO_TTS_MODEL[raw_voice]
        else:
            out["voice_target"] = TTS_MODEL_TO_VOICE_TARGET.get(out["tts_model"], "elevenlabs_v2")
        raw_img = str(data.get("image_target") or "").strip().lower()
        if raw_img in VALID_IMAGE_TARGETS:
            out["image_target"] = raw_img
            if "keyframe_engine" not in data:
                out["keyframe_engine"] = IMAGE_TARGET_TO_KEYFRAME[raw_img]
        else:
            out["image_target"] = KEYFRAME_TO_IMAGE_TARGET.get(out["keyframe_engine"], "vast_flux_pulid")
        if str(data.get("lipsync_engine") or "").strip() in VALID_LIPSYNC_ENGINES:
            out["lipsync_engine"] = str(data["lipsync_engine"]).strip()
        if str(data.get("upscale_engine") or "").strip() in VALID_UPSCALE_ENGINES:
            out["upscale_engine"] = str(data["upscale_engine"]).strip()
        if str(data.get("upscale_res") or "").strip() in VALID_UPSCALE_RES:
            out["upscale_res"] = str(data["upscale_res"]).strip()
        if "colab_offload" in data:
            out["colab_offload"] = bool(data["colab_offload"])
        if data.get("aspect_mode"):
            out["aspect_mode"] = normalize_aspect_mode(str(data.get("aspect_mode")))
        raw_gp = str(data.get("vast_gpu_profile") or "").strip().lower()
        if raw_gp in VALID_VAST_GPU_PROFILES:
            out["vast_gpu_profile"] = raw_gp
        out["upscale_4k"] = out["upscale_res"] == "4k"
        return out
    except Exception:
        return default


def save_compute_prefs(
    user_id: int,
    backend: str | None = None,
    *,
    video_target: str | None = None,
    voice_target: str | None = None,
    image_target: str | None = None,
    keyframe_engine: str | None = None,
    video_model: str | None = None,
    llm_model: str | None = None,
    tts_model: str | None = None,
    lipsync_engine: str | None = None,
    upscale_engine: str | None = None,
    upscale_res: str | None = None,
    colab_offload: bool | None = None,
    aspect_mode: str | None = None,
    vast_gpu_profile: str | None = None,
) -> dict[str, Any]:
    cur = load_compute_prefs(user_id)
    if aspect_mode is not None:
        cur["aspect_mode"] = normalize_aspect_mode(aspect_mode)
    if vast_gpu_profile is not None and str(vast_gpu_profile).strip().lower() in VALID_VAST_GPU_PROFILES:
        cur["vast_gpu_profile"] = str(vast_gpu_profile).strip().lower()
    vt_in = str(video_target).strip().lower() if video_target is not None else ""
    bk_in = str(backend).strip().lower() if backend is not None else ""
    if vt_in in VALID_VIDEO_TARGETS:
        cur["video_target"] = vt_in
        cur["backend"] = vt_in
    elif bk_in in VALID_BACKENDS:
        cur["backend"] = bk_in
        cur["video_target"] = bk_in

    if video_model is not None and str(video_model).strip() in VALID_VIDEO_MODELS:
        cur["video_model"] = str(video_model).strip()
    if llm_model is not None and str(llm_model).strip() in VALID_LLM_MODELS:
        cur["llm_model"] = str(llm_model).strip()

    # Sync voice_target <-> tts_model cleanly (explicit voice_target wins if both passed & changed)
    voice_in = str(voice_target).strip().lower() if voice_target is not None else ""
    tts_in = str(tts_model).strip() if tts_model is not None else ""
    if voice_in in VALID_VOICE_TARGETS:
        cur["voice_target"] = voice_in
        if tts_in in VALID_TTS_MODELS and TTS_MODEL_TO_VOICE_TARGET.get(tts_in) == voice_in:
            cur["tts_model"] = tts_in
        else:
            cur["tts_model"] = VOICE_TARGET_TO_TTS_MODEL[voice_in]
    elif tts_in in VALID_TTS_MODELS:
        cur["tts_model"] = tts_in
        cur["voice_target"] = TTS_MODEL_TO_VOICE_TARGET.get(tts_in, cur["voice_target"])

    # Sync image_target <-> keyframe_engine cleanly
    img_in = str(image_target).strip().lower() if image_target is not None else ""
    kf_in = str(keyframe_engine).strip() if keyframe_engine is not None else ""
    if img_in in VALID_IMAGE_TARGETS:
        cur["image_target"] = img_in
        if kf_in in VALID_KEYFRAME_ENGINES:
            cur["keyframe_engine"] = kf_in
        elif cur.get("keyframe_engine") != "off":
            cur["keyframe_engine"] = IMAGE_TARGET_TO_KEYFRAME[img_in]
    elif kf_in in VALID_KEYFRAME_ENGINES:
        cur["keyframe_engine"] = kf_in
        if kf_in in KEYFRAME_TO_IMAGE_TARGET:
            cur["image_target"] = KEYFRAME_TO_IMAGE_TARGET[kf_in]

    if lipsync_engine is not None and str(lipsync_engine).strip() in VALID_LIPSYNC_ENGINES:
        cur["lipsync_engine"] = str(lipsync_engine).strip()
    if upscale_engine is not None and str(upscale_engine).strip() in VALID_UPSCALE_ENGINES:
        cur["upscale_engine"] = str(upscale_engine).strip()
    if upscale_res is not None and str(upscale_res).strip() in VALID_UPSCALE_RES:
        cur["upscale_res"] = str(upscale_res).strip()
    if colab_offload is not None:
        cur["colab_offload"] = bool(colab_offload)
    cur["upscale_4k"] = cur["upscale_res"] == "4k"
    _prefs_path(user_id).write_text(json.dumps(cur, ensure_ascii=False, indent=2), encoding="utf-8")
    return cur


def fetch_vast_status(ai_gateway_key: str, *, force_refresh: bool = False) -> dict[str, Any]:
    empty: dict[str, Any] = {
        "configured": False,
        "vast_online": False,
        "vast_node": None,
        "vast_gpu": None,
        "colab_online": False,
        "colab_node": None,
        "colab_gpu": None,
        "cluster_nodes": [],
        "usd_thb_rate": 34.5,
        "balance_usd": None,
        "balance_thb": None,
        "target_gpu": "A100 SXM4",
        "cheapest_offer": None,
        "instances": [],
    }
    key = (ai_gateway_key or "").strip()
    if not key:
        return empty
    ck = key[-10:]
    now = time.monotonic()
    cached = _VAST_CACHE.get(ck)
    if not force_refresh and cached and (now - cached[0]) < 15.0:
        return cached[1]
    info = dict(empty)
    fetched_ok = False
    try:
        r = httpx.get(
            f"{settings.ai_gateway_url.rstrip('/')}/v1/vast/status",
            headers={"Authorization": f"Bearer {key}"},
            timeout=10,
        )
        if r.status_code == 200 and r.content:
            body = r.json()
            fx = float(body.get("usd_thb_rate") or 34.5)
            bal = body.get("balance_usd")
            bal_f = round(float(bal), 2) if bal is not None else None
            cheapest = body.get("cheapest_offer")
            if isinstance(cheapest, dict) and cheapest.get("dph_total") is not None:
                try:
                    dph = float(cheapest["dph_total"])
                    cheapest = {**cheapest, "dph_thb": round(dph * fx, 1)}
                except Exception:
                    pass
            info = {
                "configured": bool(body.get("configured")),
                "vast_online": bool(body.get("vast_online")),
                "vast_node": body.get("vast_node"),
                "vast_gpu": body.get("vast_gpu"),
                "colab_online": bool(body.get("colab_online")),
                "colab_node": body.get("colab_node"),
                "colab_gpu": body.get("colab_gpu"),
                "cluster_nodes": list(body.get("cluster_nodes") or []),
                "usd_thb_rate": fx,
                "balance_usd": bal_f,
                "balance_thb": round(bal_f * fx, 0) if bal_f is not None else None,
                "target_gpu": str(body.get("target_gpu") or "A100 SXM4"),
                "cheapest_offer": cheapest,
                "instances": list(body.get("instances") or []),
            }
            fetched_ok = True
    except Exception:
        pass
    if fetched_ok:
        _VAST_CACHE[ck] = (now, info)
    return info


def launch_vast_cheapest(ai_gateway_key: str, gpu_name: str = "") -> tuple[bool, str]:
    key = (ai_gateway_key or "").strip()
    if not key:
        return False, "ยังไม่ได้ตั้งค่าคีย์ AI Gateway"
    payload = {}
    if gpu_name.strip():
        payload["gpu_name"] = gpu_name.strip()
    try:
        r = httpx.post(
            f"{settings.ai_gateway_url.rstrip('/')}/v1/vast/launch-cheapest",
            headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json"},
            json=payload,
            timeout=35,
        )
        _VAST_CACHE.pop(key[-10:], None)
        if r.status_code == 200:
            d = r.json()
            offer = d.get("offer") or {}
            gpu = offer.get("gpu_name") or "GPU"
            dph = offer.get("dph_total") or 0
            return True, f"เปิดเครื่อง Vast.ai ({gpu} · ${float(dph):.2f}/ชม.) แล้ว กำลังติดตั้ง Worker อัตโนมัติ (~2–3 นาที)"
        detail = ""
        try:
            detail = str((r.json() or {}).get("detail") or "")
        except Exception:
            pass
        return False, detail or f"เปิดเครื่อง Vast.ai ไม่สำเร็จ (HTTP {r.status_code})"
    except Exception as exc:
        return False, f"เชื่อมต่อ AI Gateway ไม่สำเร็จ ({exc.__class__.__name__})"


def control_vast_instance(ai_gateway_key: str, instance_id: int, action: str) -> tuple[bool, str]:
    key = (ai_gateway_key or "").strip()
    if not key:
        return False, "ยังไม่ได้ตั้งค่าคีย์ AI Gateway"
    act = (action or "").strip().lower()
    if act not in ("start", "stop", "destroy"):
        return False, "คำสั่งไม่ถูกต้อง"
    try:
        r = httpx.post(
            f"{settings.ai_gateway_url.rstrip('/')}/v1/vast/instances/{int(instance_id)}/action",
            headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json"},
            json={"action": act},
            timeout=25,
        )
        _VAST_CACHE.pop(key[-10:], None)
        if r.status_code == 200:
            labels = {"start": "สั่งเปิดเครื่อง", "stop": "สั่งหยุดเครื่อง", "destroy": "สั่งทำลายเครื่อง"}
            return True, f"{labels[act]} Vast.ai #{instance_id} เรียบร้อยแล้ว"
        return False, f"สั่ง {act} เครื่อง #{instance_id} ไม่สำเร็จ (HTTP {r.status_code})"
    except Exception as exc:
        return False, f"เชื่อมต่อ AI Gateway ไม่สำเร็จ ({exc.__class__.__name__})"
