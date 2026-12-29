"""Domain models, enums, and API schemas."""

from __future__ import annotations

from enum import StrEnum
from typing import Any
from pydantic import BaseModel, Field, model_validator


class NonokaStatus(StrEnum):
    READY = "READY"
    NOT_INSTALLED = "NOT_INSTALLED"
    RUNTIME_INCOMPLETE = "RUNTIME_INCOMPLETE"
    CONFLICT_DESKTOP_RUNNING = "CONFLICT_DESKTOP_RUNNING"


class VideoStatus(StrEnum):
    DISCOVERED = "DISCOVERED"
    SKIPPED = "SKIPPED"
    WAITING_COOLDOWN = "WAITING_COOLDOWN"
    QUEUED_DOWNLOAD = "QUEUED_DOWNLOAD"
    DOWNLOADING = "DOWNLOADING"
    QUEUED_AI = "QUEUED_AI"
    PROCESSING_AI = "PROCESSING_AI"
    COLORING_ASS = "COLORING_ASS"
    RENDERING = "RENDERING"
    POST_PROCESSING = "POST_PROCESSING"
    PENDING_REVIEW = "PENDING_REVIEW"
    UPLOADING = "UPLOADING"
    UPLOADED = "UPLOADED"
    CLEANED = "CLEANED"
    FAILED = "FAILED"


class CleanupMode(StrEnum):
    KEEP_FOREVER = "keep_forever"
    MAX_SIZE_GB = "max_size_gb"
    MAX_AGE_DAYS = "max_age_days"
    HYBRID = "hybrid"


class PublishMode(StrEnum):
    PRIVATE = "private"
    SCHEDULED = "scheduled"
    PUBLIC = "public"


class CleanupPolicy(BaseModel):
    mode: CleanupMode = CleanupMode.KEEP_FOREVER
    max_size_gb: float = Field(default=100.0, gt=0)
    target_watermark_ratio: float = Field(default=0.85, gt=0.1, le=0.99)
    max_age_days: int = Field(default=7, ge=1)
    delete_archives: bool = False


DEFAULT_TITLE_TEMPLATE = "{prefix}{vtuber_name}｜{title_zh}"

DEFAULT_DESC_TEMPLATE = (
    "{summary}\n\n"
    "──────── 原视频信息 ────────\n"
    "原标题：{orig_title}\n"
    "原作者：{author}\n"
    "发布时间：{published_at}\n"
    "原链接：{source_url}\n\n"
    "※ 声明：本视频为转载搬运，字幕由 AI 辅助听译与自动分色生成，非人工精翻；如有错漏欢迎指正。"
)

BILIBILI_PARTITIONS: list[dict[str, object]] = [
    {"tid": 21, "name": "日常（生活）"},
    {"tid": 138, "name": "搞笑（生活）"},
    {"tid": 160, "name": "生活综合"},
    {"tid": 31, "name": "翻唱（音乐）"},
    {"tid": 130, "name": "音乐综合"},
    {"tid": 29, "name": "音乐现场"},
    {"tid": 30, "name": "VOCALOID·UTAU"},
    {"tid": 17, "name": "单机游戏"},
    {"tid": 171, "name": "电子竞技"},
    {"tid": 65, "name": "网络游戏"},
    {"tid": 136, "name": "音游"},
    {"tid": 172, "name": "手机游戏"},
    {"tid": 20, "name": "宅舞"},
    {"tid": 27, "name": "综合（动画）"},
    {"tid": 47, "name": "短片·手书"},
]


class PublishTemplateCreate(BaseModel):
    name: str = Field(min_length=1, max_length=80)
    title_prefix: str = Field(default="【AI熟肉】", max_length=32)
    title_template: str = Field(default=DEFAULT_TITLE_TEMPLATE, max_length=160)
    desc_template: str = Field(default=DEFAULT_DESC_TEMPLATE, max_length=2000)
    bili_tid: int = Field(default=21)
    bili_tags: list[str] = Field(default_factory=lambda: ["VTuber", "AI熟肉"])
    bili_season_id: int | None = Field(default=None)
    bili_section_id: int | None = Field(default=None)
    publish_mode: PublishMode = PublishMode.PRIVATE
    delay_hours: int = Field(default=8, ge=4, le=48)
    is_default: bool = Field(default=False)
    timeline_override: dict[str, Any] | None = Field(default=None)


class PublishTemplateUpdate(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=80)
    title_prefix: str | None = Field(default=None, max_length=32)
    title_template: str | None = Field(default=None, max_length=160)
    desc_template: str | None = Field(default=None, max_length=2000)
    bili_tid: int | None = None
    bili_tags: list[str] | None = None
    bili_season_id: int | None = None
    bili_section_id: int | None = None
    publish_mode: PublishMode | None = None
    delay_hours: int | None = Field(default=None, ge=4, le=48)
    is_default: bool | None = None
    timeline_override: dict[str, Any] | None = None


class PublishTemplateRecord(PublishTemplateCreate):
    id: int
    created_at: str
    updated_at: str


class SubtitlePresetCreate(BaseModel):
    name: str = Field(min_length=1, max_length=80)
    style: dict[str, Any]
    is_default: bool = False


class SubtitlePresetUpdate(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=80)
    style: dict[str, Any] | None = None
    is_default: bool | None = None


class SubtitlePresetRecord(SubtitlePresetCreate):
    id: int
    created_at: str
    updated_at: str


