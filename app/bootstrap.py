from __future__ import annotations

from decimal import Decimal

from sqlalchemy import text

from app.config import settings
from app.database import Base, SessionLocal, engine
from app.models import Episode, EpisodeScene, SeriesCharacter, SeriesProject, User
from app.security import hash_password
from app.services.llm_scriptwriter import default_characters, write_season_local
from app.services.video_providers import estimate_scene_cost


def ensure_schema() -> None:
    Base.metadata.create_all(bind=engine)
    with engine.begin() as conn:
        user_cols = {row[0] for row in conn.execute(text("SHOW COLUMNS FROM users"))}
        if "username" not in user_cols:
            conn.execute(text("ALTER TABLE users ADD COLUMN username VARCHAR(64) NULL"))
            conn.execute(text("CREATE UNIQUE INDEX unique_username ON users (username)"))
        schedule_cols = {row[0] for row in conn.execute(text("SHOW COLUMNS FROM publish_schedules"))}
        if "last_error" not in schedule_cols:
            conn.execute(text("ALTER TABLE publish_schedules ADD COLUMN last_error VARCHAR(500) NULL"))
        provider_type = conn.execute(text("SHOW COLUMNS FROM user_api_keys LIKE 'provider'")).one()[1]
        if "ai_gateway" not in str(provider_type):
            conn.execute(
                text(
                    "ALTER TABLE user_api_keys MODIFY COLUMN provider "
                    "ENUM('gemini','claude','kling','runway','elevenlabs','tiktok','youtube','meta','openrouter','ai_gateway') NOT NULL"
                )
            )
        vp_type = conn.execute(text("SHOW COLUMNS FROM episode_scenes LIKE 'video_provider'")).one()[1]
        if "vast_ltx_25" not in str(vp_type):
            conn.execute(
                text(
                    "ALTER TABLE episode_scenes MODIFY COLUMN video_provider "
                    "ENUM('vast_ltx_25','vast_wan_22','cluster_split','colab_l4','colab_wan21','colab_wan',"
                    "'google_veo_lite','kling_omni','runway_gen4','google_veo_fast','google_veo_standard') "
                    "NOT NULL DEFAULT 'vast_ltx_25'"
                )
            )
        scene_cols = {row[0] for row in conn.execute(text("SHOW COLUMNS FROM episode_scenes"))}
        if "approval_status" not in scene_cols:
            conn.execute(
                text("ALTER TABLE episode_scenes ADD COLUMN approval_status VARCHAR(16) NOT NULL DEFAULT 'draft'")
            )
            conn.execute(text("UPDATE episode_scenes SET approval_status = 'approved'"))
        if "shot_plan" not in scene_cols:
            conn.execute(text("ALTER TABLE episode_scenes ADD COLUMN shot_plan TEXT NULL"))
        if "qa_notes" not in scene_cols:
            conn.execute(text("ALTER TABLE episode_scenes ADD COLUMN qa_notes VARCHAR(500) NULL"))


def ensure_owner(db) -> User | None:
    password = settings.owner_password.strip()
    username = settings.owner_username.strip().lower()
    if not password or not username:
        return None
    user = db.query(User).filter(User.username == username).one_or_none()
    if user is None:
        user = db.query(User).filter(User.email == settings.owner_email.strip().lower()).one_or_none()
    if user is None:
        user = User(
            email=settings.owner_email.strip().lower(),
            username=username,
            password_hash=hash_password(password),
            full_name=settings.admin_name,
            role="admin",
            plan_tier="studio",
            monthly_budget_usd=Decimal("100.00"),
            is_active=True,
            email_verified=True,
        )
        db.add(user)
    else:
        user.username = username
        user.role = "admin"
        user.plan_tier = "studio"
        user.is_active = True
        user.email_verified = True
        user.password_hash = hash_password(password)
        if not user.full_name:
            user.full_name = settings.admin_name
    db.commit()
    db.refresh(user)
    return user


def init_db() -> None:
    ensure_schema()
    db = SessionLocal()
    try:
        owner = ensure_owner(db)
        admin = db.query(User).filter(User.email == settings.admin_email).one_or_none()
        if admin is None and settings.admin_password:
            admin = User(
                email=settings.admin_email,
                password_hash=hash_password(settings.admin_password),
                full_name=settings.admin_name,
                role="admin",
                plan_tier="studio",
                monthly_budget_usd=Decimal("100.00"),
                is_active=True,
                email_verified=True,
            )
            db.add(admin)
            db.commit()
            db.refresh(admin)
        seed_owner = owner or admin
        if settings.seed_demo and seed_owner is not None and db.query(SeriesProject).count() == 0:
            _seed_demo(db, seed_owner)
        db.execute(text("SELECT 1"))
    finally:
        db.close()


def _seed_demo(db, admin: User) -> None:
    characters = default_characters("romance")
    synopsis, episodes = write_season_local(
        idea="สองคนที่เลิกกันไปแล้วมาเจออีกครั้งใต้ป้ายรถเมล์ตอนฝนหยุดพอดี",
        genre="romance",
        episode_count=3,
        characters=characters,
        visual_style="Cinematic Korean Vertical Drama, 8k, realistic lighting",
    )
    series = SeriesProject(
        user_id=admin.id,
        title="ฝนหยุดที่ป้ายรถเมล์",
        genre="romance",
        synopsis=synopsis,
        idea="สองคนที่เลิกกันไปแล้วมาเจออีกครั้งใต้ป้ายรถเมล์ตอนฝนหยุดพอดี",
        visual_style="Cinematic Korean Vertical Drama, 8k, realistic lighting",
        default_aspect_ratio="9:16",
        routing_mode="auto_cost_optimizer",
        target_audience="ผู้ชมซีรีย์สั้นอายุ 18-35",
        episode_target=3,
    )
    db.add(series)
    db.flush()
    char_ids: dict[str, int] = {}
    for character in characters:
        row = SeriesCharacter(
            series_id=series.id,
            name=character.name,
            role_type=character.role_type,
            appearance_prompt=character.appearance_prompt,
            voice_id=character.voice_id,
        )
        db.add(row)
        db.flush()
        char_ids[character.name] = row.id
    for draft in episodes:
        estimated = sum((estimate_scene_cost(s.video_provider, s.duration_sec) for s in draft.scenes), Decimal("0"))
        episode = Episode(
            series_id=series.id,
            episode_number=draft.episode_number,
            title=draft.title,
            cliffhanger_hook=draft.cliffhanger_hook,
            status="draft",
            estimated_cost_usd=estimated,
        )
        db.add(episode)
        db.flush()
        for scene in draft.scenes:
            db.add(
                EpisodeScene(
                    episode_id=episode.id,
                    scene_order=scene.scene_order,
                    duration_sec=scene.duration_sec,
                    camera_movement=scene.camera_movement,
                    dialogue_text=scene.dialogue_text,
                    speaker_character_id=char_ids.get(scene.speaker_name),
                    visual_prompt=scene.visual_prompt,
                    video_provider=scene.video_provider,
                    recommendation_reason=scene.recommendation_reason[:255],
                    scene_cost_usd=estimate_scene_cost(scene.video_provider, scene.duration_sec),
                    status="pending",
                )
            )
    db.commit()
