from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal
from typing import Literal

ProviderName = Literal[
    "vast_ltx_25",
    "vast_wan_22",
    "cluster_split",
    "colab_l4",
    "colab_wan21",
    "colab_wan",
    "google_veo_lite",
    "kling_omni",
    "runway_gen4",
    "google_veo_fast",
    "google_veo_standard",
]

DEFAULT_VIDEO_PROVIDER = "vast_ltx_25"
PRIMARY_VIDEO_PROVIDER_CODES: tuple[str, ...] = (
    "vast_ltx_25",
    "vast_wan_22",
    "cluster_split",
    "colab_l4",
)
OPENROUTER_VIDEO_PROVIDER_CODES: tuple[str, ...] = (
    "google_veo_lite",
    "kling_omni",
    "runway_gen4",
    "google_veo_fast",
    "google_veo_standard",
)


@dataclass(frozen=True)
class ProviderSpec:
    code: ProviderName
    display_name: str
    cost_per_sec_usd: float
    best_for: str
    supports_char_ref: bool
    native_audio: bool
    key_provider: str
    router_model: str
    allowed_durations: tuple[int, ...]


_LEGACY_COLAB_SPEC = ProviderSpec(
    code="colab_wan21",
    display_name="Colab Pro+ A100/L4 (Wan2.1 / LTX-Video · Legacy)",
    cost_per_sec_usd=0.0,
    best_for="สร้างผ่าน ai.nutthawut.dev (Colab Pro+ A100/L4 · รองรับ Multi-Shot 2–20 วิ)",
    supports_char_ref=True,
    native_audio=False,
    key_provider="ai_gateway",
    router_model="wan2.1-t2v-1.3b",
    allowed_durations=(2, 3, 4, 5, 6, 8, 10, 12, 15, 20),
)

VIDEO_PROVIDERS: dict[str, ProviderSpec] = {
    # --- Top-Tier Production Video Modes ---
    "vast_ltx_25": ProviderSpec(
        code="vast_ltx_25",
        display_name="Vast.ai LTX-2.5 (22B) + Colab Offload",
        cost_per_sec_usd=0.0,
        best_for="โหมดหลักระดับ Cinema: Vast.ai A100/5090 รัน LTX-2.5 (22B) + Colab Pro+ ช่วยแบ่งเบา B-roll",
        supports_char_ref=True,
        native_audio=False,
        key_provider="ai_gateway",
        router_model="ltx-2.5-22b",
        allowed_durations=(2, 3, 4, 5, 6, 8, 10, 12, 15, 20),
    ),
    "vast_wan_22": ProviderSpec(
        code="vast_wan_22",
        display_name="Vast.ai Wan 2.2 (I2V-14B · Face Lock)",
        cost_per_sec_usd=0.0,
        best_for="ล็อกหน้าตัวละครระดับภาพยนตร์ด้วย Wan 2.2 I2V-14B บน Vast.ai GPU",
        supports_char_ref=True,
        native_audio=False,
        key_provider="ai_gateway",
        router_model="wan2.2-i2v-14b",
        allowed_durations=(2, 3, 4, 5, 6, 8, 10, 12, 15, 20),
    ),
    "cluster_split": ProviderSpec(
        code="cluster_split",
        display_name="Split 2x Cluster (Vast.ai + Colab Pro+)",
        cost_per_sec_usd=0.0,
        best_for="เรนเดอร์คู่ขนาน 2x: Vast.ai รับฉากตัวละคร/Lip-Sync และ Colab Pro+ ช่วยเจนฉาก B-roll",
        supports_char_ref=True,
        native_audio=False,
        key_provider="ai_gateway",
        router_model="ltx-2.5-22b",
        allowed_durations=(2, 3, 4, 5, 6, 8, 10, 12, 15, 20),
    ),
    "colab_l4": ProviderSpec(
        code="colab_l4",
        display_name="Colab Pro+ A100/L4 (Wan2.1 14B / LTX-Video)",
        cost_per_sec_usd=0.0,
        best_for="รันบน Colab Pro+ A100 40GB / L4 24GB (Wan2.1 14B / LTX-Video · Multi-Shot 2–20 วิ)",
        supports_char_ref=True,
        native_audio=False,
        key_provider="ai_gateway",
        router_model="ltx-video-0.9.7",
        allowed_durations=(2, 3, 4, 5, 6, 8, 10, 12, 15, 20),
    ),
    # --- Legacy DB Compatibility Aliases ---
    "colab_wan21": _LEGACY_COLAB_SPEC,
    "colab_wan": ProviderSpec(
        code="colab_wan",
        display_name="Colab Pro+ A100/L4 (Wan2.1 / LTX-Video · Legacy)",
        cost_per_sec_usd=0.0,
        best_for="สร้างผ่าน ai.nutthawut.dev (Colab Pro+ A100/L4 · Legacy)",
        supports_char_ref=True,
        native_audio=False,
        key_provider="ai_gateway",
        router_model="wan2.1-t2v-1.3b",
        allowed_durations=(2, 3, 4, 5, 6, 8, 10, 12, 15, 20),
    ),
    # --- Optional OpenRouter Video Providers ---
    "google_veo_lite": ProviderSpec(
        code="google_veo_lite",
        display_name="Veo 3.1 Lite ผ่าน OpenRouter",
        cost_per_sec_usd=0.03,
        best_for="ฉากประกอบ ส่งผ่าน OpenRouter ไปที่ google/veo-3.1-lite",
        supports_char_ref=False,
        native_audio=False,
        key_provider="openrouter",
        router_model="google/veo-3.1-lite",
        allowed_durations=(4, 6, 8),
    ),
    "kling_omni": ProviderSpec(
        code="kling_omni",
        display_name="Runway Gen-4.5 ผ่าน OpenRouter",
        cost_per_sec_usd=0.12,
        best_for="ฉากสนทนา ส่งผ่าน OpenRouter ไปที่ runway/gen-4.5 เพื่อคุมหน้า",
        supports_char_ref=True,
        native_audio=False,
        key_provider="openrouter",
        router_model="runway/gen-4.5",
        allowed_durations=(2, 3, 4, 5, 6, 7, 8, 9, 10),
    ),
    "runway_gen4": ProviderSpec(
        code="runway_gen4",
        display_name="Runway Gen-4.5 ปิดฉาก ผ่าน OpenRouter",
        cost_per_sec_usd=0.12,
        best_for="ฉากทิ้งปมท้ายตอน ส่งผ่าน OpenRouter ไปที่ runway/gen-4.5",
        supports_char_ref=True,
        native_audio=False,
        key_provider="openrouter",
        router_model="runway/gen-4.5",
        allowed_durations=(2, 3, 4, 5, 6, 7, 8, 9, 10),
    ),
    "google_veo_fast": ProviderSpec(
        code="google_veo_fast",
        display_name="Veo 3.1 Fast ผ่าน OpenRouter",
        cost_per_sec_usd=0.08,
        best_for="ฉากที่ต้องออกเร็ว ส่งผ่าน OpenRouter ไปที่ google/veo-3.1-fast",
        supports_char_ref=False,
        native_audio=False,
        key_provider="openrouter",
        router_model="google/veo-3.1-fast",
        allowed_durations=(4, 6, 8),
    ),
    "google_veo_standard": ProviderSpec(
        code="google_veo_standard",
        display_name="Veo 3.1 ผ่าน OpenRouter",
        cost_per_sec_usd=0.20,
        best_for="ฉากเปิดเรื่องหรือไคลแมกซ์ ส่งผ่าน OpenRouter ไปที่ google/veo-3.1",
        supports_char_ref=False,
        native_audio=False,
        key_provider="openrouter",
        router_model="google/veo-3.1",
        allowed_durations=(4, 6, 8),
    ),
}


