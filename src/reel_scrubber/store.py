from __future__ import annotations

import json
import os
import sqlite3
import statistics
import sys
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Iterator

from reel_scrubber.config import normalize_owner, validate_shortcode
from reel_scrubber.models import MetricsSnapshot, ReelMetadata, TranscriptSegment

_ALLOWED_JOB_FIELDS = {
    "pid",
    "target",
    "mode",
    "status",
    "cancel_requested",
    "done",
    "total",
    "current_shortcode",
    "message",
    "log_path",
    "started_at",
    "finished_at",
}


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def is_pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    if sys.platform == "win32":
        import ctypes
        from ctypes import wintypes

        PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
        STILL_ACTIVE = 259
        k32 = ctypes.windll.kernel32
        k32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        k32.OpenProcess.restype = wintypes.HANDLE
        k32.GetExitCodeProcess.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
        k32.GetExitCodeProcess.restype = wintypes.BOOL
        k32.CloseHandle.argtypes = [wintypes.HANDLE]
        k32.CloseHandle.restype = wintypes.BOOL

        handle = k32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
        if not handle:
            return False
        try:
            exit_code = wintypes.DWORD()
            ok = k32.GetExitCodeProcess(handle, ctypes.byref(exit_code))
            return bool(ok) and exit_code.value == STILL_ACTIVE
        finally:
            k32.CloseHandle(handle)
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


class LockBusyError(RuntimeError):
    """Raised when another reel-scrubber process already holds the ingest lock."""


