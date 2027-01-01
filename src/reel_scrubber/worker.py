from __future__ import annotations

import argparse
import os
import traceback
from pathlib import Path

from reel_scrubber.config import Settings
from reel_scrubber.pipeline import Pipeline
from reel_scrubber.store import StateStore, utc_now_iso


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="reel-scrubber-worker")
    parser.add_argument("--job-id", required=True)
    parser.add_argument("--target", required=True)
    parser.add_argument("--mode", choices=["local", "business"], default="local")
    parser.add_argument("--owner", type=str, default=None)
    parser.add_argument("--limit", type=int, default=50)
    parser.add_argument("--model", type=str, default=None)
    parser.add_argument("--data-dir", type=Path, default=None)
    args = parser.parse_args(argv)

    base = Settings.from_env(data_dir=args.data_dir)
    settings = Settings(
        data_dir=base.data_dir,
        auth_dir=base.auth_dir,
        whisper_model=args.model or base.whisper_model,
        whisper_language=base.whisper_language,
        vad_filter=base.vad_filter,
        hook_timestamps=base.hook_timestamps,
        scene_threshold=base.scene_threshold,
        max_frames=base.max_frames,
        tile_size=base.tile_size,
        meta_access_token=base.meta_access_token,
        meta_ig_user_id=base.meta_ig_user_id,
        process_workers=base.process_workers,
        whisper_cpu_threads=base.whisper_cpu_threads,
    )
    store = StateStore(settings.db_path)
    store.update_job(args.job_id, status="running", pid=os.getpid())

    def progress_cb(done: int, total: int, shortcode: str, message: str) -> None:
        store.update_job(args.job_id, done=done, total=total, current_shortcode=shortcode, message=message)

    try:
        pipe = Pipeline(settings, store)
        if args.mode == "local":
            res = pipe.ingest_local_folder(Path(args.target), owner=args.owner, progress_cb=progress_cb)
            done_count = int(res.get("processed", 0))
            final_status = res.get("status", "completed")
            msg = f"processed={done_count} skipped={res.get('skipped', 0)} failed={res.get('failed', 0)}"
        else:
            res = pipe.sync_business_metrics(args.target, limit=args.limit)
            done_count = int(res.get("synced", 0))
            final_status = res.get("status", "completed")
            msg = res.get("message", f"synced={done_count}")

        store.update_job(
            args.job_id,
            status=final_status,
            done=done_count,
            message=msg,
            finished_at=utc_now_iso(),
        )
        return 0 if final_status == "completed" else 1
    except Exception as exc:
        traceback.print_exc()
        store.update_job(args.job_id, status="failed", message=str(exc), finished_at=utc_now_iso())
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
