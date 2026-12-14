from __future__ import annotations

import json
from datetime import datetime
from decimal import Decimal

from sqlalchemy import (
    Boolean,
    DateTime,
    Enum,
    ForeignKey,
    Integer,
    Numeric,
    String,
    Text,
    UniqueConstraint,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.database import Base


def _enum(name: str, *values: str) -> Enum:
    return Enum(*values, name=name, native_enum=True)


class User(Base):
    __tablename__ = "users"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    email: Mapped[str] = mapped_column(String(255), unique=True, nullable=False)
    username: Mapped[str | None] = mapped_column(String(64), unique=True, nullable=True)
    password_hash: Mapped[str] = mapped_column(String(255), nullable=False)
    full_name: Mapped[str] = mapped_column(String(150), nullable=False)
    role: Mapped[str] = mapped_column(_enum("user_role", "user", "admin"), default="user")
    plan_tier: Mapped[str] = mapped_column(_enum("plan_tier", "free", "creator", "studio"), default="free")
    monthly_budget_usd: Mapped[Decimal] = mapped_column(Numeric(10, 2), default=Decimal("100.00"))
    is_active: Mapped[bool] = mapped_column(Boolean, default=True)
    email_verified: Mapped[bool] = mapped_column(Boolean, default=False)
    google_sub: Mapped[str | None] = mapped_column(String(64), nullable=True)
    reset_token: Mapped[str | None] = mapped_column(String(128), nullable=True)
    reset_expires: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)

    api_keys: Mapped[list[ApiKey]] = relationship(back_populates="user", cascade="all, delete-orphan")
    series: Mapped[list[SeriesProject]] = relationship(back_populates="owner", cascade="all, delete-orphan")


class ApiKey(Base):
    __tablename__ = "user_api_keys"
    __table_args__ = (UniqueConstraint("user_id", "provider", name="unique_user_provider"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"))
    provider: Mapped[str] = mapped_column(
        _enum(
            "api_provider",
            "gemini",
            "claude",
            "kling",
            "runway",
            "elevenlabs",
            "tiktok",
            "youtube",
            "meta",
            "openrouter",
            "ai_gateway",
        )
    )
    encrypted_key: Mapped[str] = mapped_column(Text, nullable=False)
    is_valid: Mapped[bool] = mapped_column(Boolean, default=True)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)

    user: Mapped[User] = relationship(back_populates="api_keys")


class SeriesProject(Base):
    __tablename__ = "series_projects"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"))
    title: Mapped[str] = mapped_column(String(255), nullable=False)
    genre: Mapped[str] = mapped_column(String(100), nullable=False)
    synopsis: Mapped[str | None] = mapped_column(Text, nullable=True)
    visual_style: Mapped[str] = mapped_column(
        String(150),
        default="Cinematic Korean Vertical Drama, 8k, realistic lighting",
    )
    default_aspect_ratio: Mapped[str] = mapped_column(_enum("aspect_ratio", "9:16", "4:5", "16:9"), default="9:16")
    routing_mode: Mapped[str] = mapped_column(
        _enum("routing_mode", "auto_cost_optimizer", "manual"),
        default="auto_cost_optimizer",
    )
    target_audience: Mapped[str] = mapped_column(String(150), default="ผู้ชมซีรีย์สั้นอายุ 18-35")
    episode_target: Mapped[int] = mapped_column(Integer, default=10)
    idea: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)

    owner: Mapped[User] = relationship(back_populates="series")
    characters: Mapped[list[SeriesCharacter]] = relationship(back_populates="series", cascade="all, delete-orphan")
    episodes: Mapped[list[Episode]] = relationship(back_populates="series", cascade="all, delete-orphan")


class SeriesCharacter(Base):
    __tablename__ = "series_characters"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    series_id: Mapped[int] = mapped_column(ForeignKey("series_projects.id", ondelete="CASCADE"))
    name: Mapped[str] = mapped_column(String(100), nullable=False)
    role_type: Mapped[str] = mapped_column(
        _enum("role_type", "protagonist", "antagonist", "supporting"),
        default="protagonist",
    )
    appearance_prompt: Mapped[str] = mapped_column(Text, nullable=False)
    voice_id: Mapped[str] = mapped_column(String(100), default="th-TH-PremwadeeNeural")
    reference_image_path: Mapped[str | None] = mapped_column(String(500), nullable=True)

    series: Mapped[SeriesProject] = relationship(back_populates="characters")