class IngestLock:
    def __init__(self, lock_path: Path):
        self.lock_path = Path(lock_path)
        self._acquired = False

    def _try_acquire(self) -> None:
        fd = os.open(str(self.lock_path), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(json.dumps({"pid": os.getpid(), "started_at": utc_now_iso()}))
        self._acquired = True

    def _is_stale(self) -> bool:
        try:
            raw = json.loads(self.lock_path.read_text(encoding="utf-8"))
            pid = int(raw.get("pid", 0))
        except Exception:
            return False
        return pid > 0 and not is_pid_alive(pid)

    def __enter__(self) -> "IngestLock":
        self.lock_path.parent.mkdir(parents=True, exist_ok=True)
        try:
            self._try_acquire()
        except FileExistsError as exc:
            if self._is_stale():
                try:
                    self.lock_path.unlink()
                except FileNotFoundError:
                    pass
                try:
                    self._try_acquire()
                    return self
                except FileExistsError as retry_exc:
                    raise LockBusyError(f"Ingest lock is already held: {self.lock_path}") from retry_exc
            raise LockBusyError(f"Ingest lock is already held: {self.lock_path}") from exc
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        if self._acquired:
            try:
                self.lock_path.unlink()
            except FileNotFoundError:
                pass
            self._acquired = False


class StateStore:
    def __init__(self, db_path: Path):
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_schema()

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        conn = sqlite3.connect(str(self.db_path), timeout=10.0)
        conn.row_factory = sqlite3.Row
        try:
            conn.execute("PRAGMA journal_mode=WAL;")
            conn.execute("PRAGMA busy_timeout=5000;")
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    def _init_schema(self) -> None:
        with self._connect() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS reels (
                  shortcode TEXT PRIMARY KEY,
                  owner TEXT NOT NULL,
                  source_url TEXT,
                  posted_at TEXT,
                  caption TEXT DEFAULT '',
                  hashtags TEXT DEFAULT '[]',
                  duration_s REAL,
                  audio_title TEXT,
                  is_pinned INTEGER DEFAULT 0,
                  local_dir TEXT,
                  updated_at TEXT
                );

                CREATE TABLE IF NOT EXISTS stages (
                  shortcode TEXT NOT NULL,
                  stage TEXT NOT NULL,
                  status TEXT NOT NULL,
                  config_hash TEXT,
                  attempts INTEGER DEFAULT 0,
                  error_class TEXT,
                  error TEXT,
                  updated_at TEXT,
                  PRIMARY KEY (shortcode, stage)
                );

                CREATE TABLE IF NOT EXISTS metrics (
                  shortcode TEXT NOT NULL,
                  fetched_at TEXT NOT NULL,
                  views INTEGER,
                  likes INTEGER,
                  comments INTEGER,
                  PRIMARY KEY (shortcode, fetched_at)
                );

                CREATE TABLE IF NOT EXISTS transcript_segments (
                  shortcode TEXT NOT NULL,
                  idx INTEGER NOT NULL,
                  start_s REAL,
                  end_s REAL,
                  text TEXT,
                  PRIMARY KEY (shortcode, idx)
                );

                CREATE VIRTUAL TABLE IF NOT EXISTS search_fts USING fts5(
                  shortcode UNINDEXED,
                  owner UNINDEXED,
                  kind UNINDEXED,
                  start_s UNINDEXED,
                  text
                );

                CREATE TABLE IF NOT EXISTS jobs (
                  id TEXT PRIMARY KEY,
                  pid INTEGER,
                  target TEXT,
                  mode TEXT,
                  status TEXT,
                  cancel_requested INTEGER DEFAULT 0,
                  done INTEGER DEFAULT 0,
                  total INTEGER DEFAULT 0,
                  current_shortcode TEXT,
                  message TEXT,
                  log_path TEXT,
                  started_at TEXT,
                  finished_at TEXT
                );

                CREATE TABLE IF NOT EXISTS state_kv (
                  key TEXT PRIMARY KEY,
                  value TEXT
                );
                """
            )

    def upsert_reel(self, meta: ReelMetadata, local_dir: Path) -> None:
        sc = validate_shortcode(meta.shortcode)
        owner = normalize_owner(meta.owner)
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO reels (
                  shortcode, owner, source_url, posted_at, caption, hashtags,
                  duration_s, audio_title, is_pinned, local_dir, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(shortcode) DO UPDATE SET
                  owner = excluded.owner,
                  source_url = COALESCE(excluded.source_url, reels.source_url),
                  posted_at = COALESCE(excluded.posted_at, reels.posted_at),
                  caption = CASE WHEN excluded.caption != '' THEN excluded.caption ELSE reels.caption END,
                  hashtags = CASE WHEN excluded.hashtags != '[]' THEN excluded.hashtags ELSE reels.hashtags END,
                  duration_s = COALESCE(excluded.duration_s, reels.duration_s),
                  audio_title = COALESCE(excluded.audio_title, reels.audio_title),
                  is_pinned = excluded.is_pinned,
                  local_dir = excluded.local_dir,
                  updated_at = excluded.updated_at
                """,
                (
                    sc,
                    owner,
                    meta.source_url,
                    meta.posted_at,
                    meta.caption or "",
                    json.dumps(meta.hashtags or [], ensure_ascii=False),
                    meta.duration_s,
                    meta.audio_title,
                    int(bool(meta.is_pinned)),
                    str(local_dir),
                    utc_now_iso(),
                ),
            )

    def get_reel(self, shortcode: str) -> dict[str, Any] | None:
        sc = validate_shortcode(shortcode)
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM reels WHERE shortcode = ?", (sc,)).fetchone()
            if not row:
                return None
            item = dict(row)
            item["hashtags"] = json.loads(item["hashtags"] or "[]")
            item["is_pinned"] = bool(item["is_pinned"])
            return item

    def _latest_metrics_map(self, conn: sqlite3.Connection, owner: str | None = None) -> dict[str, MetricsSnapshot]:
        if owner is not None:
            norm_owner = normalize_owner(owner)
            rows = conn.execute(
                """
                SELECT m.shortcode, m.fetched_at, m.views, m.likes, m.comments
                FROM metrics m
                JOIN reels r ON r.shortcode = m.shortcode
                WHERE r.owner = ?
                ORDER BY m.shortcode ASC, m.fetched_at DESC
                """,
                (norm_owner,),
            ).fetchall()
        else:
            rows = conn.execute(
                """
                SELECT shortcode, fetched_at, views, likes, comments
                FROM metrics
                ORDER BY shortcode ASC, fetched_at DESC
                """
            ).fetchall()
        out: dict[str, MetricsSnapshot] = {}
        for r in rows:
            sc = r["shortcode"]
            if sc not in out:
                out[sc] = MetricsSnapshot(
                    shortcode=sc,
                    fetched_at=r["fetched_at"],
                    views=r["views"],
                    likes=r["likes"],
                    comments=r["comments"],
                )
            else:
                cur = out[sc]
                if cur.views is None and r["views"] is not None:
                    cur.views = r["views"]
                if cur.likes is None and r["likes"] is not None:
                    cur.likes = r["likes"]
                if cur.comments is None and r["comments"] is not None:
                    cur.comments = r["comments"]
        return out

    def list_profiles(self) -> list[dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT owner, COUNT(*) AS reel_count, MAX(updated_at) AS last_updated
                FROM reels
                GROUP BY owner
                ORDER BY owner ASC
                """
            ).fetchall()
            owner_rows = conn.execute("SELECT shortcode, owner FROM reels").fetchall()
            metrics_map = self._latest_metrics_map(conn)

        by_owner_v: dict[str, list[int]] = {}
        by_owner_l: dict[str, list[int]] = {}
        for row in owner_rows:
            m = metrics_map.get(row["shortcode"])
            if not m:
                continue
            if m.views is not None:
                by_owner_v.setdefault(row["owner"], []).append(m.views)
            if m.likes is not None:
                by_owner_l.setdefault(row["owner"], []).append(m.likes)

        return [
            {
                "owner": r["owner"],
                "reel_count": r["reel_count"],
                "last_updated": r["last_updated"],
                "median_views": float(statistics.median(by_owner_v[r["owner"]])) if r["owner"] in by_owner_v else None,
                "median_likes": float(statistics.median(by_owner_l[r["owner"]])) if r["owner"] in by_owner_l else None,
            }
            for r in rows
        ]

    def list_reels(
        self,
        owner: str | None = None,
        sort: str = "vs_median",
        limit: int = 50,
        offset: int = 0,
    ) -> list[dict[str, Any]]:
        with self._connect() as conn:
            if owner is not None:
                norm_owner = normalize_owner(owner)
                rows = conn.execute("SELECT * FROM reels WHERE owner = ?", (norm_owner,)).fetchall()
                metrics_map = self._latest_metrics_map(conn, owner=norm_owner)
            else:
                rows = conn.execute("SELECT * FROM reels").fetchall()
                metrics_map = self._latest_metrics_map(conn)

        by_owner_v: dict[str, list[int]] = {}
        by_owner_l: dict[str, list[int]] = {}
        for r in rows:
            m = metrics_map.get(r["shortcode"])
            if not m:
                continue
            if m.views is not None:
                by_owner_v.setdefault(r["owner"], []).append(m.views)
            if m.likes is not None:
                by_owner_l.setdefault(r["owner"], []).append(m.likes)

        medians_cache = {
            o: (
                float(statistics.median(by_owner_v[o])) if o in by_owner_v else None,
                float(statistics.median(by_owner_l[o])) if o in by_owner_l else None,
            )
            for o in set(by_owner_v) | set(by_owner_l)
        }

        items: list[dict[str, Any]] = []
        for r in rows:
            item = dict(r)
            item["hashtags"] = json.loads(item["hashtags"] or "[]")
            item["is_pinned"] = bool(item["is_pinned"])
            m = metrics_map.get(item["shortcode"])
            item["views"] = m.views if m else None
            item["likes"] = m.likes if m else None
            item["comments"] = m.comments if m else None
            item["metrics_fetched_at"] = m.fetched_at if m else None
            med_v, med_l = medians_cache.get(item["owner"], (None, None))
            vs_med = None
            if m and m.views is not None and med_v and med_v > 0:
                vs_med = round(m.views / med_v, 2)
            elif m and m.likes is not None and med_l and med_l > 0:
                vs_med = round(m.likes / med_l, 2)
            item["vs_median"] = vs_med
            items.append(item)

        if sort == "vs_median":
            items.sort(
                key=lambda x: (
                    x["vs_median"] is not None,
                    x["vs_median"] if x["vs_median"] is not None else -1.0,
                    x["posted_at"] or "",
                ),
                reverse=True,
            )
        elif sort == "posted_at":
            items.sort(key=lambda x: x["posted_at"] or "", reverse=True)
        elif sort == "views":
            items.sort(
                key=lambda x: (x["views"] is not None, x["views"] if x["views"] is not None else -1),
                reverse=True,
            )
        else:
            raise ValueError(f"Unsupported sort key: {sort!r}")

        return items[offset : offset + limit]

    def set_stage(
        self,
        shortcode: str,
        stage: str,
        status: str,
        config_hash: str,
        error_class: str | None = None,
        error: str | None = None,
        increment_attempts: bool = False,
    ) -> None:
        sc = validate_shortcode(shortcode)
        inc = 1 if increment_attempts else 0
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO stages (
                  shortcode, stage, status, config_hash, attempts, error_class, error, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(shortcode, stage) DO UPDATE SET
                  status = excluded.status,
                  config_hash = excluded.config_hash,
                  attempts = stages.attempts + ?,
                  error_class = excluded.error_class,
                  error = excluded.error,
                  updated_at = excluded.updated_at
                """,
                (sc, stage, status, config_hash, inc, error_class, error, utc_now_iso(), inc),
            )

    def get_stage(self, shortcode: str, stage: str) -> dict[str, Any] | None:
        sc = validate_shortcode(shortcode)
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM stages WHERE shortcode = ? AND stage = ?", (sc, stage)
            ).fetchone()
            return dict(row) if row else None

    def record_metrics(self, snap: MetricsSnapshot) -> None:
        sc = validate_shortcode(snap.shortcode)
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO metrics (shortcode, fetched_at, views, likes, comments)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(shortcode, fetched_at) DO UPDATE SET
                  views = COALESCE(excluded.views, metrics.views),
                  likes = COALESCE(excluded.likes, metrics.likes),
                  comments = COALESCE(excluded.comments, metrics.comments)
                """,
                (sc, snap.fetched_at, snap.views, snap.likes, snap.comments),
            )

    def get_latest_metrics(self, shortcode: str) -> MetricsSnapshot | None:
        sc = validate_shortcode(shortcode)
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT * FROM metrics
                WHERE shortcode = ?
                ORDER BY fetched_at DESC
                """,
                (sc,),
            ).fetchall()
            if not rows:
                return None
            snap = MetricsSnapshot(
                shortcode=rows[0]["shortcode"],
                fetched_at=rows[0]["fetched_at"],
                views=rows[0]["views"],
                likes=rows[0]["likes"],
                comments=rows[0]["comments"],
            )
            for row in rows[1:]:
                if snap.views is None and row["views"] is not None:
                    snap.views = row["views"]
                if snap.likes is None and row["likes"] is not None:
                    snap.likes = row["likes"]
                if snap.comments is None and row["comments"] is not None:
                    snap.comments = row["comments"]
                if snap.views is not None and snap.likes is not None and snap.comments is not None:
                    break
            return snap

    def get_creator_medians(self, owner: str) -> tuple[float | None, float | None]:
        norm_owner = normalize_owner(owner)
        with self._connect() as conn:
            metrics_map = self._latest_metrics_map(conn, owner=norm_owner)
        views_list = [m.views for m in metrics_map.values() if m.views is not None]
        likes_list = [m.likes for m in metrics_map.values() if m.likes is not None]
        med_v = float(statistics.median(views_list)) if views_list else None
        med_l = float(statistics.median(likes_list)) if likes_list else None
        return med_v, med_l

    def replace_search_docs(
        self,
        shortcode: str,
        owner: str,
        caption: str,
        segments: list[TranscriptSegment],
    ) -> None:
        sc = validate_shortcode(shortcode)
        norm_owner = normalize_owner(owner)
        with self._connect() as conn:
            conn.execute("DELETE FROM transcript_segments WHERE shortcode = ?", (sc,))
            conn.execute("DELETE FROM search_fts WHERE shortcode = ?", (sc,))
            if caption:
                conn.execute(
                    "INSERT INTO search_fts (shortcode, owner, kind, start_s, text) VALUES (?, ?, 'caption', 0.0, ?)",
                    (sc, norm_owner, caption),
                )
            for idx, seg in enumerate(segments):
                conn.execute(
                    "INSERT INTO transcript_segments (shortcode, idx, start_s, end_s, text) VALUES (?, ?, ?, ?, ?)",
                    (sc, idx, seg.start, seg.end, seg.text),
                )
                if seg.text:
                    conn.execute(
                        "INSERT INTO search_fts (shortcode, owner, kind, start_s, text) VALUES (?, ?, 'transcript', ?, ?)",
                        (sc, norm_owner, seg.start, seg.text),
                    )

    def search(self, query: str, owner: str | None = None, limit: int = 20) -> list[dict[str, Any]]:
        q = (query or "").strip()
        if not q:
            return []
        tokens = [t for t in q.split() if t]
        safe_q = " ".join('"' + tok.replace('"', '""') + '"' for tok in tokens)
        with self._connect() as conn:
            try:
                if owner:
                    norm_owner = normalize_owner(owner)
                    rows = conn.execute(
                        """
                        SELECT shortcode, owner, kind, start_s, text
                        FROM search_fts
                        WHERE search_fts MATCH ? AND owner = ?
                        LIMIT ?
                        """,
                        (safe_q, norm_owner, limit),
                    ).fetchall()
                else:
                    rows = conn.execute(
                        """
                        SELECT shortcode, owner, kind, start_s, text
                        FROM search_fts
                        WHERE search_fts MATCH ?
                        LIMIT ?
                        """,
                        (safe_q, limit),
                    ).fetchall()
            except sqlite3.OperationalError:
                like_q = f"%{q}%"
                if owner:
                    norm_owner = normalize_owner(owner)
                    rows = conn.execute(
                        """
                        SELECT shortcode, owner, kind, start_s, text
                        FROM search_fts
                        WHERE text LIKE ? AND owner = ?
                        LIMIT ?
                        """,
                        (like_q, norm_owner, limit),
                    ).fetchall()
                else:
                    rows = conn.execute(
                        """
                        SELECT shortcode, owner, kind, start_s, text
                        FROM search_fts
                        WHERE text LIKE ?
                        LIMIT ?
                        """,
                        (like_q, limit),
                    ).fetchall()
        return [
            {
                "shortcode": r["shortcode"],
                "owner": r["owner"],
                "kind": r["kind"],
                "start_s": r["start_s"],
                "snippet": r["text"],
            }
            for r in rows
        ]

    def create_job(
        self,
        job_id: str,
        target: str,
        mode: str,
        log_path: Path,
        pid: int | None = None,
    ) -> None:
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO jobs (id, pid, target, mode, status, cancel_requested, done, total, log_path, started_at)
                VALUES (?, ?, ?, ?, 'queued', 0, 0, 0, ?, ?)
                """,
                (job_id, pid, target, mode, str(log_path), utc_now_iso()),
            )

    def get_job(self, job_id: str) -> dict[str, Any] | None:
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone()
            return dict(row) if row else None

    def update_job(self, job_id: str, **fields: Any) -> None:
        bad = set(fields) - _ALLOWED_JOB_FIELDS
        if bad:
            raise ValueError(f"Invalid job fields: {sorted(bad)}")
        if not fields:
            return
        cols = ", ".join(f"{k} = ?" for k in fields)
        vals = list(fields.values()) + [job_id]
        with self._connect() as conn:
            conn.execute(f"UPDATE jobs SET {cols} WHERE id = ?", vals)

    def request_cancel(self, job_id: str) -> None:
        self.update_job(job_id, cancel_requested=1)

    def mark_orphaned_jobs_interrupted(
        self, alive_fn: Callable[[int], bool] = is_pid_alive
    ) -> int:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT id, pid FROM jobs WHERE status IN ('queued', 'running')"
            ).fetchall()
            swept = 0
            for r in rows:
                pid = r["pid"]
                if pid is None or not alive_fn(int(pid)):
                    conn.execute(
                        "UPDATE jobs SET status = 'interrupted', finished_at = ?, message = ? WHERE id = ?",
                        (utc_now_iso(), "Worker process exited before completion", r["id"]),
                    )
                    swept += 1
            return swept

    def _get_kv(self, key: str) -> str | None:
        with self._connect() as conn:
            row = conn.execute("SELECT value FROM state_kv WHERE key = ?", (key,)).fetchone()
            return row["value"] if row else None

    def _set_kv(self, key: str, value: str) -> None:
        with self._connect() as conn:
            conn.execute(
                "INSERT INTO state_kv (key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (key, value),
            )

    def trip_circuit_breaker(self, hours: float = 24.0, reason: str = "") -> str:
        until = (datetime.now(timezone.utc) + timedelta(hours=hours)).replace(microsecond=0)
        until_iso = until.isoformat().replace("+00:00", "Z")
        self._set_kv("circuit_breaker_until", until_iso)
        self._set_kv("circuit_breaker_reason", reason)
        return until_iso

    def circuit_breaker_status(self) -> dict[str, Any]:
        until_iso = self._get_kv("circuit_breaker_until")
        reason = self._get_kv("circuit_breaker_reason")
        if not until_iso:
            return {"open": False, "until": None, "reason": None}
        until_dt = datetime.fromisoformat(until_iso.replace("Z", "+00:00"))
        is_open = datetime.now(timezone.utc) < until_dt
        return {"open": is_open, "until": until_iso if is_open else None, "reason": reason if is_open else None}

    def daily_download_count(self, day: str | None = None) -> int:
        day_key = day or datetime.now(timezone.utc).strftime("%Y-%m-%d")
        raw = self._get_kv(f"daily_downloads:{day_key}")
        return int(raw) if raw else 0

    def increment_daily_downloads(self, day: str | None = None) -> int:
        day_key = day or datetime.now(timezone.utc).strftime("%Y-%m-%d")
        nxt = self.daily_download_count(day_key) + 1
        self._set_kv(f"daily_downloads:{day_key}", str(nxt))
        return nxt
