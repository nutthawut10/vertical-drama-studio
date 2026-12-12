from __future__ import annotations

import httpx


def check_provider(provider: str, secret: str) -> tuple[bool, str]:
    """ยิงคำขอจริงไปที่ผู้ให้บริการเพื่อตรวจว่าคีย์ใช้ได้."""
    if not secret.strip():
        return False, "ยังไม่มีคีย์"
    try:
        if provider == "openrouter":
            response = httpx.get(
                "https://openrouter.ai/api/v1/key",
                headers={"Authorization": f"Bearer {secret.strip()}"},
                timeout=20,
            )
            if response.status_code == 200:
                return True, "OpenRouter ตอบรับคีย์นี้"
            return False, f"OpenRouter ตอบ {response.status_code}"
        if provider == "ai_gateway":
            headers = {"Authorization": f"Bearer {secret.strip()}"}
            response = httpx.get(
                "https://ai.nutthawut.dev/v1/videos/status",
                headers=headers,
                timeout=20,
            )
            if response.status_code == 200:
                data = response.json() if response.content else {}
                online = data.get("online")
                node = data.get("node_name") or "colab-video-ads"
                state = "พร้อมใช้งาน" if online else "ออฟไลน์ (จะปลุกอัตโนมัติเมื่อส่งงาน)"
                return True, f"AI Gateway เชื่อมต่อได้ · {node}: {state}"
            fallback = httpx.get(
                "https://ai.nutthawut.dev/v1/models",
                headers=headers,
                timeout=20,
            )
            if fallback.status_code == 200:
                return True, "AI Gateway ตอบรับคีย์นี้ (โหมด LLM/OCR)"
            return False, f"AI Gateway ตอบ {response.status_code}"
        if provider == "gemini":
            response = httpx.get(
                "https://generativelanguage.googleapis.com/v1beta/models",
                params={"key": secret.strip()},
                timeout=20,
            )
            if response.status_code == 200:
                return True, "Gemini ตอบรับคีย์นี้"
            return False, f"Gemini ตอบ {response.status_code}"
        if provider == "claude":
            response = httpx.post(
                "https://api.anthropic.com/v1/messages",
                headers={
                    "x-api-key": secret.strip(),
                    "anthropic-version": "2023-06-01",
                    "content-type": "application/json",
                },
                json={
                    "model": "claude-3-5-haiku-latest",
                    "max_tokens": 1,
                    "messages": [{"role": "user", "content": "ok"}],
                },
                timeout=20,
            )
            if response.status_code in {200, 400}:
                # 400 จากโมเดลผิดชื่อยังแปลว่าคีย์ผ่านด่านตรวจสิทธิ์ในบางกรณี
                if response.status_code == 200:
                    return True, "Claude ตอบรับคีย์นี้"
            if response.status_code in {401, 403}:
                return False, "Claude ไม่รับคีย์นี้"
            return response.status_code == 200, f"Claude ตอบ {response.status_code}"
        if provider == "elevenlabs":
            response = httpx.get(
                "https://api.elevenlabs.io/v1/user",
                headers={"xi-api-key": secret.strip()},
                timeout=20,
            )
            if response.status_code == 200:
                return True, "ElevenLabs ตอบรับคีย์นี้"
            return False, f"ElevenLabs ตอบ {response.status_code}"
        if provider == "runway":
            response = httpx.get(
                "https://api.dev.runwayml.com/v1/tasks",
                headers={
                    "Authorization": f"Bearer {secret.strip()}",
                    "X-Runway-Version": "2024-11-06",
                },
                params={"limit": 1},
                timeout=20,
            )
            if response.status_code in {200, 404}:
                return True, "Runway ตอบรับคีย์นี้"
            return False, f"Runway ตอบ {response.status_code}"
        if provider == "youtube":
            secret = secret.strip()
            if secret.startswith("AIza"):
                response = httpx.get(
                    "https://www.googleapis.com/youtube/v3/videos",
                    params={
                        "part": "id",
                        "chart": "mostPopular",
                        "maxResults": 1,
                        "regionCode": "TH",
                        "key": secret,
                    },
                    timeout=20,
                )
                if response.status_code == 200:
                    return True, "YouTube Data API ตอบรับคีย์นี้"
                return False, f"YouTube ตอบ {response.status_code}"
            from app.services.social_publisher import resolve_google_access

            access = resolve_google_access(secret)
            if not access:
                return False, "YouTube ต้องใช้โทเคน OAuth ของช่อง"
            response = httpx.get(
                "https://www.googleapis.com/youtube/v3/channels",
                params={"part": "id", "mine": "true", "access_token": access},
                timeout=20,
            )
            if response.status_code == 200:
                return True, "YouTube ตอบรับโทเคนนี้"
            return False, f"YouTube ตอบ {response.status_code}"
        if provider == "tiktok":
            response = httpx.get(
                "https://open.tiktokapis.com/v2/user/info/",
                params={"fields": "open_id"},
                headers={"Authorization": f"Bearer {secret.strip()}"},
                timeout=20,
            )
            if response.status_code == 200:
                return True, "TikTok ตอบรับโทเคนนี้"
            return False, f"TikTok ตอบ {response.status_code}"
        if provider == "meta":
            response = httpx.get(
                "https://graph.facebook.com/v21.0/me",
                params={"fields": "id", "access_token": secret.strip()},
                timeout=20,
            )
            if response.status_code == 200:
                return True, "Meta ตอบรับโทเคนนี้"
            return False, f"Meta ตอบ {response.status_code}"
    except httpx.HTTPError as exc:
        return False, f"ติดต่อ {provider} ไม่สำเร็จ ({exc.__class__.__name__})"
    return False, "ไม่รู้จักผู้ให้บริการ"
