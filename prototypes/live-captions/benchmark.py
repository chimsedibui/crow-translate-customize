"""Repeatable caption benchmark: the same fast-speech clip through any engine, in real time.

    python benchmark.py --engine google
    python benchmark.py --engine google --gap-ms 250 --noise 0.01   # rushed, noisy
    python benchmark.py --engine whisper

1. Windows text-to-speech reads bench/sentences.txt (known text, known timing).
2. The clip is fed to the engine in 30 ms chunks at wall-clock pace, like a live microphone.
3. Every caption event is timestamped, then compared with the reference:
   * first-word lag   : sentence starts -> first word of it appears on screen
   * 90% lag          : sentence ENDS   -> 90% of its words are on screen (the "how far behind
                        am I when the speaker stops" number; smaller is better)
   * rewritten words  : words that were shown and then changed, per 100 reference words
   * WER              : word error rate of the final captions

TTS speech is cleaner than a real person on a call, so real numbers will be a bit worse.
"""
from __future__ import annotations

import argparse
import json
import math
import queue
import re
import statistics
import subprocess
import sys
import threading
import time
import wave
from pathlib import Path

import numpy as np

HERE = Path(__file__).parent
BENCH = HERE / "bench"
sys.path.insert(0, str(HERE))

from audio_sources import TARGET_RATE  # noqa: E402


# ---- clip ------------------------------------------------------------------------------


def _read_wav(path: Path) -> np.ndarray:
    with wave.open(str(path), "rb") as handle:
        assert handle.getframerate() == TARGET_RATE and handle.getnchannels() == 1
        data = np.frombuffer(handle.readframes(handle.getnframes()), dtype=np.int16)
    return data.astype(np.float32) / 32768.0


def _trim(audio: np.ndarray, threshold: float = 0.006) -> np.ndarray:
    loud = np.flatnonzero(np.abs(audio) > threshold)
    return audio[loud[0] : loud[-1] + 1] if len(loud) else audio


def make_clip(rate: int, gap_ms: int, lead_s: float, noise: float) -> tuple[np.ndarray, dict]:
    tts_dir = BENCH / "tts"
    subprocess.run(
        [
            "powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(BENCH / "make_tts.ps1"),
            "-Sentences", str(BENCH / "sentences.txt"), "-OutDir", str(tts_dir), "-Rate", str(rate),
        ],
        check=True,
    )
    sentences = [s.strip() for s in (BENCH / "sentences.txt").read_text(encoding="utf-8").splitlines() if s.strip()]
    pieces = [np.zeros(int(lead_s * TARGET_RATE), dtype=np.float32)]  # lead-in: lets the stream connect
    cursor = lead_s
    starts, ends = [], []
    for index, _ in enumerate(sentences):
        speech = _trim(_read_wav(tts_dir / f"s{index:02d}.wav"))
        starts.append(cursor)
        pieces.append(speech)
        cursor += len(speech) / TARGET_RATE
        ends.append(cursor)
        gap = np.zeros(int(gap_ms / 1000 * TARGET_RATE), dtype=np.float32)
        pieces.append(gap)
        cursor += gap_ms / 1000
    audio = np.concatenate(pieces)
    if noise:
        audio = audio + np.random.default_rng(1).standard_normal(len(audio)).astype(np.float32) * noise
    audio = np.clip(audio, -1.0, 1.0)
    meta = {"sentences": sentences, "starts": starts, "ends": ends, "rate": rate, "gap_ms": gap_ms, "noise": noise}
    pcm = (audio * 32767).astype(np.int16)
    with wave.open(str(BENCH / "clip.wav"), "wb") as handle:  # so you can listen to what was tested
        handle.setnchannels(1)
        handle.setsampwidth(2)
        handle.setframerate(TARGET_RATE)
        handle.writeframes(pcm.tobytes())
    return audio, meta


# ---- running an engine -----------------------------------------------------------------