class Episode(Base):
    __tablename__ = "episodes"
    __table_args__ = (UniqueConstraint("series_id", "episode_number", name="unique_series_episode"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    series_id: Mapped[int] = mapped_column(ForeignKey("series_projects.id", ondelete="CASCADE"))
    episode_number: Mapped[int] = mapped_column(Integer, nullable=False)
    title: Mapped[str] = mapped_column(String(255), nullable=False)
    cliffhanger_hook: Mapped[str | None] = mapped_column(Text, nullable=True)
    status: Mapped[str] = mapped_column(
        _enum("episode_status", "draft", "queued", "rendering", "ready", "published", "failed"),
        default="draft",
    )
    estimated_cost_usd: Mapped[Decimal] = mapped_column(Numeric(10, 4), default=Decimal("0"))
    actual_cost_usd: Mapped[Decimal] = mapped_column(Numeric(10, 4), default=Decimal("0"))
    final_video_9_16: Mapped[str | None] = mapped_column(String(500), nullable=True)
    final_video_4_5: Mapped[str | None] = mapped_column(String(500), nullable=True)
    final_video_16_9: Mapped[str | None] = mapped_column(String(500), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)

    series: Mapped[SeriesProject] = relationship(back_populates="episodes")
    scenes: Mapped[list[EpisodeScene]] = relationship(back_populates="episode", cascade="all, delete-orphan")
    jobs: Mapped[list[RenderJob]] = relationship(back_populates="episode", cascade="all, delete-orphan")
    schedules: Mapped[list[PublishSchedule]] = relationship(back_populates="episode", cascade="all, delete-orphan")


class EpisodeScene(Base):
    __tablename__ = "episode_scenes"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    episode_id: Mapped[int] = mapped_column(ForeignKey("episodes.id", ondelete="CASCADE"))
    scene_order: Mapped[int] = mapped_column(Integer, nullable=False)
    duration_sec: Mapped[int] = mapped_column(Integer, default=6)
    camera_movement: Mapped[str | None] = mapped_column(String(100), nullable=True)
    dialogue_text: Mapped[str | None] = mapped_column(Text, nullable=True)
    speaker_character_id: Mapped[int | None] = mapped_column(
        ForeignKey("series_characters.id", ondelete="SET NULL"),
        nullable=True,
    )
    visual_prompt: Mapped[str] = mapped_column(Text, nullable=False)
    video_provider: Mapped[str] = mapped_column(
        _enum(
            "video_provider",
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
        ),
        default="vast_ltx_25",
    )
    recommendation_reason: Mapped[str | None] = mapped_column(String(255), nullable=True)
    scene_cost_usd: Mapped[Decimal] = mapped_column(Numeric(10, 4), default=Decimal("0"))
    clip_path: Mapped[str | None] = mapped_column(String(500), nullable=True)
    audio_path: Mapped[str | None] = mapped_column(String(500), nullable=True)
    render_note: Mapped[str | None] = mapped_column(String(255), nullable=True)
    approval_status: Mapped[str] = mapped_column(String(16), default="draft", nullable=False)
    shot_plan: Mapped[str | None] = mapped_column(Text, nullable=True)
    qa_notes: Mapped[str | None] = mapped_column(String(500), nullable=True)
    status: Mapped[str] = mapped_column(
        _enum("scene_status", "pending", "generating", "completed", "failed"),
        default="pending",
    )

    episode: Mapped[Episode] = relationship(back_populates="scenes")
    speaker: Mapped[SeriesCharacter | None] = relationship()

    @property
    def shot_plan_data(self) -> dict | None:
        if not self.shot_plan:
            return None
        try:
            data = json.loads(self.shot_plan)
        except (TypeError, ValueError):
            return None
        return data if isinstance(data, dict) else None


class RenderJob(Base):
    __tablename__ = "render_jobs"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    episode_id: Mapped[int] = mapped_column(ForeignKey("episodes.id", ondelete="CASCADE"))
    celery_task_id: Mapped[str | None] = mapped_column(String(255), nullable=True)
    current_step: Mapped[str] = mapped_column(String(100), default="queued")
    progress_percent: Mapped[int] = mapped_column(Integer, default=0)
    retry_count: Mapped[int] = mapped_column(Integer, default=0)
    target_scene_id: Mapped[int | None] = mapped_column(Integer, nullable=True)
    error_log: Mapped[str | None] = mapped_column(Text, nullable=True)
    started_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    completed_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)

    episode: Mapped[Episode] = relationship(back_populates="jobs")


class PublishSchedule(Base):
    __tablename__ = "publish_schedules"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    episode_id: Mapped[int] = mapped_column(ForeignKey("episodes.id", ondelete="CASCADE"))
    platform: Mapped[str] = mapped_column(
        _enum("social_platform", "tiktok", "youtube_shorts", "instagram_reels", "facebook_reels")
    )
    scheduled_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    caption: Mapped[str | None] = mapped_column(Text, nullable=True)
    pinned_comment: Mapped[str | None] = mapped_column(Text, nullable=True)
    publish_status: Mapped[str] = mapped_column(
        _enum("publish_status", "scheduled", "publishing", "published", "failed"),
        default="scheduled",
    )
    platform_post_url: Mapped[str | None] = mapped_column(String(500), nullable=True)
    views_count: Mapped[int] = mapped_column(Integer, default=0)
    completion_rate: Mapped[Decimal] = mapped_column(Numeric(5, 2), default=Decimal("0"))
    subscribers_gained: Mapped[int] = mapped_column(Integer, default=0)
    last_error: Mapped[str | None] = mapped_column(String(500), nullable=True)

    episode: Mapped[Episode] = relationship(back_populates="schedules")
