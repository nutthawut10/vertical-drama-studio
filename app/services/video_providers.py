from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal
from typing import Literal

ProviderName = Literal[
    "google_veo_lite",
    "kling_omni",
    "runway_gen4",
    "google_veo_fast",
    "google_veo_standard",
]


@dataclass(frozen=True)
class ProviderSpec:
    code: ProviderName
    display_name: str
    cost_per_sec_usd: float
    best_for: str
    supports_char_ref: bool
    native_audio: bool
    key_provider: str


VIDEO_PROVIDERS: dict[str, ProviderSpec] = {
    "google_veo_lite": ProviderSpec(
        code="google_veo_lite",
        display_name="Google Veo 3.1 Lite",
        cost_per_sec_usd=0.06,
        best_for="ฉากบรรยากาศ B-roll หรือดราฟต์เช็กจังหวะ",
        supports_char_ref=False,
        native_audio=False,
        key_provider="gemini",
    ),
    "kling_omni": ProviderSpec(
        code="kling_omni",
        display_name="Kling AI Omni",
        cost_per_sec_usd=0.11,
        best_for="ฉากสนทนาที่ต้องล็อกหน้าตัวละคร",
        supports_char_ref=True,
        native_audio=False,
        key_provider="kling",
    ),
    "runway_gen4": ProviderSpec(
        code="runway_gen4",
        display_name="Runway Gen-4 Turbo",
        cost_per_sec_usd=0.12,
        best_for="ฉากดราม่าและการเคลื่อนกล้อง",
        supports_char_ref=True,
        native_audio=False,
        key_provider="runway",
    ),
    "google_veo_fast": ProviderSpec(
        code="google_veo_fast",
        display_name="Google Veo 3.1 Fast",
        cost_per_sec_usd=0.20,
        best_for="ฉากที่ต้องการเสียงบรรยากาศในตัว",
        supports_char_ref=False,
        native_audio=True,
        key_provider="gemini",
    ),
    "google_veo_standard": ProviderSpec(
        code="google_veo_standard",
        display_name="Google Veo 3.1 Standard",
        cost_per_sec_usd=0.45,
        best_for="ฉากเปิด 5 วินาทีแรกและฉากไคลแมกซ์",
        supports_char_ref=False,
        native_audio=True,
        key_provider="gemini",
    ),
}


def recommend_scene_provider(
    scene_order: int,
    total_scenes: int,
    has_dialogue: bool,
    is_climax: bool = False,
) -> tuple[str, str, float]:
    """เลือก Video API ที่คุ้มค่าที่สุดอัตโนมัติ (Auto-Cost Optimizer)."""
    if scene_order == 1 or is_climax:
        spec = VIDEO_PROVIDERS["google_veo_standard"]
        reason = "ฉากเปิดเรื่องหรือไคลแมกซ์ ใช้ Veo 3.1 Standard เพื่อหยุดนิ้วคนดู"
        return spec.code, reason, spec.cost_per_sec_usd
    if scene_order == total_scenes:
        spec = VIDEO_PROVIDERS["runway_gen4"]
        reason = "ฉากทิ้งปมท้ายตอน ใช้ Runway Gen-4 คุมสีหน้าและปิดฉาก"
        return spec.code, reason, spec.cost_per_sec_usd
    if has_dialogue:
        spec = VIDEO_PROVIDERS["kling_omni"]
        reason = "ฉากสนทนา ใช้ Kling Omni เพื่อล็อกหน้าตัวละครไม่ให้เพี้ยน"
        return spec.code, reason, spec.cost_per_sec_usd
    spec = VIDEO_PROVIDERS["google_veo_lite"]
    reason = "ฉากประกอบ ใช้ Veo 3.1 Lite เพื่อประหยัดงบ"
    return spec.code, reason, spec.cost_per_sec_usd


def estimate_scene_cost(provider: str, duration_sec: int) -> Decimal:
    spec = VIDEO_PROVIDERS.get(provider, VIDEO_PROVIDERS["kling_omni"])
    return Decimal(str(round(spec.cost_per_sec_usd * max(duration_sec, 1), 4)))


def provider_choices() -> list[ProviderSpec]:
    return list(VIDEO_PROVIDERS.values())
