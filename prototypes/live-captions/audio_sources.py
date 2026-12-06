"""Windows audio capture for live captions: microphone or PC sound (WASAPI loopback).

Everything is converted to 16 kHz mono float32, which is what Whisper and the VAD want.
No Qt in here, so this can move into src/py_crow_tool/services/ later.
"""
from __future__ import annotations

import queue
from dataclasses import dataclass

import numpy as np

TARGET_RATE = 16_000


@dataclass(frozen=True)
class AudioDevice:
    index: int
    name: str
    kind: str  # "mic" | "loopback"
    rate: int
    channels: int

    def label(self) -> str:
        return f"[{self.index:>2}] {self.kind:<8} {self.name}  ({self.rate} Hz, {self.channels} ch)"


def _pyaudio():
    import pyaudiowpatch as pyaudio

    return pyaudio


def list_devices() -> list[AudioDevice]:
    pyaudio = _pyaudio()
    pa = pyaudio.PyAudio()
    try:
        wasapi = pa.get_host_api_info_by_type(pyaudio.paWASAPI)
        devices: list[AudioDevice] = []
        for info in pa.get_device_info_generator():
            if info["hostApi"] != wasapi["index"] or info["maxInputChannels"] < 1:
                continue
            kind = "loopback" if info.get("isLoopbackDevice") else "mic"
            devices.append(
                AudioDevice(
                    index=info["index"],
                    name=info["name"],
                    kind=kind,
                    rate=int(info["defaultSampleRate"]),
                    channels=int(info["maxInputChannels"]),
                )
            )
        return devices
    finally:
        pa.terminate()


def default_device(kind: str) -> AudioDevice:
    """The device Windows currently uses: default speakers (loopback) or default mic."""
    pyaudio = _pyaudio()
    pa = pyaudio.PyAudio()
    try:
        if kind == "loopback":
            info = pa.get_default_wasapi_loopback()
        else:
            wasapi = pa.get_host_api_info_by_type(pyaudio.paWASAPI)
            info = pa.get_device_info_by_index(wasapi["defaultInputDevice"])
        return AudioDevice(
            index=info["index"],
            name=info["name"],
            kind=kind,
            rate=int(info["defaultSampleRate"]),
            channels=int(info["maxInputChannels"]),
        )
    finally:
        pa.terminate()


def to_16k_mono(raw: bytes, channels: int, rate: int) -> np.ndarray:
    """int16 interleaved bytes at any rate -> float32 mono at 16 kHz."""
    samples = np.frombuffer(raw, dtype=np.int16).astype(np.float32) / 32768.0
    if channels > 1:
        samples = samples[: len(samples) - len(samples) % channels].reshape(-1, channels).mean(axis=1)
    if rate == TARGET_RATE:
        return samples
    if rate % TARGET_RATE == 0:
        # 48 kHz -> 16 kHz: averaging each group of 3 is a cheap low-pass + decimate.
        factor = rate // TARGET_RATE
        usable = len(samples) - len(samples) % factor
        return samples[:usable].reshape(-1, factor).mean(axis=1)
    # 44.1 kHz and friends: linear interpolation is good enough for speech recognition.
    target_len = int(len(samples) * TARGET_RATE / rate)
    if target_len == 0:
        return np.zeros(0, dtype=np.float32)
    positions = np.linspace(0, len(samples) - 1, target_len)
    return np.interp(positions, np.arange(len(samples)), samples).astype(np.float32)


class AudioCapture:
    """Opens one device and pushes 16 kHz mono float32 chunks onto `chunks`."""

    def __init__(self, device: AudioDevice, chunk_ms: int = 30):
        self.device = device
        self.chunks: queue.Queue[np.ndarray] = queue.Queue()
        self._chunk_ms = chunk_ms
        self._pa = None
        self._stream = None

    def start(self) -> None:
        pyaudio = _pyaudio()
        self._pa = pyaudio.PyAudio()
        device = self.device

        def on_audio(in_data, frame_count, time_info, status):
            self.chunks.put(to_16k_mono(in_data, device.channels, device.rate))
            return (None, pyaudio.paContinue)

        self._stream = self._pa.open(
            format=pyaudio.paInt16,
            channels=device.channels,
            rate=device.rate,
            input=True,
            input_device_index=device.index,
            frames_per_buffer=int(device.rate * self._chunk_ms / 1000),
            stream_callback=on_audio,
        )
        self._stream.start_stream()

    def stop(self) -> None:
        if self._stream is not None:
            self._stream.stop_stream()
            self._stream.close()
            self._stream = None
        if self._pa is not None:
            self._pa.terminate()
            self._pa = None
