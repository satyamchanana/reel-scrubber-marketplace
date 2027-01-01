from __future__ import annotations

from dataclasses import asdict, dataclass, field
from enum import Enum
from pathlib import Path
from typing import Any


class ErrorClass(str, Enum):
    TRANSIENT = "transient"
    BLOCKED = "blocked"
    PERMANENT = "permanent"


@dataclass
class WordTiming:
    start: float
    end: float
    word: str


@dataclass
class TranscriptSegment:
    start: float
    end: float
    text: str
    words: list[WordTiming] = field(default_factory=list)


@dataclass
class TranscriptResult:
    speech: str  # "ok" | "none"
    language: str | None
    language_probability: float | None
    model: str
    duration_s: float
    full_text: str
    segments: list[TranscriptSegment] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class FrameItem:
    index: int
    timestamp_s: float
    kind: str  # "hook" | "scene" | "uniform"
    path: Path


@dataclass
class FrameSet:
    frames: list[FrameItem]
    contact_sheet: Path
    all_cut_times: list[float]
    total_scene_cuts: int
    cuts_first_3s: int


@dataclass
class MetricsSnapshot:
    shortcode: str
    fetched_at: str
    views: int | None = None
    likes: int | None = None
    comments: int | None = None


@dataclass
class ReelMetadata:
    shortcode: str
    owner: str
    source_url: str
    posted_at: str | None = None
    caption: str = ""
    hashtags: list[str] = field(default_factory=list)
    duration_s: float | None = None
    audio_title: str | None = None
    is_pinned: bool = False

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class DiscoveredReel:
    shortcode: str
    owner: str
    source_url: str
    posted_at: str | None = None
    caption: str = ""
    hashtags: list[str] = field(default_factory=list)
    duration_s: float | None = None
    audio_title: str | None = None
    is_pinned: bool = False
    views: int | None = None
    likes: int | None = None
    comments: int | None = None


@dataclass
class ReelFeatures:
    hook_text: str
    first_speech_s: float | None
    words_per_min: float
    cuts_per_10s: float
    cuts_first_3s: int
    vs_median: float | None
    vs_median_basis: str | None = None  # "views" | "likes" | None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)