class VtuberCreate(BaseModel):
    name: str = Field(min_length=1, max_length=120)
    channel_id: str = Field(min_length=1, max_length=128)
    channel_url: str = Field(min_length=1, max_length=512)
    platform: str = Field(default="youtube", max_length=32)
    primary_color: str = Field(default="#FF7EB6", pattern=r"^#[0-9A-Fa-f]{6}$")
    secondary_color: str = Field(default="#E0E0E0", pattern=r"^#[0-9A-Fa-f]{6}$")
    knowledge_subject: str = Field(default="")
    badge_text: str = Field(default="", max_length=24)  # 留空则不贴角标
    bili_tid: int = Field(default=21)
    bili_tags: list[str] = Field(default_factory=lambda: ["VTuber", "AI熟肉"])
    bili_season_id: int | None = Field(default=None)
    bili_section_id: int | None = Field(default=None)
    max_auto_duration_sec: int = Field(default=2700, ge=60)
    min_auto_duration_sec: int = Field(default=0, ge=0, le=86400)
    skip_shorts: bool = Field(default=False)
    title_include_keywords: str = Field(default="", max_length=512)
    title_exclude_keywords: str = Field(default="", max_length=512)
    long_video_policy: str = Field(default="subtitle_only")
    allow_repost_confirmed: bool = Field(default=False)
    keep_forever: bool = Field(default=False)
    enabled: bool = Field(default=True)
    publish_template_id: int | None = Field(default=None)
    avatar_url: str = Field(default="", max_length=1024)  # 频道主页头像（本地缓存于 data/avatars）
    auto_upload: bool = Field(default=False)  # 成品就绪后自动按缓冲模式投稿至 B 站
    aliases: str = Field(default="", max_length=512)  # 联动检测别名/昵称（逗号分隔）

    @model_validator(mode="after")
    def _validate_duration_bounds(self) -> "VtuberCreate":
        if self.min_auto_duration_sec > 0 and self.min_auto_duration_sec > self.max_auto_duration_sec:
            raise ValueError("最短自动收录时长（秒）不能大于自动压制时长上限（秒）")
        return self


class VtuberUpdate(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=120)
    channel_url: str | None = Field(default=None, min_length=1, max_length=512)
    primary_color: str | None = Field(default=None, pattern=r"^#[0-9A-Fa-f]{6}$")
    secondary_color: str | None = Field(default=None, pattern=r"^#[0-9A-Fa-f]{6}$")
    knowledge_subject: str | None = None
    badge_text: str | None = Field(default=None, max_length=24)
    bili_tid: int | None = None
    bili_tags: list[str] | None = None
    bili_season_id: int | None = None
    bili_section_id: int | None = None
    max_auto_duration_sec: int | None = Field(default=None, ge=60)
    min_auto_duration_sec: int | None = Field(default=None, ge=0, le=86400)
    skip_shorts: bool | None = None
    title_include_keywords: str | None = Field(default=None, max_length=512)
    title_exclude_keywords: str | None = Field(default=None, max_length=512)
    long_video_policy: str | None = None
    allow_repost_confirmed: bool | None = None
    keep_forever: bool | None = None
    enabled: bool | None = None
    publish_template_id: int | None = None
    avatar_url: str | None = Field(default=None, max_length=1024)
    auto_upload: bool | None = None
    aliases: str | None = Field(default=None, max_length=512)

    @model_validator(mode="after")
    def _validate_duration_bounds(self) -> "VtuberUpdate":
        if (
            self.min_auto_duration_sec is not None
            and self.max_auto_duration_sec is not None
            and self.min_auto_duration_sec > 0
            and self.min_auto_duration_sec > self.max_auto_duration_sec
        ):
            raise ValueError("最短自动收录时长（秒）不能大于自动压制时长上限（秒）")
        return self


class VtuberRecord(VtuberCreate):
    id: int
    last_poll_at: str = ""
    last_poll_status: str = ""
    last_poll_error: str = ""
    created_at: str
    updated_at: str


class VideoRecord(BaseModel):
    id: int
    platform: str
    video_id: str
    vtuber_id: int | None = None
    title_orig: str = ""
    title_zh: str = ""
    title_zh_raw: str = ""
    desc_orig: str = ""
    desc_zh: str = ""
    summary_zh_raw: str = ""
    publish_template_id: int | None = None
    bili_tid: int | None = None
    bili_tags: list[str] | None = None
    bili_season_id: int | None = None
    bili_section_id: int | None = None
    collab_vtuber_ids: list[int] | None = None
    publish_mode: PublishMode | None = None
    delay_hours: int | None = None
    source_url: str
    published_at: str = ""
    duration_sec: int = 0
    live_status: str = ""
    status: VideoStatus = VideoStatus.DISCOVERED
    work_dir: str = ""
    nonoka_video_id: str = ""
    nonoka_task_id: str = ""
    nonoka_task_sig: str = ""
    bvid: str = ""
    keep_forever: bool = False
    priority: int = 0
    cooldown_until: str = ""
    retry_count: int = 0
    next_retry_at: str = ""
    error_msg: str = ""
    timeline_comment_status: str = ""
    timeline_comment_rpid: str = ""
    timeline_comment_reply_rpid: str = ""
    timeline_comment_error: str = ""
    timeline_chapters_status: str = ""
    timeline_chapters_error: str = ""
    timeline_queued_at: str = ""
    created_at: str
    updated_at: str


class TaskRunRecord(BaseModel):
    id: int
    video_row_id: int
    stage: str
    status: str
    progress_pct: float = 0.0
    nonoka_task_id: str = ""
    started_at: str
    finished_at: str = ""
    log_path: str = ""
    error_detail: str = ""


class VoiceprintRecord(BaseModel):
    id: int
    vtuber_id: int
    sample_path: str
    model_version: str = "wespeaker-resnet34"
    dim: int = 256
    created_at: str


class SettingsPayload(BaseModel):
    values: dict[str, Any]
