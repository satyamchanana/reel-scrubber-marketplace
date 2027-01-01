from __future__ import annotations

import os
import subprocess
import sys
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

from reel_scrubber.config import Settings, normalize_owner, validate_shortcode
from reel_scrubber.store import StateStore


@dataclass
class ServerContext:
    settings: Settings
    store: StateStore


def create_server_context(data_dir: Path | None = None) -> ServerContext:
    settings = Settings.from_env(data_dir=data_dir)
    store = StateStore(settings.db_path)
    store.mark_orphaned_jobs_interrupted()
    return ServerContext(settings=settings, store=store)


def start_ingest_impl(
    ctx: ServerContext,
    target: str,
    mode: str = "local",
    owner: str | None = None,
    limit: int = 50,
    model: str | None = None,
    popen_fn: Callable[..., Any] = subprocess.Popen,
) -> dict[str, Any]:
    if mode not in ("local", "business"):
        return {"error": f"Unsupported mode: {mode!r}. Use 'local' or 'business'."}
    job_id = uuid.uuid4().hex[:12]
    ctx.settings.logs_dir.mkdir(parents=True, exist_ok=True)
    log_path = ctx.settings.logs_dir / f"{job_id}.log"
    ctx.store.create_job(job_id, target=target, mode=mode, log_path=log_path, pid=None)

    cmd = [
        sys.executable,
        "-m",
        "reel_scrubber.worker",
        "--job-id",
        job_id,
        "--target",
        target,
        "--mode",
        mode,
        "--limit",
        str(limit),
        "--data-dir",
        str(ctx.settings.data_dir),
    ]
    if owner:
        cmd.extend(["--owner", owner])
    if model:
        cmd.extend(["--model", model])

    env = os.environ.copy()
    env["PYTHONUTF8"] = "1"
    with open(log_path, "a", encoding="utf-8") as log_file:
        proc = popen_fn(
            cmd,
            stdout=log_file,
            stderr=subprocess.STDOUT,
            stdin=subprocess.DEVNULL,
            env=env,
        )
    ctx.store.update_job(job_id, pid=proc.pid, status="running")
    return {"job_id": job_id, "status": "running", "log_path": str(log_path)}


def job_status_impl(ctx: ServerContext, job_id: str) -> dict[str, Any]:
    job = ctx.store.get_job(job_id)
    if not job:
        return {"error": f"Unknown job_id: {job_id}"}
    return {"job": job}


def cancel_job_impl(ctx: ServerContext, job_id: str) -> dict[str, Any]:
    job = ctx.store.get_job(job_id)
    if not job:
        return {"error": f"Unknown job_id: {job_id}"}
    ctx.store.request_cancel(job_id)
    return {"job_id": job_id, "cancel_requested": True}


def list_profiles_impl(ctx: ServerContext) -> dict[str, Any]:
    return {"profiles": ctx.store.list_profiles()}


def list_reels_impl(
    ctx: ServerContext,
    creator: str | None = None,
    sort: str = "vs_median",
    limit: int = 50,
    offset: int = 0,
) -> dict[str, Any]:
    try:
        rows = ctx.store.list_reels(owner=creator, sort=sort, limit=limit, offset=offset)
    except ValueError as exc:
        return {"error": str(exc)}
    return {
        "reels": [
            {
                "shortcode": r["shortcode"],
                "owner": r["owner"],
                "posted_at": r["posted_at"],
                "views": r["views"],
                "likes": r["likes"],
                "vs_median": r["vs_median"],
                "duration_s": r["duration_s"],
                "caption_preview": (r["caption"] or "")[:80],
            }
            for r in rows
        ]
    }


def search_impl(ctx: ServerContext, query: str, creator: str | None = None, limit: int = 20) -> dict[str, Any]:
    return {"results": ctx.store.search(query=query, owner=creator, limit=limit)}


def _safe_reel_dir(ctx: ServerContext, reel: dict[str, Any]) -> Path | None:
    reel_dir = Path(reel["local_dir"]).resolve()
    data_root = ctx.settings.data_dir.resolve()
    if not reel_dir.is_relative_to(data_root):
        return None
    return reel_dir


