"""Console test for live captions. Speak into the mic, or play something on your PC.

    python run_cli.py --list                      # show audio devices
    python run_cli.py --download-only             # fetch the model, nothing else
    python run_cli.py --source loopback           # captions for what your PC is playing
    python run_cli.py --source mic                # captions for your microphone
    python run_cli.py --source loopback --save talk.txt

Grey words are tentative (may still change); white words are stable. A finished sentence
is printed on its own line with its latency and real-time factor (RTF, want < 0.3).
"""
from __future__ import annotations

import argparse
import os
import shutil
import statistics
import sys
import threading
import time

from audio_sources import AudioCapture, default_device, list_devices
from engine import CaptionEvent, LiveCaptioner, setup_cuda_dlls

DIM, RESET, CLEAR = "\x1b[90m", "\x1b[0m", "\x1b[2K"


def load_google_key() -> str:
    """The same Google key PyCrow uses for translation. Never printed."""
    key = os.environ.get("PY_CROW_GOOGLE_API_KEY", "").strip()
    if key:
        return key
    import tomllib
    from pathlib import Path

    path = Path(os.environ.get("LOCALAPPDATA", "")) / "CrowTranslate" / "PyCrowTool" / "settings.toml"
    try:
        with open(path, "rb") as handle:
            return str(tomllib.load(handle).get("google_v2", {}).get("api_key", "")).strip()
    except (OSError, tomllib.TOMLDecodeError):
        return ""


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--list", action="store_true", help="list audio devices and exit")
    ap.add_argument("--download-only", action="store_true", help="download the model and exit")
    ap.add_argument("--engine", choices=["google", "whisper"], default="google",
                    help="google = Cloud Speech-to-Text streaming (no GPU); whisper = local faster-whisper")
    ap.add_argument("--language", default="en-US", help="google language code, e.g. en-US, en-GB")
    ap.add_argument("--google-model", default="latest_long", help="latest_long, latest_short, video, phone_call")
    ap.add_argument("--source", choices=["loopback", "mic"], default="loopback")
    ap.add_argument("--device-index", type=int, help="a device index from --list (overrides --source default)")
    ap.add_argument("--model", default="large-v3-turbo", help="e.g. large-v3-turbo, distil-large-v3, small.en")
    ap.add_argument("--device", default="cuda", choices=["cuda", "cpu"])
    ap.add_argument("--compute-type", default="int8_float16", help="int8_float16, float16, int8 (cpu)")
    ap.add_argument("--step", type=float, default=0.6, help="seconds between partial updates")
    ap.add_argument("--endpoint-ms", type=int, default=500, help="silence that ends a sentence")
    ap.add_argument("--seconds", type=float, help="stop by itself after this many seconds")
    ap.add_argument("--save", help="append finished sentences to this text file")
    args = ap.parse_args()
    os.system("")  # turns on ANSI colours in the Windows console

    if args.list:
        for device in list_devices():
            print(device.label())
        return 0

    if args.download_only:
        from faster_whisper.utils import download_model

        print(f"Downloading {args.model} ...")
        print("Saved to", download_model(args.model))
        return 0

    if args.device_index is not None:
        device = next((d for d in list_devices() if d.index == args.device_index), None)
        if device is None:
            print("No such device index. Run with --list.")
            return 1
    else:
        device = default_device(args.source)
    print(f"Listening to: {device.label()}")

    finals: list[CaptionEvent] = []
    save = open(args.save, "a", encoding="utf-8") if args.save else None

    def show(event: CaptionEvent) -> None:
        width = shutil.get_terminal_size((100, 20)).columns - 2
        if event.kind == "final":
            finals.append(event)
            if save:
                save.write(event.text + "\n")
                save.flush()
            rtf = f", RTF {event.rtf:.2f}" if event.audio_s else ""
            stats = f"  {DIM}[{event.latency_ms:.0f} ms{rtf}]{RESET}"
            sys.stdout.write(f"\r{CLEAR}{event.text}{stats}\n")
        else:
            stable, tentative = event.stable, event.tentative
            drop = len(stable) + 1 + len(tentative) - (width - 3)
            prefix = ""
            if drop > 0:  # keep the newest words on one line
                prefix = "..."
                if drop <= len(stable):
                    stable = stable[drop:]
                else:
                    tentative = tentative[drop - len(stable) - 1:]
                    stable = ""
            sys.stdout.write(f"\r{CLEAR}{prefix}{stable} {DIM}{tentative}{RESET}")
        sys.stdout.flush()

    if args.engine == "google":
        from google_engine import GoogleCaptioner

        key = load_google_key()
        if not key:
            print("No Google API key found. Set PY_CROW_GOOGLE_API_KEY or add it in PyCrow Settings.")
            return 1
        captioner = GoogleCaptioner(
            AudioCapture(device), show, key, language=args.language, model=args.google_model
        )
        print(f"Engine: Google Speech-to-Text ({args.google_model}, {args.language})")
    else:
        setup_cuda_dlls()
        captioner = LiveCaptioner(
            AudioCapture(device),
            show,
            model=args.model,
            device=args.device,
            compute_type=args.compute_type,
            step_s=args.step,
            endpoint_ms=args.endpoint_ms,
        )
        print(f"Loading {args.model} on {args.device} ({args.compute_type}) ...")
    print(f"Ready after {captioner.load():.1f}s. Speak now. Ctrl+C to stop.\n")

    worker = threading.Thread(target=captioner.run, daemon=True)
    worker.start()
    deadline = time.monotonic() + args.seconds if args.seconds else None
    try:
        while worker.is_alive() and (deadline is None or time.monotonic() < deadline):
            time.sleep(0.2)
    except KeyboardInterrupt:
        pass
    captioner.stop()
    worker.join(timeout=3)

    if finals:
        lat = [f.latency_ms for f in finals]
        rtf = [f.rtf for f in finals]
        print(f"\n{len(finals)} sentences | latency median {statistics.median(lat):.0f} ms, "
              f"max {max(lat):.0f} ms | RTF median {statistics.median(rtf):.2f}, max {max(rtf):.2f}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
