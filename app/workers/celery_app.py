"""คิว Celery สำรอง เมื่อต้องการแยก worker ออกจากเว็บ.

บริการที่รันบน drama.nutthawut.dev ใช้คิวในกระบวนการของแอป
(app.workers.pipeline_tasks) เพื่อไม่ต้องพึ่ง Redis เพิ่ม
ถ้าเปิด Redis แล้ว ตั้ง REDIS_URL แล้วรัน:

    celery -A app.workers.celery_app:celery worker -l info
"""

from __future__ import annotations

import os

try:
    from celery import Celery
except ImportError:  # pragma: no cover - optional extra
    Celery = None  # type: ignore

if Celery is not None:
    celery = Celery(
        "vertical_drama",
        broker=os.getenv("REDIS_URL", "redis://127.0.0.1:6379/0"),
        backend=os.getenv("REDIS_URL", "redis://127.0.0.1:6379/0"),
    )

    @celery.task(name="drama.render_episode")
    def render_episode_task(job_id: int) -> None:
        from app.workers.pipeline_tasks import execute_job

        execute_job(job_id)
else:
    celery = None