def get_dossier_impl(ctx: ServerContext, shortcode: str) -> dict[str, Any]:
    try:
        sc = validate_shortcode(shortcode)
    except ValueError as exc:
        return {"error": str(exc)}
    reel = ctx.store.get_reel(sc)
    if not reel:
        return {"error": f"Reel not found: {sc}"}
    reel_dir = _safe_reel_dir(ctx, reel)
    if reel_dir is None:
        return {"error": f"Reel path outside data directory: {sc}"}
    dossier_path = reel_dir / "dossier.md"
    if not dossier_path.exists():
        return {"error": f"Dossier not built yet for {sc}"}
    frames_dir = reel_dir / "frames"
    return {
        "shortcode": sc,
        "owner": normalize_owner(reel["owner"]),
        "dossier": dossier_path.read_text(encoding="utf-8"),
        "contact_sheet": str((reel_dir / "contact_sheet.jpg").resolve()),
        "frames": [str(p.resolve()) for p in sorted(frames_dir.glob("*.jpg"))] if frames_dir.exists() else [],
    }


def get_contact_sheet_impl(ctx: ServerContext, shortcode: str) -> dict[str, Any]:
    try:
        sc = validate_shortcode(shortcode)
    except ValueError as exc:
        return {"error": str(exc)}
    reel = ctx.store.get_reel(sc)
    if not reel:
        return {"error": f"Reel not found: {sc}"}
    reel_dir = _safe_reel_dir(ctx, reel)
    if reel_dir is None:
        return {"error": f"Reel path outside data directory: {sc}"}
    sheet = (reel_dir / "contact_sheet.jpg").resolve()
    if not sheet.exists():
        return {"error": f"Contact sheet not built yet for {sc}"}
    return {"shortcode": sc, "path": str(sheet)}


def build_mcp_server(data_dir: Path | None = None):
    from mcp.server.mcpserver import MCPServer

    ctx = create_server_context(data_dir=data_dir)
    mcp = MCPServer("reel-scrubber")

    @mcp.tool()
    def start_ingest(
        target: str,
        mode: str = "local",
        owner: str | None = None,
        limit: int = 50,
        model: str | None = None,
    ) -> dict[str, Any]:
        """Start an async job. mode='local' processes a folder of MP4/MOV/WebM videos; mode='business' syncs captions and metrics via the official Meta Business Discovery API."""
        return start_ingest_impl(ctx, target=target, mode=mode, owner=owner, limit=limit, model=model)

    @mcp.tool()
    def job_status(job_id: str) -> dict[str, Any]:
        """Check status and progress counts for a background ingestion job."""
        return job_status_impl(ctx, job_id)

    @mcp.tool()
    def cancel_job(job_id: str) -> dict[str, Any]:
        """Request cooperative cancellation of a running job."""
        return cancel_job_impl(ctx, job_id)

    @mcp.tool()
    def list_profiles() -> dict[str, Any]:
        """List all ingested creators with reel counts and medians."""
        return list_profiles_impl(ctx)

    @mcp.tool()
    def list_reels(creator: str | None = None, sort: str = "vs_median", limit: int = 50, offset: int = 0) -> dict[str, Any]:
        """List compact reel rows sorted by vs_median, posted_at, or views."""
        return list_reels_impl(ctx, creator=creator, sort=sort, limit=limit, offset=offset)

    @mcp.tool()
    def search(query: str, creator: str | None = None, limit: int = 20) -> dict[str, Any]:
        """Full-text search (FTS5) over captions and timestamped transcript segments."""
        return search_impl(ctx, query=query, creator=creator, limit=limit)

    @mcp.tool()
    def get_dossier(shortcode: str) -> dict[str, Any]:
        """Read a reel's dossier.md and return absolute paths to contact_sheet.jpg and frames."""
        return get_dossier_impl(ctx, shortcode)

    @mcp.tool()
    def get_contact_sheet(shortcode: str) -> dict[str, Any]:
        """Return the absolute path to a reel's timestamped contact_sheet.jpg."""
        return get_contact_sheet_impl(ctx, shortcode)

    return mcp


def run_stdio_server(data_dir: Path | None = None) -> None:
    build_mcp_server(data_dir=data_dir).run(transport="stdio")


if __name__ == "__main__":
    run_stdio_server()
