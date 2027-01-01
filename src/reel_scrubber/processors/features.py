from __future__ import annotations

from reel_scrubber.models import (
    FrameSet,
    MetricsSnapshot,
    ReelFeatures,
    TranscriptResult,
)


def compute_features(
    transcript: TranscriptResult,
    frame_set: FrameSet,
    duration_s: float,
    metrics: MetricsSnapshot | None,
    median_views: float | None,
    median_likes: float | None,
) -> ReelFeatures:
    hook_words: list[str] = []
    all_words: list[str] = []
    first_speech_s: float | None = None
    last_speech_s: float | None = None

    for seg in transcript.segments:
        if first_speech_s is None:
            first_speech_s = seg.start
        last_speech_s = seg.end
        if seg.words:
            for w in seg.words:
                all_words.append(w.word)
                if w.start < 3.0:
                    hook_words.append(w.word)
            if first_speech_s is None or seg.words[0].start < first_speech_s:
                first_speech_s = seg.words[0].start
            if last_speech_s is None or seg.words[-1].end > last_speech_s:
                last_speech_s = seg.words[-1].end
        else:
            all_words.extend(seg.text.split())
            if seg.start < 3.0:
                hook_words.append(seg.text)

    if transcript.speech == "none" or not all_words:
        first_speech_s = None
        wpm = 0.0
        hook_text = ""
    else:
        speech_span_s = max(0.0, (last_speech_s or 0.0) - (first_speech_s or 0.0))
        if speech_span_s > 0:
            wpm = round(len(all_words) / (speech_span_s / 60.0), 1)
        elif duration_s > 0:
            wpm = round(len(all_words) / (duration_s / 60.0), 1)
        else:
            wpm = 0.0
        hook_text = " ".join(hook_words).strip()

    cuts_per_10s = round(frame_set.total_scene_cuts / (duration_s / 10.0), 2) if duration_s > 0 else 0.0

    vs_median: float | None = None
    basis: str | None = None
    if metrics is not None:
        if metrics.views is not None and median_views and median_views > 0:
            vs_median = round(metrics.views / median_views, 2)
            basis = "views"
        elif metrics.likes is not None and median_likes and median_likes > 0:
            vs_median = round(metrics.likes / median_likes, 2)
            basis = "likes"

    return ReelFeatures(
        hook_text=hook_text,
        first_speech_s=round(first_speech_s, 2) if first_speech_s is not None else None,
        words_per_min=wpm,
        cuts_per_10s=cuts_per_10s,
        cuts_first_3s=frame_set.cuts_first_3s,
        vs_median=vs_median,
        vs_median_basis=basis,
    )
