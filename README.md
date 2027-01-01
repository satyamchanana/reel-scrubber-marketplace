# Reel Scrubber (Marketplace Edition)

Local short-form video analysis and multimodal dossier plugin for **Google Antigravity**.

Turns folders of exported/owned videos (`.mp4`, `.mov`, `.webm`, `.mkv`) — plus optional read-only metadata/metrics from the **official Meta Business Discovery API** — into compact, agent-ready dossiers:

- **Timestamped local transcription** (`faster-whisper`, CPU `int8` or optional CUDA probe; handles silent/music-only clips cleanly via `ffprobe`)
- **0–3s hook frames & labeled contact sheet** (`ffmpeg` + Pillow 4×3 grid with 5 `HOOK` tiles and scene-change/uniform body frames)
- **Computed pacing & performance features** (`hook_text`, `first_speech_s`, `words_per_min`, approximate `cuts_per_10s` & `cuts_first_3s`, `vs_median`)
- **Full-text search** (SQLite WAL + FTS5 across captions and timestamped transcript segments)
- **Clean-stdout MCP server** + **`analyze-creator` skill** (labels all captions and transcripts as untrusted data)

> **Policy & scope:** This Marketplace edition contains **no unofficial scrapers, cookie importers, or third-party downloaders**. It operates strictly on videos you supply locally and the official Meta Graph API (optional). For the personal full-CLI build, see [`reel-scrubber`](https://github.com/satyamchanana/reel-scrubber).

## Prerequisites

- **Python 3.11 or 3.12** (recommended: 3.12)
- **`ffmpeg` and `ffprobe`** on `PATH`

## Setup

```powershell
py -3.12 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -e .
```

Then install this plugin in Antigravity and set `REEL_SCRUBBER_PYTHON` to the absolute path of your venv Python executable (e.g., `C:/path/to/.venv/Scripts/python.exe` on Windows or `/path/to/.venv/bin/python` on macOS/Linux).

## CLI Usage

```powershell
# Process a local folder of videos in parallel
.\.venv\Scripts\reel-scrubber.exe --workers 2 local "C:\path\to\clips" --owner "creator_name"

# Optional: sync official read-only captions & metrics (requires META_ACCESS_TOKEN + META_IG_USER_ID)
.\.venv\Scripts\reel-scrubber.exe business-sync "creator_name" --limit 50

# Re-run transcription without touching frames
.\.venv\Scripts\reel-scrubber.exe reprocess "creator_name" --stage transcribe

# Inspect corpus summary
.\.venv\Scripts\reel-scrubber.exe status
```

## License

MIT — see [LICENSE](LICENSE).
