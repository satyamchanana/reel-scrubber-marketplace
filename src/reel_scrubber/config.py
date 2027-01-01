from __future__ import annotations

import hashlib
import json
import os
import re
from dataclasses import dataclass, field
from pathlib import Path

SHORTCODE_RE = re.compile(r"^[A-Za-z0-9_-]+$")
OWNER_RE = re.compile(r"^(?:_inbox|[a-z0-9._]{1,30})$")
DOSSIER_SCHEMA_VERSION = "v3"
DOWNLOAD_CONFIG_HASH = "static-v1"


def validate_shortcode(code: str) -> str:
    if not isinstance(code, str) or not SHORTCODE_RE.fullmatch(code):
        raise ValueError(f"Invalid shortcode: {code!r}")
    return code


def validate_owner(owner: str) -> str:
    if not isinstance(owner, str) or not OWNER_RE.fullmatch(owner) or ".." in owner:
        raise ValueError(f"Invalid creator owner handle: {owner!r}")
    return owner


def normalize_owner(owner: str | None) -> str:
    if not owner:
        return "_inbox"
    cleaned = owner.strip().lstrip("@").strip().lower()
    if not cleaned:
        return "_inbox"
    return validate_owner(cleaned)


def default_auth_dir() -> Path:
    base = os.environ.get("LOCALAPPDATA")
    root = Path(base) if base else Path.home()
    return root / "reel-scrubber"


@dataclass(frozen=True)
class Settings:
    data_dir: Path = Path("data")
    auth_dir: Path = field(default_factory=default_auth_dir)
    whisper_model: str = "base"
    whisper_language: str | None = None
    vad_filter: bool = True
    hook_timestamps: tuple[float, ...] = (0.0, 0.5, 1.0, 2.0, 3.0)
    scene_threshold: float = 0.3
    max_frames: int = 12
    tile_size: tuple[int, int] = (270, 480)
    meta_access_token: str | None = None
    meta_ig_user_id: str | None = None
    process_workers: int = 2
    whisper_cpu_threads: int = 0

    @property
    def db_path(self) -> Path:
        return self.data_dir / "state.sqlite"

    @property
    def logs_dir(self) -> Path:
        return self.data_dir / "logs"

    @property
    def lock_path(self) -> Path:
        return self.auth_dir / "ingest.lock"

    @classmethod
    def from_env(cls, data_dir: Path | None = None) -> "Settings":
        env_home = os.environ.get("REEL_SCRUBBER_HOME")
        resolved_data = (Path(data_dir) if data_dir else (Path(env_home) if env_home else Path("data"))).resolve()
        lang_raw = os.environ.get("REEL_SCRUBBER_WHISPER_LANGUAGE") or None
        return cls(
            data_dir=resolved_data,
            auth_dir=default_auth_dir(),
            whisper_model=os.environ.get("REEL_SCRUBBER_WHISPER_MODEL", "base"),
            whisper_language=lang_raw,
            meta_access_token=os.environ.get("META_ACCESS_TOKEN") or None,
            meta_ig_user_id=os.environ.get("META_IG_USER_ID") or None,
            process_workers=max(1, int(os.environ.get("REEL_SCRUBBER_WORKERS") or "2")),
            whisper_cpu_threads=max(0, int(os.environ.get("REEL_SCRUBBER_CPU_THREADS") or "0")),
        )


def _digest(payload: dict) -> str:
    raw = json.dumps(payload, sort_keys=True, ensure_ascii=True).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()[:16]


def stage_config_hash(stage: str, settings: Settings, language: str | None = None) -> str:
    if stage == "download":
        return DOWNLOAD_CONFIG_HASH
    if stage == "transcribe":
        return _digest(
            {
                "model": settings.whisper_model,
                "language": language if language is not None else settings.whisper_language,
                "vad_filter": settings.vad_filter,
            }
        )
    if stage == "frames":
        return _digest(
            {
                "hook_timestamps": list(settings.hook_timestamps),
                "scene_threshold": settings.scene_threshold,
                "max_frames": settings.max_frames,
                "tile_size": list(settings.tile_size),
            }
        )
    if stage == "dossier":
        return _digest({"schema": DOSSIER_SCHEMA_VERSION})
    raise ValueError(f"Unknown stage: {stage!r}")
