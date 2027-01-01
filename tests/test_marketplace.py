from pathlib import Path
import subprocess
import sys
import pytest

from reel_scrubber.config import Settings, validate_owner, validate_shortcode
from reel_scrubber.discoverers.business_discovery import (
    extract_shortcode_from_permalink,
    sanitize_local_shortcode,
)
from reel_scrubber.mcp_server import (
    create_server_context,
    get_dossier_impl,
    search_impl,
    start_ingest_impl,
)
from reel_scrubber.models import ReelMetadata, TranscriptResult, TranscriptSegment
from reel_scrubber.pipeline import Pipeline
from reel_scrubber.store import StateStore


def _tiny_mp4(path: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    subprocess.run(
        [
            "ffmpeg", "-y", "-f", "lavfi",
            "-i", "color=c=red:s=160x284:d=1.2",
            "-an", "-c:v", "libx264", "-pix_fmt", "yuv420p",
            str(path),
        ],
        check=True,
        capture_output=True,
    )
    return path


def test_marketplace_has_no_scraping_modules():
    import reel_scrubber

    root = Path(reel_scrubber.__file__).parent
    assert not (root / "downloader.py").exists()
    assert not (root / "discoverers" / "instaloader_disc.py").exists()


def test_validators_reject_traversal():
    with pytest.raises(ValueError):
        validate_shortcode("../secret")
    with pytest.raises(ValueError):
        validate_owner("../../evil")
    with pytest.raises(ValueError):
        extract_shortcode_from_permalink("https://evil.com/?instagram.com/reel/ABC123/")


def test_sanitize_local_shortcode_avoids_punctuation_collisions():
    a = sanitize_local_shortcode("reel 1!")
    b = sanitize_local_shortcode("reel 1?")
    assert a != b


def test_local_pipeline_and_mcp_round_trip(tmp_path: Path):
    clips = tmp_path / "clips"
    _tiny_mp4(clips / "CLIP_A.mp4")
    _tiny_mp4(clips / "CLIP_B.mp4")
    data_dir = tmp_path / "data"
    settings = Settings(data_dir=data_dir, process_workers=2)
    store = StateStore(data_dir / "state.sqlite")

    class StubTr:
        def transcribe(self, path, language=None):
            return TranscriptResult(
                speech="ok",
                language="en",
                language_probability=0.99,
                model="base",
                duration_s=1.2,
                full_text="Stop scrolling now",
                segments=[TranscriptSegment(start=0.0, end=1.1, text="Stop scrolling now", words=[])],
            )

    res = Pipeline(settings, store, transcriber=StubTr()).ingest_local_folder(clips, owner="creator")
    assert res["processed"] == 2
    assert res["failed"] == 0

    ctx = create_server_context(data_dir=data_dir)
    assert search_impl(ctx, "scrolling now")["results"]
    dos = get_dossier_impl(ctx, "CLIP_A")
    assert "untrusted" in dos["dossier"].lower()
    assert Path(dos["contact_sheet"]).is_absolute()
    assert "error" in get_dossier_impl(ctx, "../secret")
    assert "error" in start_ingest_impl(ctx, "x", mode="instaloader")


def test_mcp_import_emits_zero_stdout():
    proc = subprocess.run(
        [sys.executable, "-c", "import reel_scrubber.mcp_server"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=True,
    )
    assert proc.stdout == ""