class FakeCapture:
    """Looks like AudioCapture, but plays a clip at real-time speed."""

    def __init__(self, audio: np.ndarray, chunk_ms: int = 30):
        self.chunks: queue.Queue[np.ndarray] = queue.Queue()
        self._audio = audio
        self._chunk = int(TARGET_RATE * chunk_ms / 1000)
        self._stop = threading.Event()
        self.t_start: float | None = None

    def start(self) -> None:
        self.t_start = time.monotonic()
        threading.Thread(target=self._feed, daemon=True).start()

    def _feed(self) -> None:
        for k in range(math.ceil(len(self._audio) / self._chunk)):
            if self._stop.is_set():
                return
            delay = self.t_start + (k + 1) * self._chunk / TARGET_RATE - time.monotonic()
            if delay > 0:
                time.sleep(delay)
            self.chunks.put(self._audio[k * self._chunk : (k + 1) * self._chunk])

    def stop(self) -> None:
        self._stop.set()


def run_engine(args, audio: np.ndarray) -> tuple[list[tuple[float, object]], dict]:
    capture = FakeCapture(audio)
    events: list[tuple[float, object]] = []

    def on_event(event) -> None:
        events.append((time.monotonic() - (capture.t_start or time.monotonic()), event))

    if args.engine == "google":
        from google_engine import GoogleCaptioner
        from run_cli import load_google_key

        key = load_google_key()
        if not key:
            raise SystemExit("No Google API key (PY_CROW_GOOGLE_API_KEY or PyCrow Settings).")
        captioner = GoogleCaptioner(capture, on_event, key, language=args.language, model=args.google_model)
    else:
        from engine import LiveCaptioner

        captioner = LiveCaptioner(
            capture, on_event, model=args.model, compute_type=args.compute_type,
            step_s=args.step, endpoint_ms=args.endpoint_ms,
        )
    load_s = captioner.load()
    worker = threading.Thread(target=captioner.run, daemon=True)
    worker.start()
    while capture.t_start is None:
        time.sleep(0.01)
    time.sleep(len(audio) / TARGET_RATE + args.tail)  # whole clip, then silence so finals arrive
    captioner.stop()
    worker.join(timeout=15)
    return events, {"load_s": load_s}


# ---- scoring ---------------------------------------------------------------------------


def words_of(text: str) -> list[str]:
    return re.sub(r"[^a-z0-9' ]", " ", text.lower().replace("’", "'")).split()


def edit_distance(ref: list[str], hyp: list[str]) -> int:
    row = list(range(len(hyp) + 1))
    for i, r in enumerate(ref, 1):
        new = [i]
        for j, h in enumerate(hyp, 1):
            new.append(min(row[j] + 1, new[j - 1] + 1, row[j - 1] + (r != h)))
        row = new
    return row[-1]


def covered_prefix(ref: list[str], hyp: list[str]) -> int:
    """How many leading reference words the hypothesis has reached (hyp aligned to a ref prefix)."""
    if not hyp:
        return 0
    window = ref[: len(hyp) + 20]
    row = list(range(len(window) + 1))  # D[0][j] = j
    for h in hyp:
        new = [row[0] + 1]
        for j, r in enumerate(window, 1):
            new.append(min(row[j] + 1, new[j - 1] + 1, row[j - 1] + (r != h)))
        row = new
    best = min(row)
    return max(j for j, cost in enumerate(row) if cost == best)


