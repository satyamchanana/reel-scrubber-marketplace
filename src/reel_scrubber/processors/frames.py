from __future__ import annotations

import re
import subprocess
from pathlib import Path
from PIL import Image, ImageDraw, ImageFont, ImageOps

from reel_scrubber.models import FrameItem, FrameSet
from reel_scrubber.processors.transcriber import probe_duration

_PTS_RE = re.compile(r"pts_time:([0-9]+(?:\.[0-9]+)?)")


def detect_scene_cuts(video_path: Path, threshold: float = 0.3) -> list[float]:
    proc = subprocess.run(
        [
            "ffmpeg",
            "-hide_banner",
            "-i",
            str(video_path),
            "-vf",
            f"select='gt(scene,{threshold})',showinfo",
            "-f",
            "null",
            "-",
        ],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    cuts: list[float] = []
    for line in proc.stderr.splitlines():
        if "showinfo" not in line:
            continue
        m = _PTS_RE.search(line)
        if m:
            cuts.append(round(float(m.group(1)), 3))
    return cuts


def _dedupe_times(times: list[float], min_gap_s: float) -> list[float]:
    out: list[float] = []
    for t in sorted(times):
        if not out or (t - out[-1]) >= min_gap_s:
            out.append(t)
    return out


def _subsample_even(items: list[float], count: int) -> list[float]:
    if len(items) <= count:
        return items
    if count <= 1:
        return [items[0]]
    idxs = [round(i * (len(items) - 1) / (count - 1)) for i in range(count)]
    return [items[i] for i in idxs]


def select_frame_timestamps(
    duration_s: float,
    cut_times: list[float],
    hook_timestamps: tuple[float, ...] = (0.0, 0.5, 1.0, 2.0, 3.0),
    max_frames: int = 12,
    min_gap_s: float = 0.25,
) -> list[tuple[float, str]]:
    if duration_s <= 0:
        return [(0.0, "hook")]

    hooks = [(round(t, 2), "hook") for t in hook_timestamps if 0.0 <= t < max(0.0, duration_s - 0.05)]
    body_slots = max(0, max_frames - len(hooks))
    if body_slots == 0 or duration_s <= 3.2:
        return hooks[:max_frames]

    body_start = 3.2
    body_end = max(body_start, duration_s - 0.3)
    raw_body_cuts = [t for t in cut_times if body_start < t <= body_end]
    body_cuts = _dedupe_times(raw_body_cuts, min_gap_s=min_gap_s)

    if len(body_cuts) >= 4:
        selected = [(round(t, 2), "scene") for t in _subsample_even(body_cuts, body_slots)]
        return hooks + selected

    # Fallback: preserve existing sparse cuts, fill remaining slots uniformly
    chosen: list[tuple[float, str]] = [(round(t, 2), "scene") for t in body_cuts]
    needed = body_slots - len(chosen)
    if needed > 0 and body_end > body_start:
        step = (body_end - body_start) / (needed + 1)
        for i in range(1, needed + 1):
            ts = round(body_start + step * i, 2)
            if all(abs(ts - existing) >= min_gap_s for existing, _ in chosen):
                chosen.append((ts, "uniform"))
        # If dedupe dropped any slot, top up linearly across range
        if len(chosen) < body_slots:
            extra_step = (body_end - body_start) / max(body_slots, 1)
            idx = 0
            while len(chosen) < body_slots and idx <= body_slots * 2:
                ts = round(min(body_end, body_start + extra_step * (idx + 0.5)), 2)
                idx += 1
                if all(abs(ts - existing) >= 0.05 for existing, _ in chosen):
                    chosen.append((ts, "uniform"))
    chosen.sort(key=lambda x: x[0])
    return hooks + chosen[:body_slots]


def _extract_single_frame(video_path: Path, ts: float, out_path: Path) -> None:
    subprocess.run(
        [
            "ffmpeg",
            "-y",
            "-v",
            "error",
            "-ss",
            f"{ts:.3f}",
            "-i",
            str(video_path),
            "-frames:v",
            "1",
            "-vf",
            "scale='min(720,iw)':-2",
            "-q:v",
            "3",
            str(out_path),
        ],
        capture_output=True,
        check=True,
    )


def _format_ts(ts: float) -> str:
    mins = int(ts // 60)
    secs = ts - mins * 60
    return f"{mins:02d}:{secs:04.1f}"


def _load_font(size: int = 20) -> ImageFont.ImageFont:
    for candidate in ("C:/Windows/Fonts/arial.ttf", "C:/Windows/Fonts/segoeui.ttf"):
        p = Path(candidate)
        if p.exists():
            try:
                return ImageFont.truetype(str(p), size=size)
            except OSError:
                pass
    return ImageFont.load_default()


def build_contact_sheet(
    frames: list[FrameItem],
    out_path: Path,
    tile_size: tuple[int, int] = (270, 480),
    cols: int = 4,
    rows: int = 3,
) -> Path:
    tw, th = tile_size
    canvas = Image.new("RGB", (tw * cols, th * rows), (12, 12, 14))
    draw = ImageDraw.Draw(canvas)
    font = _load_font(18)

    for idx, frame in enumerate(frames[: cols * rows]):
        r = idx // cols
        c = idx % cols
        x0 = c * tw
        y0 = r * th
        with Image.open(frame.path) as img:
            tile = ImageOps.pad(img.convert("RGB"), tile_size, color=(12, 12, 14))
        canvas.paste(tile, (x0, y0))

        tag = " HOOK" if frame.kind == "hook" else ""
        label = f"{_format_ts(frame.timestamp_s)}{tag}"
        draw.rectangle([x0 + 6, y0 + 6, x0 + 6 + max(88, len(label) * 10 + 14), y0 + 34], fill=(0, 0, 0))
        draw.text((x0 + 12, y0 + 10), label, fill=(255, 255, 255), font=font)

    out_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = out_path.with_suffix(".tmp.jpg")
    canvas.save(tmp_path, format="JPEG", quality=88)
    tmp_path.replace(out_path)
    return out_path


def extract_frames(
    video_path: Path,
    out_dir: Path,
    hook_timestamps: tuple[float, ...] = (0.0, 0.5, 1.0, 2.0, 3.0),
    scene_threshold: float = 0.3,
    max_frames: int = 12,
    tile_size: tuple[int, int] = (270, 480),
) -> FrameSet:
    video_path = Path(video_path)
    out_dir = Path(out_dir)
    frames_dir = out_dir / "frames"
    frames_dir.mkdir(parents=True, exist_ok=True)

    # Clear old frames so re-runs with different settings never leave stale images
    for old in frames_dir.glob("*.jpg"):
        old.unlink()

    duration_s = probe_duration(video_path)
    all_cuts = detect_scene_cuts(video_path, threshold=scene_threshold)
    chosen = select_frame_timestamps(
        duration_s=duration_s,
        cut_times=all_cuts,
        hook_timestamps=hook_timestamps,
        max_frames=max_frames,
    )

    items: list[FrameItem] = []
    for idx, (ts, kind) in enumerate(chosen):
        fname = f"{idx:02d}_{ts:05.1f}s.jpg"
        fpath = frames_dir / fname
        _extract_single_frame(video_path, ts, fpath)
        if fpath.exists():
            items.append(FrameItem(index=idx, timestamp_s=ts, kind=kind, path=fpath))

    sheet_path = build_contact_sheet(items, out_dir / "contact_sheet.jpg", tile_size=tile_size)
    cuts_first_3s = sum(1 for t in all_cuts if t <= 3.0)
    return FrameSet(
        frames=items,
        contact_sheet=sheet_path,
        all_cut_times=all_cuts,
        total_scene_cuts=len(all_cuts),
        cuts_first_3s=cuts_first_3s,
    )
