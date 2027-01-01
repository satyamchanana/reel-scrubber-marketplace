from __future__ import annotations

import os
import subprocess
import tempfile
import threading
import wave
from pathlib import Path
from typing import Any, Callable

import numpy as np

from reel_scrubber.models import TranscriptResult, TranscriptSegment, WordTiming

_GPU_PROBE_CACHE: bool | None = None


def has_audio_stream(video_path: Path) -> bool:
    proc = subprocess.run(
        [
            "ffprobe",
            "-v",
            "error",
            "-select_streams",
            "a",
            "-show_entries",
            "stream=codec_type",
            "-of",
            "csv=p=0",
            str(video_path),
        ],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=True,
    )
    return "audio" in proc.stdout.lower()


def probe_duration(video_path: Path) -> float:
    proc = subprocess.run(
        [
            "ffprobe",
            "-v",
            "error",
            "-show_entries",
            "format=duration",
            "-of",
            "default=noprint_wrappers=1:nokey=1",
            str(video_path),
        ],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=True,
    )
    raw = proc.stdout.strip()
    if not raw or raw.upper() == "N/A":
        return 0.0
    try:
        return float(raw)
    except ValueError:
        return 0.0


def extract_wav(video_path: Path, out_wav: Path) -> None:
    subprocess.run(
        [
            "ffmpeg",
            "-y",
            "-v",
            "error",
            "-i",
            str(video_path),
            "-vn",
            "-ac",
            "1",
            "-ar",
            "16000",
            "-c:a",
            "pcm_s16le",
            str(out_wav),
        ],
        capture_output=True,
        check=True,
    )


def gpu_works() -> bool:
    global _GPU_PROBE_CACHE
    if _GPU_PROBE_CACHE is not None:
        return _GPU_PROBE_CACHE
    try:
        import ctranslate2
        import numpy as np
        from faster_whisper import WhisperModel

        if ctranslate2.get_cuda_device_count() < 1:
            _GPU_PROBE_CACHE = False
            return False
        model = WhisperModel("tiny", device="cuda", compute_type="float16")
        silence = np.zeros(16000, dtype=np.float32)
        segments, _ = model.transcribe(silence, vad_filter=False)
        list(segments)
        _GPU_PROBE_CACHE = True
    except Exception:
        _GPU_PROBE_CACHE = False
    return _GPU_PROBE_CACHE


def load_wav_float32(wav_path: Path) -> np.ndarray:
    """Read a 16kHz mono PCM16 WAV into float32 [-1, 1] without PyAV (av 19+ removed metadata_errors)."""
    with wave.open(str(wav_path), "rb") as wf:
        raw = wf.readframes(wf.getnframes())
    return np.frombuffer(raw, dtype=np.int16).astype(np.float32) / 32768.0


def _default_model_factory(model_name: str, device: str, compute_type: str, cpu_threads: int = 0) -> Any:
    from faster_whisper import WhisperModel

    kwargs: dict[str, Any] = {"device": device, "compute_type": compute_type}
    if device == "cpu" and cpu_threads > 0:
        kwargs["cpu_threads"] = cpu_threads
    return WhisperModel(model_name, **kwargs)


class Transcriber:
    def __init__(
        self,
        model_name: str | None = None,
        vad_filter: bool = True,
        cpu_threads: int = 0,
        model_factory: Callable[..., Any] | None = None,
    ):
        self.model_name = model_name
        self.vad_filter = vad_filter
        self.cpu_threads = cpu_threads
        self._model_factory = model_factory
        self._tls = threading.local()

    def _select_backend(self) -> tuple[str, str, str]:
        if self.model_name in (None, "auto") and gpu_works():
            return ("large-v3-turbo", "cuda", "float16")
        resolved = "base" if self.model_name in (None, "auto") else self.model_name
        return (resolved, "cpu", "int8")

    def _get_model(self, name: str, device: str, compute: str) -> Any:
        # Per-thread model cache keeps concurrent CPU workers thread-safe with zero contention.
        cache: dict[tuple[str, str, str], Any] = getattr(self._tls, "cache", None)
        if cache is None:
            cache = {}
            self._tls.cache = cache
        key = (name, device, compute)
        if key not in cache:
            if self._model_factory is not None:
                cache[key] = self._model_factory(name, device, compute)
            else:
                threads = self.cpu_threads or max(2, (os.cpu_count() or 4) // 2)
                cache[key] = _default_model_factory(name, device, compute, cpu_threads=threads)
        return cache[key]

    def transcribe(self, video_path: Path, language: str | None = None) -> TranscriptResult:
        video_path = Path(video_path)
        duration_s = probe_duration(video_path)
        if not has_audio_stream(video_path):
            return TranscriptResult(
                speech="none",
                language=None,
                language_probability=None,
                model="none",
                duration_s=duration_s,
                full_text="",
                segments=[],
            )

        name, device, compute = self._select_backend()
        model = self._get_model(name, device, compute)

        with tempfile.TemporaryDirectory(prefix="reel_wav_") as tmp_dir:
            wav_path = Path(tmp_dir) / "audio.wav"
            extract_wav(video_path, wav_path)
            audio = load_wav_float32(wav_path)
            raw_segments, info = model.transcribe(
                audio,
                vad_filter=self.vad_filter,
                word_timestamps=True,
                condition_on_previous_text=False,
                language=language,
            )
            materialized = list(raw_segments)

        segments: list[TranscriptSegment] = []
        text_parts: list[str] = []
        for seg in materialized:
            seg_text = (seg.text or "").strip()
            if not seg_text:
                continue
            raw_words = getattr(seg, "words", None) or []
            words = [
                WordTiming(start=round(float(w.start), 3), end=round(float(w.end), 3), word=(w.word or "").strip())
                for w in raw_words
                if (w.word or "").strip()
            ]
            segments.append(
                TranscriptSegment(
                    start=round(float(seg.start), 3),
                    end=round(float(seg.end), 3),
                    text=seg_text,
                    words=words,
                )
            )
            text_parts.append(seg_text)

        if not segments:
            return TranscriptResult(
                speech="none",
                language=getattr(info, "language", None),
                language_probability=getattr(info, "language_probability", None),
                model=name,
                duration_s=duration_s,
                full_text="",
                segments=[],
            )

        return TranscriptResult(
            speech="ok",
            language=getattr(info, "language", None),
            language_probability=getattr(info, "language_probability", None),
            model=name,
            duration_s=duration_s,
            full_text=" ".join(text_parts),
            segments=segments,
        )
