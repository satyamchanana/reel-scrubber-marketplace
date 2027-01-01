from __future__ import annotations

import json
import os
import shutil
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from typing import Any, Callable

from reel_scrubber.config import (
    Settings,
    normalize_owner,
    stage_config_hash,
    validate_shortcode,
)
from reel_scrubber.discoverers.business_discovery import (
    BusinessDiscoveryDiscoverer,
    MetaApiError,
    sanitize_local_shortcode,
)
from reel_scrubber.models import (
    ErrorClass,
    FrameItem,
    FrameSet,
    MetricsSnapshot,
    ReelMetadata,
    TranscriptResult,
    TranscriptSegment,
    WordTiming,
)
from reel_scrubber.processors.dossier import (
    atomic_write_text,
    format_dossier_md,
    format_transcript_md,
    rebuild_profile_index,
)
from reel_scrubber.processors.features import compute_features
from reel_scrubber.processors.frames import extract_frames
from reel_scrubber.processors.transcriber import Transcriber, probe_duration
from reel_scrubber.store import StateStore, utc_now_iso


def _load_transcript_json(path: Path) -> TranscriptResult:
    raw = json.loads(path.read_text(encoding="utf-8"))
    segs = [
        TranscriptSegment(
            start=s["start"],
            end=s["end"],
            text=s["text"],
            words=[WordTiming(**w) for w in s.get("words", [])],
        )
        for s in raw.get("segments", [])
    ]
    return TranscriptResult(
        speech=raw.get("speech", "none"),
        language=raw.get("language"),
        language_probability=raw.get("language_probability"),
        model=raw.get("model", "unknown"),
        duration_s=float(raw.get("duration_s", 0.0)),
        full_text=raw.get("full_text", ""),
        segments=segs,
    )


def _load_frames_manifest(reel_dir: Path) -> FrameSet | None:
    manifest_path = reel_dir / "frames_manifest.json"
    if not manifest_path.exists():
        return None
    raw = json.loads(manifest_path.read_text(encoding="utf-8"))
    items = [
        FrameItem(
            index=f["index"],
            timestamp_s=f["timestamp_s"],
            kind=f["kind"],
            path=reel_dir / "frames" / f["filename"],
        )
        for f in raw.get("frames", [])
    ]
    return FrameSet(
        frames=items,
        contact_sheet=reel_dir / "contact_sheet.jpg",
        all_cut_times=raw.get("all_cut_times", []),
        total_scene_cuts=int(raw.get("total_scene_cuts", 0)),
        cuts_first_3s=int(raw.get("cuts_first_3s", 0)),
    )


def _save_frames_manifest(reel_dir: Path, frame_set: FrameSet) -> None:
    payload = {
        "frames": [
            {"index": f.index, "timestamp_s": f.timestamp_s, "kind": f.kind, "filename": f.path.name}
            for f in frame_set.frames
        ],
        "all_cut_times": frame_set.all_cut_times,
        "total_scene_cuts": frame_set.total_scene_cuts,
        "cuts_first_3s": frame_set.cuts_first_3s,
    }
    atomic_write_text(reel_dir / "frames_manifest.json", json.dumps(payload, ensure_ascii=False, indent=2))