def score(events, meta) -> dict:
    sentences = [words_of(s) for s in meta["sentences"]]
    ref = [w for s in sentences for w in s]
    first = [sum(len(s) for s in sentences[:i]) for i in range(len(sentences))]

    committed: list[str] = []
    current: list[str] = []
    timeline: list[tuple[float, int]] = []  # (time, reference words reached)
    retracted = 0
    for stamp, event in events:
        new = words_of(event.text)
        old = current
        common = 0
        for a, b in zip(old, new):
            if a != b:
                break
            common += 1
        retracted += len(old) - common
        if event.kind == "final":
            committed += new
            current = []
        else:
            current = new
        timeline.append((stamp, covered_prefix(ref, committed + current)))

    def first_time(target: int) -> float | None:
        return next((stamp for stamp, reached in timeline if reached >= target), None)

    first_lag, end_lag = [], []
    for i, words in enumerate(sentences):
        t_first = first_time(first[i] + 1)
        t_done = first_time(first[i] + max(1, math.ceil(0.9 * len(words))))
        first_lag.append(None if t_first is None else t_first - meta["starts"][i])
        end_lag.append(None if t_done is None else t_done - meta["ends"][i])

    finals = [w for _, e in events if e.kind == "final" for w in words_of(e.text)]
    wer = edit_distance(ref, finals) / len(ref)

    def stats(values):
        ok = [v for v in values if v is not None]
        if not ok:
            return {"median": None, "max": None, "missing": len(values)}
        return {"median": statistics.median(ok), "max": max(ok), "missing": len(values) - len(ok)}

    return {
        "first_word_lag_s": stats(first_lag),
        "lag_after_sentence_end_s": stats(end_lag),
        "per_sentence_first_s": first_lag,
        "per_sentence_end_s": end_lag,
        "rewritten_words_per_100": retracted / len(ref) * 100,
        "wer": wer,
        "finals": sum(1 for _, e in events if e.kind == "final"),
        "partials": sum(1 for _, e in events if e.kind == "partial"),
        "reference_words": len(ref),
        "final_text": " ".join(finals),
    }


def fmt(value, unit="s") -> str:
    return "never" if value is None else f"{value:.2f}{unit}"


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--engine", choices=["google", "whisper"], default="google")
    ap.add_argument("--label", default="", help="added to the result file name")
    ap.add_argument("--tts-rate", type=int, default=4, help="Windows voice speed, -10..10 (4 = fast)")
    ap.add_argument("--gap-ms", type=int, default=700, help="pause between sentences")
    ap.add_argument("--noise", type=float, default=0.0, help="white noise level, e.g. 0.01")
    ap.add_argument("--lead", type=float, default=2.0, help="seconds of silence before the first word")
    ap.add_argument("--tail", type=float, default=4.0, help="seconds to wait after the clip ends")
    ap.add_argument("--language", default="en-US")
    ap.add_argument("--google-model", default="latest_long")
    ap.add_argument("--model", default="large-v3-turbo")
    ap.add_argument("--compute-type", default="int8_float16")
    ap.add_argument("--step", type=float, default=0.6)
    ap.add_argument("--endpoint-ms", type=int, default=500)
    args = ap.parse_args()

    audio, meta = make_clip(args.tts_rate, args.gap_ms, args.lead, args.noise)
    print(f"Clip: {len(audio) / TARGET_RATE:.1f}s, {len(meta['sentences'])} sentences, "
          f"voice rate {args.tts_rate}, gaps {args.gap_ms} ms, noise {args.noise}")
    print(f"Running {args.engine} in real time ...")
    events, info = run_engine(args, audio)
    result = score(events, meta)
    result.update({"engine": args.engine, "args": vars(args), **info})

    out = BENCH / f"result_{args.engine}{('_' + args.label) if args.label else ''}.json"
    out.write_text(json.dumps(result, indent=2), encoding="utf-8")

    first, end = result["first_word_lag_s"], result["lag_after_sentence_end_s"]
    print(f"\n=== {args.engine} ===")
    print(f"first word appears    : median {fmt(first['median'])}, worst {fmt(first['max'])} after the sentence starts"
          f"  (never: {first['missing']})")
    print(f"sentence 90% on screen: median {fmt(end['median'])}, worst {fmt(end['max'])} after the speaker stops"
          f"  (never: {end['missing']})")
    print(f"words rewritten       : {result['rewritten_words_per_100']:.0f} per 100 spoken words")
    print(f"word error rate (WER) : {result['wer'] * 100:.1f}%  ({result['finals']} finals, {result['partials']} partials)")
    print("\nPer sentence (first word / 90% done vs sentence end):")
    for i, (a, b) in enumerate(zip(result["per_sentence_first_s"], result["per_sentence_end_s"]), 1):
        print(f"  {i}: {fmt(a)} / {fmt(b)}")
    print("\nFinal text:\n" + result["final_text"])
    print(f"\nSaved {out.relative_to(HERE)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