def resolve_provider_routing(provider: str) -> tuple[str, str]:
    """Map a video provider code to (video_target, video_model) routing hints."""
    code = (provider or "").strip().lower()
    if code == "vast_ltx_25":
        return "split", "ltx-2.5-22b"
    if code == "vast_wan_22":
        return "vast", "wan2.2-i2v-14b"
    if code == "cluster_split":
        return "split", "ltx-2.5-22b"
    if code == "colab_l4":
        return "colab", "ltx-video-0.9.7"
    if code in ("colab_wan21", "colab_wan"):
        return "auto", ""
    return "", ""


def recommend_scene_provider(
    scene_order: int,
    total_scenes: int,
    has_dialogue: bool,
    is_climax: bool = False,
) -> tuple[str, str, float]:
    """เลือก Video Mode อัตโนมัติ — ใช้ Vast.ai LTX-2.5 (22B) / Wan 2.2 (I2V-14B) + Colab Offload เป็นหลัก."""
    from app.config import settings

    if not settings.openrouter_enabled:
        if scene_order == 1 or is_climax:
            spec = VIDEO_PROVIDERS["vast_ltx_25"]
            return spec.code, "ฉากเปิด/ไคลแมกซ์ ใช้ Vast.ai LTX-2.5 (22B) + Colab Offload", 0.0
        if has_dialogue:
            spec = VIDEO_PROVIDERS["vast_wan_22"]
            return spec.code, "ฉากสนทนา ใช้ Vast.ai Wan 2.2 (I2V-14B · Face Lock)", 0.0
        spec = VIDEO_PROVIDERS["vast_ltx_25"]
        return spec.code, "สร้างผ่าน Vast.ai LTX-2.5 (22B) + Colab Offload", 0.0
    if scene_order == 1 or is_climax:
        spec = VIDEO_PROVIDERS["google_veo_standard"]
        reason = "ฉากเปิดเรื่องหรือไคลแมกซ์ ผ่าน OpenRouter ไปที่ Veo 3.1"
        return spec.code, reason, spec.cost_per_sec_usd
    if scene_order == total_scenes:
        spec = VIDEO_PROVIDERS["runway_gen4"]
        reason = "ฉากทิ้งปมท้ายตอน ผ่าน OpenRouter ไปที่ Runway Gen-4.5"
        return spec.code, reason, spec.cost_per_sec_usd
    if has_dialogue:
        spec = VIDEO_PROVIDERS["kling_omni"]
        reason = "ฉากสนทนา ผ่าน OpenRouter ไปที่ Runway Gen-4.5 เพื่อคุมหน้า"
        return spec.code, reason, spec.cost_per_sec_usd
    spec = VIDEO_PROVIDERS["google_veo_lite"]
    reason = "ฉากประกอบ ผ่าน OpenRouter ไปที่ Veo 3.1 Lite"
    return spec.code, reason, spec.cost_per_sec_usd


def estimate_scene_cost(provider: str, duration_sec: int) -> Decimal:
    spec = VIDEO_PROVIDERS.get(provider, VIDEO_PROVIDERS[DEFAULT_VIDEO_PROVIDER])
    return Decimal(str(round(spec.cost_per_sec_usd * max(duration_sec, 1), 4)))


def provider_choices() -> list[ProviderSpec]:
    from app.config import settings

    primary = [VIDEO_PROVIDERS[k] for k in PRIMARY_VIDEO_PROVIDER_CODES]
    if settings.openrouter_enabled:
        return primary + [VIDEO_PROVIDERS[k] for k in OPENROUTER_VIDEO_PROVIDER_CODES]
    return primary