class Pipeline:
    def __init__(
        self,
        settings: Settings,
        store: StateStore,
        transcriber: Transcriber | None = None,
    ):
        self.settings = settings
        self.store = store
        self._transcriber = transcriber

    @property
    def transcriber(self) -> Transcriber:
        if self._transcriber is None:
            auto_threads = self.settings.whisper_cpu_threads or max(
                2, (os.cpu_count() or 4) // max(1, self.settings.process_workers)
            )
            self._transcriber = Transcriber(
                model_name=self.settings.whisper_model,
                vad_filter=self.settings.vad_filter,
                cpu_threads=auto_threads,
            )
        return self._transcriber

    def _reel_dir(self, owner: str, shortcode: str) -> Path:
        return self.settings.data_dir / normalize_owner(owner) / validate_shortcode(shortcode)

    def _stage_up_to_date(self, shortcode: str, stage: str, cfg_hash: str, required_file: Path | None = None) -> bool:
        st = self.store.get_stage(shortcode, stage)
        if not st or st["status"] != "done" or st["config_hash"] != cfg_hash:
            return False
        if required_file is not None and not required_file.exists():
            return False
        return True

    def process_local_reel(
        self,
        video_path: Path,
        meta: ReelMetadata,
        delete_video: bool = False,
        force: bool = False,
        rebuild_index: bool = True,
    ) -> dict[str, Any]:
        sc = validate_shortcode(meta.shortcode)
        owner = normalize_owner(meta.owner)
        meta.owner = owner
        meta.shortcode = sc
        reel_dir = self._reel_dir(owner, sc)
        reel_dir.mkdir(parents=True, exist_ok=True)
        target_video = reel_dir / "video.mp4"

        if Path(video_path).resolve() != target_video.resolve() and not target_video.exists():
            tmp_vid = reel_dir / ".video.tmp.mp4"
            shutil.copy2(video_path, tmp_vid)
            tmp_vid.replace(target_video)

        active_video = target_video if target_video.exists() else Path(video_path)
        if meta.duration_s is None and active_video.exists():
            meta.duration_s = round(probe_duration(active_video), 2)

        self.store.upsert_reel(meta, reel_dir)
        errors: list[str] = []
        ran_any = False

        tr_hash = stage_config_hash("transcribe", self.settings, language=self.settings.whisper_language)
        tr_json = reel_dir / "transcript.json"
        tr_md = reel_dir / "transcript.md"
        transcript: TranscriptResult | None = None
        need_transcribe = force or not self._stage_up_to_date(sc, "transcribe", tr_hash, tr_json)

        fr_hash = stage_config_hash("frames", self.settings)
        sheet_path = reel_dir / "contact_sheet.jpg"
        frame_set: FrameSet | None = None
        need_frames = True
        if not force and self._stage_up_to_date(sc, "frames", fr_hash, sheet_path):
            frame_set = _load_frames_manifest(reel_dir)
            need_frames = frame_set is None

        if not need_transcribe:
            transcript = _load_transcript_json(tr_json)
            self.store.replace_search_docs(sc, owner, meta.caption, transcript.segments)

        def _do_transcribe() -> TranscriptResult:
            return self.transcriber.transcribe(active_video, language=self.settings.whisper_language)

        def _do_frames() -> FrameSet:
            return extract_frames(
                active_video,
                reel_dir,
                hook_timestamps=self.settings.hook_timestamps,
                scene_threshold=self.settings.scene_threshold,
                max_frames=self.settings.max_frames,
                tile_size=self.settings.tile_size,
            )

        if need_transcribe or need_frames:
            ran_any = True
            with ThreadPoolExecutor(max_workers=2) as sub_pool:
                f_tr = sub_pool.submit(_do_transcribe) if need_transcribe else None
                f_fr = sub_pool.submit(_do_frames) if need_frames else None
                if f_tr is not None:
                    try:
                        transcript = f_tr.result()
                        atomic_write_text(tr_json, json.dumps(transcript.to_dict(), ensure_ascii=False, indent=2))
                        atomic_write_text(tr_md, format_transcript_md(transcript))
                        self.store.set_stage(sc, "transcribe", "done", tr_hash)
                        self.store.replace_search_docs(sc, owner, meta.caption, transcript.segments)
                    except Exception as exc:
                        self.store.set_stage(
                            sc, "transcribe", "failed", tr_hash, error_class=ErrorClass.TRANSIENT.value, error=str(exc), increment_attempts=True
                        )
                        errors.append(f"transcribe: {exc}")
                if f_fr is not None:
                    try:
                        frame_set = f_fr.result()
                        _save_frames_manifest(reel_dir, frame_set)
                        self.store.set_stage(sc, "frames", "done", fr_hash)
                    except Exception as exc:
                        self.store.set_stage(
                            sc, "frames", "failed", fr_hash, error_class=ErrorClass.TRANSIENT.value, error=str(exc), increment_attempts=True
                        )
                        errors.append(f"frames: {exc}")

        dos_hash = stage_config_hash("dossier", self.settings)
        if transcript is not None and frame_set is not None:
            metrics = self.store.get_latest_metrics(sc)
            med_views, med_likes = self.store.get_creator_medians(owner)
            duration_s = meta.duration_s or transcript.duration_s
            features = compute_features(transcript, frame_set, duration_s, metrics, med_views, med_likes)
            meta_payload = meta.to_dict()
            meta_payload["features"] = features.to_dict()
            if metrics:
                meta_payload["metrics"] = {
                    "fetched_at": metrics.fetched_at,
                    "views": metrics.views,
                    "likes": metrics.likes,
                    "comments": metrics.comments,
                }
            atomic_write_text(reel_dir / "metadata.json", json.dumps(meta_payload, ensure_ascii=False, indent=2))
            atomic_write_text(reel_dir / "dossier.md", format_dossier_md(meta, transcript, frame_set, features, metrics))
            self.store.set_stage(sc, "dossier", "done", dos_hash)
            if not ran_any and force:
                ran_any = True

        if delete_video and not errors:
            tr_st = self.store.get_stage(sc, "transcribe")
            fr_st = self.store.get_stage(sc, "frames")
            if tr_st and tr_st["status"] == "done" and fr_st and fr_st["status"] == "done" and target_video.exists():
                target_video.unlink()

        if rebuild_index:
            rebuild_profile_index(self.store, owner, self.settings.data_dir)

        return {
            "shortcode": sc,
            "owner": owner,
            "status": "failed" if errors else ("processed" if ran_any else "skipped"),
            "errors": errors,
            "reel_dir": str(reel_dir),
        }

    def ingest_local_folder(
        self,
        folder: Path,
        owner: str | None = None,
        delete_video: bool = False,
        progress_cb: Callable[[int, int, str, str], None] | None = None,
    ) -> dict[str, Any]:
        folder = Path(folder)
        norm_owner = normalize_owner(owner)
        videos = sorted(p for p in folder.iterdir() if p.is_file() and p.suffix.lower() in {".mp4", ".mov", ".webm", ".mkv"})
        processed = 0
        skipped = 0
        failed = 0
        results: list[dict[str, Any]] = []

        workers = max(1, self.settings.process_workers)
        with ThreadPoolExecutor(max_workers=workers) as pool:
            futs = {
                pool.submit(
                    self.process_local_reel,
                    vp,
                    ReelMetadata(shortcode=sanitize_local_shortcode(vp.stem), owner=norm_owner, source_url=str(vp)),
                    delete_video=delete_video,
                    rebuild_index=False,
                ): vp
                for vp in videos
            }
            done_n = 0
            for fut in as_completed(futs):
                res = fut.result()
                results.append(res)
                done_n += 1
                if progress_cb:
                    progress_cb(done_n, len(videos), res["shortcode"], res["status"])
                if res["status"] == "processed":
                    processed += 1
                elif res["status"] == "skipped":
                    skipped += 1
                else:
                    failed += 1

        if videos:
            rebuild_profile_index(self.store, norm_owner, self.settings.data_dir)

        status = "failed" if (failed > 0 and processed == 0 and skipped == 0) else "completed"
        return {
            "status": status,
            "owner": norm_owner,
            "total": len(videos),
            "processed": processed,
            "skipped": skipped,
            "failed": failed,
            "results": results,
        }

    def sync_business_metrics(
        self,
        username: str,
        discoverer: BusinessDiscoveryDiscoverer | None = None,
        limit: int = 50,
    ) -> dict[str, Any]:
        """Fetch official read-only captions & metrics via Meta Business Discovery API."""
        disc = discoverer or BusinessDiscoveryDiscoverer(self.settings)
        norm_owner = normalize_owner(username)
        synced = 0
        try:
            for item in disc.discover(norm_owner, limit=limit):
                reel_dir = self._reel_dir(norm_owner, item.shortcode)
                meta = ReelMetadata(
                    shortcode=item.shortcode,
                    owner=norm_owner,
                    source_url=item.source_url,
                    posted_at=item.posted_at,
                    caption=item.caption,
                    hashtags=item.hashtags,
                )
                self.store.upsert_reel(meta, reel_dir)
                self.store.record_metrics(
                    MetricsSnapshot(
                        shortcode=item.shortcode,
                        fetched_at=utc_now_iso(),
                        views=item.views,
                        likes=item.likes,
                        comments=item.comments,
                    )
                )
                self.store.replace_search_docs(item.shortcode, norm_owner, item.caption, [])
                synced += 1
        except MetaApiError as exc:
            return {"status": "failed", "owner": norm_owner, "synced": synced, "message": exc.message}

        rebuild_profile_index(self.store, norm_owner, self.settings.data_dir)
        return {"status": "completed", "owner": norm_owner, "synced": synced}

    def reprocess(self, target: str, stage: str | None = None, force: bool = True) -> dict[str, Any]:
        reel = None
        try:
            reel = self.store.get_reel(target)
        except ValueError:
            reel = None

        targets = [reel] if reel else self.store.list_reels(owner=target, limit=10_000)
        processed = 0
        failed = 0
        for row in targets:
            reel_dir = Path(row["local_dir"])
            vid = reel_dir / "video.mp4"
            if not vid.exists():
                failed += 1
                continue
            if stage in ("transcribe", "frames"):
                self.store.set_stage(row["shortcode"], stage, "pending", "")
            meta = ReelMetadata(
                shortcode=row["shortcode"],
                owner=row["owner"],
                source_url=row["source_url"] or "",
                posted_at=row["posted_at"],
                caption=row["caption"] or "",
                hashtags=row["hashtags"] or [],
                duration_s=row["duration_s"],
                audio_title=row["audio_title"],
                is_pinned=bool(row["is_pinned"]),
            )
            res = self.process_local_reel(
                vid, meta, force=(force if stage is None else False), rebuild_index=False
            )
            if res["errors"]:
                failed += 1
            else:
                processed += 1
        for o in {row["owner"] for row in targets}:
            rebuild_profile_index(self.store, o, self.settings.data_dir)
        return {"processed": processed, "failed": failed}
