from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from reel_scrubber.config import Settings
from reel_scrubber.pipeline import Pipeline
from reel_scrubber.store import StateStore


def _safe_print(text: str) -> None:
    try:
        print(text)
    except UnicodeEncodeError:
        enc = sys.stdout.encoding or "utf-8"
        print(text.encode(enc, errors="replace").decode(enc, errors="replace"))


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="reel-scrubber", description="Local short-form video dossier pipeline")
    parser.add_argument("--data-dir", type=Path, default=None)
    parser.add_argument("--model", type=str, default=None, help="Whisper model (auto/tiny/base/small/medium)")
    parser.add_argument("--language", type=str, default=None)
    parser.add_argument("--workers", type=int, default=None)
    parser.add_argument("--cpu-threads", type=int, default=None)

    sub = parser.add_subparsers(dest="command", required=True)

    p_local = sub.add_parser("local", help="Process a local folder of exported videos")
    p_local.add_argument("folder", type=Path)
    p_local.add_argument("--owner", type=str, default=None)
    p_local.add_argument("--delete-video", action="store_true")

    p_biz = sub.add_parser("business-sync", help="Sync captions & metrics via official Meta Business Discovery API")
    p_biz.add_argument("username", type=str)
    p_biz.add_argument("--limit", type=int, default=50)

    p_re = sub.add_parser("reprocess", help="Re-run transcribe/frames on existing local videos")
    p_re.add_argument("target", type=str)
    p_re.add_argument("--stage", choices=["transcribe", "frames", "all"], default="all")

    sub.add_parser("status", help="Show corpus summary")
    sub.add_parser("mcp", help="Run the clean-stdout MCP stdio server")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)
    if args.command == "mcp":
        from reel_scrubber.mcp_server import run_stdio_server

        run_stdio_server(data_dir=args.data_dir)
        return 0

    base = Settings.from_env(data_dir=args.data_dir)
    settings = Settings(
        data_dir=base.data_dir,
        auth_dir=base.auth_dir,
        whisper_model=args.model or base.whisper_model,
        whisper_language=args.language if args.language is not None else base.whisper_language,
        vad_filter=base.vad_filter,
        hook_timestamps=base.hook_timestamps,
        scene_threshold=base.scene_threshold,
        max_frames=base.max_frames,
        tile_size=base.tile_size,
        meta_access_token=base.meta_access_token,
        meta_ig_user_id=base.meta_ig_user_id,
        process_workers=max(1, args.workers) if args.workers is not None else base.process_workers,
        whisper_cpu_threads=max(0, args.cpu_threads) if args.cpu_threads is not None else base.whisper_cpu_threads,
    )
    store = StateStore(settings.db_path)
    pipe = Pipeline(settings, store)

    if args.command == "local":
        if args.delete_video:
            _safe_print("WARNING: --delete-video removes video.mp4 after processing; later reprocess will not work.")
        res = pipe.ingest_local_folder(args.folder, owner=args.owner, delete_video=args.delete_video)
        _safe_print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0 if res["failed"] == 0 else 1

    if args.command == "business-sync":
        res = pipe.sync_business_metrics(args.username, limit=args.limit)
        _safe_print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0 if res.get("status") == "completed" else 1

    if args.command == "reprocess":
        stage = None if args.stage == "all" else args.stage
        res = pipe.reprocess(args.target, stage=stage, force=True)
        _safe_print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0 if res["failed"] == 0 else 1

    if args.command == "status":
        _safe_print(json.dumps({"data_dir": str(settings.data_dir), "profiles": store.list_profiles()}, ensure_ascii=False, indent=2))
        return 0

    return 1


if __name__ == "__main__":
    raise SystemExit(main())
