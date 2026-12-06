# Live captions prototype

Goal: help follow fast English speech by showing live captions (later: with a Vietnamese line).
This will become the **third tab** of PyCrow, next to Translate and Refine. For now it is a
console test so we can check latency and accuracy on this PC before building any UI.

It has its own virtual environment (`.venv/`, git-ignored) so the app's `.venv` and the
PyInstaller build stay clean.

## Files

| File | What it does |
|---|---|
| `audio_sources.py` | Capture mic or PC sound (WASAPI loopback), convert to 16 kHz mono |
| `engine.py` | VAD + Whisper streaming (`LiveCaptioner`), no Qt, ready to move into `services/` |
| `google_engine.py` | Google Cloud Speech-to-Text streaming engine, same events as `engine.py` |
| `run_cli.py` | Console runner that prints captions, latency and real-time factor |
| `benchmark.py` | Fair test: a fast Windows-TTS clip played in real time through any engine, scored for lag, rewrites and WER (`bench/`) |

## Benchmark results (TTS clip played in real time, RTX 5050)

| Run | Engine | First word after sentence starts | Sentence 90% on screen vs speaker stopping | Rewritten words /100 | WER |
|---|---|---|---|---|---|
| Normal (rate 4, 700 ms pauses) | Google | 0.38 s | -0.09 s (already there) | 9 | 2.8% |
| Normal | Whisper large-v3-turbo | 0.78 s | +0.25 s | 2 | 1.4% |
| Stress (rate 6, 250 ms pauses, noise) | Google | 0.40 s | +0.06 s (worst +0.24) | 8 | 6.2% |
| Stress | Whisper large-v3-turbo | 0.72 s | +0.40 s (worst +0.55) | 8 | 1.4% |

Google shows words about 0.4 s sooner; Whisper makes fewer mistakes, most clearly with fast,
noisy speech, and is free, private and works offline. TTS speech is cleaner than a real call.

Google merged several sentences into one "final" in both runs, so the Captions tab must
break lines itself (by length or punctuation) instead of waiting for finals.

## Engines

- `--engine google` (default): Google Cloud Speech-to-Text v1 streaming. No GPU, no model
  download. Uses the same Google API key as PyCrow translation (Settings, or env var
  `PY_CROW_GOOGLE_API_KEY`). **The Google Cloud project must have "Cloud Speech-to-Text API"
  enabled, and the key's API restrictions must allow it.** Audio goes to Google and is billed
  per minute.
- `--engine whisper`: local faster-whisper on the GPU. Needs cuBLAS + cuDNN
  (`nvidia-cublas-cu12`, `nvidia-cudnn-cu12`, ~1.2 GB) and a model download (~1.6 GB), then
  `pip install faster-whisper`. Not installed yet in this venv.

## Run

```powershell
cd prototypes\live-captions
.venv\Scripts\python.exe run_cli.py --list
.venv\Scripts\python.exe run_cli.py --source loopback     # PC sound (YouTube, Meet, Zoom)
.venv\Scripts\python.exe run_cli.py --source mic          # your microphone
```

Grey words may still change. White words are stable. Each finished sentence shows
`[latency ms late, RTF]`. Aim for RTF below 0.3.

## Knobs worth trying

- `--step 0.4` faster updates, more GPU work. `--step 0.8` calmer, more delay.
- `--endpoint-ms 350` ends sentences sooner, but may split them. `700` waits longer.
- `--model distil-large-v3` faster, English only, a little less accurate.
- `--compute-type float16` slightly more accurate than `int8_float16`, uses more VRAM.

## Plan for the Captions tab (not built yet)

Same pattern as Refine: `CaptionsPage.qml` + `CaptionsViewModel` (viewmodels.py) + a
`CaptionsService` (services/) that wraps `LiveCaptioner`, registered in `app.py`, plus a
`TabButton` in `Main.qml`. A hotkey starts and stops it, a second key toggles the Vietnamese line.
