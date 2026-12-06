"""Tests for the on-demand Whisper runtime (CUDA DLLs + model). No network: httpx.MockTransport."""
from __future__ import annotations

import errno
import hashlib
import io
import json
import os
import re
import shutil
import threading
import zipfile
from collections import namedtuple
from pathlib import Path

import httpx
import pytest

from py_crow_tool.services import whisper_runtime as wr
from py_crow_tool.services.whisper_runtime import (
    CUDA_PACKAGES,
    MODEL_FILES,
    MODEL_REPO,
    DownloadCancelled,
    RuntimeDownloadError,
    WhisperRuntime,
)

HF = f"https://huggingface.co/{MODEL_REPO}/resolve/main/"
HF_MOVED = "https://huggingface.co/moved-org/faster-whisper-large-v3-turbo/resolve/main/"
CDN = "https://cdn.example/model.bin"
FILES_HOST = "https://files.example/"
MODEL_BIN = bytes(range(256)) * 20  # 5120 bytes, stands in for the 1.6 GB model


def sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def make_wheel(dll_name: str, dll_data: bytes, package: str) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_STORED) as wheel:
        wheel.writestr(f"nvidia/{package}/bin/{dll_name}", dll_data)
        wheel.writestr(f"nvidia/{package}/bin/extra_{package}.dll", b"extra " + dll_data[:10])
        wheel.writestr(f"nvidia/{package}/include/{package}.h", b"header")  # not under bin/
        wheel.writestr(f"nvidia/{package}/bin/readme.txt", b"not a dll")  # not a dll
        wheel.writestr(f"nvidia_{package}-1.dist-info/METADATA", b"meta")
    return buffer.getvalue()


class BrokenStream(httpx.SyncByteStream):
    """Delivers part of a body, then drops the connection."""

    def __init__(self, data: bytes, cut: int) -> None:
        self.data, self.cut = data, cut

    def __iter__(self):
        yield self.data[: self.cut]
        raise httpx.ReadError("connection reset")


class BodyStream(httpx.SyncByteStream):
    """A body that has not been read yet; Response(content=...) is pre-read and cannot be streamed."""

    def __init__(self, data: bytes) -> None:
        self.data = data

    def __iter__(self):
        yield self.data


class FakeServer:
    """PyPI + files host + Hugging Face + CDN in one handler, recording every request."""

    def __init__(self, cublas_dll: bytes = b"cublas" * 100, cudnn_dll: bytes = b"cudnn" * 100) -> None:
        self.wheels = {
            "nvidia-cublas-cu12": make_wheel("cublas64_12.dll", cublas_dll, "cublas"),
            "nvidia-cudnn-cu12": make_wheel("cudnn64_9.dll", cudnn_dll, "cudnn"),
        }
        self.model = {name: f"{{\"file\": \"{name}\"}}".encode() for name in MODEL_FILES}
        self.model["model.bin"] = MODEL_BIN
        self.requests: list[httpx.Request] = []
        self.supports_range = True
        self.break_at: dict[str, int] = {}  # url -> bytes to deliver before the connection drops (once)
        self.fail_status: dict[str, list[int]] = {}  # url -> statuses to answer before behaving
        self.bad_wheel_digest = False
        self.bad_model_etag = False
        self.repo_moved = False  # Hugging Face answers 307 to the repo's new name first

    def client(self) -> httpx.Client:
        return httpx.Client(transport=httpx.MockTransport(self.handle), follow_redirects=True)

    def gets(self) -> list[httpx.Request]:
        return [r for r in self.requests if r.method == "GET"]

    # -- handler -----------------------------------------------------------------------------

    def handle(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        url = str(request.url)
        queue = self.fail_status.get(url)
        if queue:
            return httpx.Response(queue.pop(0))
        if url.startswith(HF_MOVED):
            url = HF + url.removeprefix(HF_MOVED)
            request = httpx.Request(request.method, url, headers=request.headers)
        elif self.repo_moved and url.startswith(HF):
            return httpx.Response(307, headers={"location": "/moved-org/" + url.split("/", 4)[4]})
        if url.startswith("https://pypi.org/pypi/"):
            return self._pypi(url)
        if url.startswith(FILES_HOST):
            filename = url.removeprefix(FILES_HOST)
            data = next(w for n, w in self.wheels.items() if filename.startswith(n.replace("-", "_")))
            return self._serve(request, url, data)
        if url.startswith(HF):
            name = url.removeprefix(HF)
            data = self.model[name]
            if name == "model.bin":  # LFS: the real file lives behind a redirect
                etag = "0" * 64 if self.bad_model_etag else sha(data)
                headers = {"x-linked-size": str(len(data)), "x-linked-etag": f'"{etag}"', "location": CDN}
                return httpx.Response(302, headers=headers)
            if request.method == "HEAD":
                return httpx.Response(200, headers={"content-length": str(len(data))})
            return self._serve(request, url, data)
        if url == CDN:
            return self._serve(request, url, self.model["model.bin"])
        return httpx.Response(404)

    def _pypi(self, url: str) -> httpx.Response:
        name = url.split("/")[4]
        data = self.wheels[name]
        filename = f"{name.replace('-', '_')}-1.0-py3-none-win_amd64.whl"
        digest = "f" * 64 if self.bad_wheel_digest else sha(data)
        payload = {
            "urls": [
                {"filename": f"{name}-1.0-py3-none-manylinux1_x86_64.whl", "url": FILES_HOST + "linux.whl",
                 "digests": {"sha256": "a" * 64}, "size": 5},
                {"filename": filename, "url": FILES_HOST + filename, "digests": {"sha256": digest}, "size": len(data)},
            ]
        }
        return httpx.Response(200, content=json.dumps(payload).encode())

    def _serve(self, request: httpx.Request, url: str, data: bytes) -> httpx.Response:
        wanted = request.headers.get("range")
        start = 0
        status = 200
        headers = {}
        if wanted and self.supports_range:
            start = int(re.match(r"bytes=(\d+)-", wanted).group(1))
            if start >= len(data):
                return httpx.Response(416)
            status = 206
            headers["content-range"] = f"bytes {start}-{len(data) - 1}/{len(data)}"
        body = data[start:]
        if url in self.break_at:
            cut = self.break_at.pop(url)
            headers["content-length"] = str(len(body))
            return httpx.Response(status, headers=headers, stream=BrokenStream(body, cut))
        headers["content-length"] = str(len(body))
        return httpx.Response(status, headers=headers, stream=BodyStream(body))


@pytest.fixture(autouse=True)
def isolated_path(tmp_path, monkeypatch):
    """A machine that already has CUDA on PATH must not change the results."""
    empty = tmp_path / "empty-path"
    empty.mkdir()
    monkeypatch.setenv("PATH", str(empty))


@pytest.fixture
def server() -> FakeServer:
    return FakeServer()


def make_runtime(tmp_path: Path, server: FakeServer, **overrides) -> WhisperRuntime:
    runtime = WhisperRuntime(tmp_path / "runtime", client_factory=server.client)
    runtime.MIN_MODEL_BYTES = 1000
    runtime.CUDA_FREE_BYTES = 0
    runtime.MODEL_FREE_BYTES = 0
    runtime.BACKOFF_S = 0
    runtime.CHUNK_SIZE = 64
    for key, value in overrides.items():
        setattr(runtime, key, value)
    return runtime


def run(runtime: WhisperRuntime, cancel: threading.Event | None = None) -> list[tuple[float, str]]:
    events: list[tuple[float, str]] = []
    runtime.download(lambda fraction, message: events.append((fraction, message)), cancel or threading.Event())
    return events


# ---- happy path -------------------------------------------------------------------------------


def test_download_installs_dlls_flat_and_model(tmp_path, server):
    runtime = make_runtime(tmp_path, server)
    assert not runtime.ready()
    events = run(runtime)

    assert runtime.ready() and runtime.cuda_libs_ready() and runtime.model_ready()
    # DLLs are flat in cuda_dir; only bin/*.dll members were taken.
    assert sorted(p.name for p in runtime.cuda_dir.iterdir()) == [
        "cublas64_12.dll", "cudnn64_9.dll", "extra_cublas.dll", "extra_cudnn.dll",
    ]
    assert (runtime.cuda_dir / "cudnn64_9.dll").read_bytes() == b"cudnn" * 100
    for name in MODEL_FILES:
        assert (runtime.model_dir / name).read_bytes() == server.model[name]
    # Wheels and partial files are gone.
    assert not runtime.root.joinpath("downloads").exists()
    assert not list(runtime.model_dir.glob("*.part"))
    # Progress is monotone, spans the whole job and ends at 1.
    fractions = [f for f, _ in events]
    assert fractions == sorted(fractions) and fractions[-1] == 1.0 and all(0 <= f <= 1 for f in fractions)
    assert max(f for f in fractions[:-1]) < 1.0


def test_model_comes_through_the_lfs_redirect(tmp_path, server):
    runtime = make_runtime(tmp_path, server)
    run(runtime)
    heads = [r for r in server.requests if r.method == "HEAD"]
    assert len(heads) == len(MODEL_FILES)
    assert any(str(r.url) == CDN for r in server.gets())
    # The GET asked for the raw bytes, so Range offsets match the stored file.
    assert all(r.headers["accept-encoding"] == "identity" for r in server.gets() if str(r.url).startswith(("https://cdn", HF)))


def test_renamed_repo_redirect_is_followed_for_size_and_checksum(tmp_path, server):
    runtime = make_runtime(tmp_path, server)
    server.repo_moved = True
    server.bad_model_etag = True  # proves the checksum from the moved repo's headers was used
    with pytest.raises(RuntimeDownloadError, match="damaged"):
        run(runtime)
    server.bad_model_etag = False
    run(runtime)
    assert (runtime.model_dir / "model.bin").read_bytes() == MODEL_BIN


def test_progress_message_reports_megabytes(tmp_path):
    server = FakeServer(cudnn_dll=os.urandom(2_500_000))
    runtime = make_runtime(tmp_path, server, CHUNK_SIZE=1 << 20)
    messages = [m for _, m in run(runtime)]
    assert any(re.fullmatch(r"Downloading cuDNN libraries: \d+ of 2 MB", m) for m in messages)
    assert any(m.startswith("Downloading cuBLAS libraries") for m in messages)
    assert any(m.startswith("Downloading speech model") for m in messages)


def test_second_download_makes_no_requests(tmp_path, server):
    runtime = make_runtime(tmp_path, server)
    run(runtime)
    server.requests.clear()
    events = run(runtime)
    assert server.requests == []
    assert events[-1][0] == 1.0


# ---- resume, retry, cancel --------------------------------------------------------------------


def test_resume_requests_range_and_finishes(tmp_path, server):
    runtime = make_runtime(tmp_path, server)
    # What a killed app leaves behind: a partial model.bin.part.
    runtime.model_dir.mkdir(parents=True)
    part = runtime.model_dir / "model.bin.part"
    part.write_bytes(MODEL_BIN[:1000])

    run(runtime)
    ranged = [r for r in server.gets() if str(r.url) == CDN]
    assert [r.headers.get("range") for r in ranged] == ["bytes=1000-"]
    assert (runtime.model_dir / "model.bin").read_bytes() == MODEL_BIN
    assert not part.exists()


def test_dropped_connection_is_retried_within_one_call(tmp_path, server):
    runtime = make_runtime(tmp_path, server)
    server.break_at[CDN] = 704  # a multiple of CHUNK_SIZE: a partial chunk is lost with the connection
    run(runtime)
    ranged = [r.headers.get("range") for r in server.gets() if str(r.url) == CDN]
    assert ranged == [None, "bytes=704-"]
    assert (runtime.model_dir / "model.bin").read_bytes() == MODEL_BIN


def test_connection_that_keeps_dropping_gives_up_when_it_makes_no_progress(tmp_path, server):
    runtime = make_runtime(tmp_path, server, RETRIES=1)
    original = server.handle

    def always_break(request):
        if str(request.url) == CDN:
            server.break_at[CDN] = 0
        return original(request)

    runtime._client_factory = lambda: httpx.Client(transport=httpx.MockTransport(always_break), follow_redirects=True)
    with pytest.raises(RuntimeDownloadError, match="connection was interrupted"):
        run(runtime)
    assert len([r for r in server.gets() if str(r.url) == CDN]) == 2


def test_server_ignoring_range_restarts_from_zero(tmp_path, server):
    runtime = make_runtime(tmp_path, server)
    server.supports_range = False
    runtime.model_dir.mkdir(parents=True)
    (runtime.model_dir / "model.bin.part").write_bytes(MODEL_BIN[:1000])

    events = run(runtime)
    assert [r.headers.get("range") for r in server.gets() if str(r.url) == CDN] == ["bytes=1000-"]
    assert (runtime.model_dir / "model.bin").read_bytes() == MODEL_BIN  # not 1000 bytes + a whole copy
    assert events[-1][0] == 1.0


def test_stale_partial_larger_than_the_file_is_discarded(tmp_path, server):
    runtime = make_runtime(tmp_path, server)
    runtime.model_dir.mkdir(parents=True)
    (runtime.model_dir / "model.bin.part").write_bytes(b"x" * (len(MODEL_BIN) + 50))
    run(runtime)
    assert [r.headers.get("range") for r in server.gets() if str(r.url) == CDN] == [None]
    assert (runtime.model_dir / "model.bin").read_bytes() == MODEL_BIN


def test_transient_503_is_retried(tmp_path, server):
    runtime = make_runtime(tmp_path, server)
    server.fail_status["https://pypi.org/pypi/nvidia-cudnn-cu12/9.29.0.40/json"] = [503, 503]
    server.fail_status[CDN] = [503]
    run(runtime)
    assert runtime.ready()
    pypi_calls = [r for r in server.requests if "cudnn-cu12/9.29" in str(r.url)]
    assert len(pypi_calls) == 3
    assert len([r for r in server.gets() if str(r.url) == CDN]) == 2


def test_persistent_503_gives_up_with_friendly_message(tmp_path, server):
    runtime = make_runtime(tmp_path, server, RETRIES=2)
    server.fail_status[CDN] = [503] * 10
    with pytest.raises(RuntimeDownloadError, match="speech model failed: the server had a problem"):
        run(runtime)
    assert len([r for r in server.gets() if str(r.url) == CDN]) == 3


def test_no_internet_message(tmp_path):
    def refuse(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("getaddrinfo failed")

    runtime = make_runtime(tmp_path, FakeServer(), RETRIES=1,
                           _client_factory=lambda: httpx.Client(transport=httpx.MockTransport(refuse)))
    with pytest.raises(RuntimeDownloadError, match="No internet connection"):
        run(runtime)


def test_missing_file_is_a_clear_error(tmp_path, server):
    runtime = make_runtime(tmp_path, server)
    server.fail_status[CDN] = [404]
    with pytest.raises(RuntimeDownloadError, match="HTTP 404"):
        run(runtime)


def test_cancel_keeps_partial_file_and_next_run_resumes(tmp_path, server):
    runtime = make_runtime(tmp_path, server)
    cancel = threading.Event()
    calls = 0

    def progress(fraction: float, message: str) -> None:
        nonlocal calls
        if message.startswith("Downloading speech model"):
            calls += 1
        if calls == 30:  # a few small files, then well inside model.bin (80 chunks)
            cancel.set()

    with pytest.raises(DownloadCancelled):
        runtime.download(progress, cancel)
    part = runtime.model_dir / "model.bin.part"
    kept = part.stat().st_size
    assert 0 < kept < len(MODEL_BIN)
    assert not (runtime.model_dir / "model.bin").exists()

    server.requests.clear()
    run(runtime)
    assert [r.headers.get("range") for r in server.gets() if str(r.url) == CDN] == [f"bytes={kept}-"]
    assert (runtime.model_dir / "model.bin").read_bytes() == MODEL_BIN
    assert not part.exists()


def test_cancel_before_start_downloads_nothing(tmp_path, server):
    runtime = make_runtime(tmp_path, server)
    cancel = threading.Event()
    cancel.set()
    with pytest.raises(DownloadCancelled):
        run(runtime, cancel)
    assert server.gets() == []


# ---- verification -----------------------------------------------------------------------------


def test_wheel_sha256_mismatch_removes_file(tmp_path, server):
    runtime = make_runtime(tmp_path, server)
    server.bad_wheel_digest = True
    with pytest.raises(RuntimeDownloadError, match="damaged"):
        run(runtime)
    assert list(runtime.root.joinpath("downloads").iterdir()) == []
    assert not runtime.cuda_dir.exists() or list(runtime.cuda_dir.iterdir()) == []


def test_model_sha256_mismatch_removes_file(tmp_path, server):
    runtime = make_runtime(tmp_path, server)
    server.bad_model_etag = True
    with pytest.raises(RuntimeDownloadError, match="damaged"):
        run(runtime)
    assert not (runtime.model_dir / "model.bin").exists()
    assert not (runtime.model_dir / "model.bin.part").exists()
    assert not runtime.model_ready()


# ---- CUDA already present ---------------------------------------------------------------------


def test_cuda_on_path_skips_cuda_download(tmp_path, server, monkeypatch):
    elsewhere = tmp_path / "cuda-toolkit" / "bin"
    elsewhere.mkdir(parents=True)
    (elsewhere / "cublas64_12.dll").write_bytes(b"x")
    (elsewhere / "cudnn64_9.dll").write_bytes(b"x")
    monkeypatch.setenv("PATH", os.pathsep.join(["", str(tmp_path / "nowhere"), str(elsewhere)]))
    runtime = make_runtime(tmp_path, server)
    assert runtime.cuda_libs_ready()
    run(runtime)
    assert not any(r.url.host == "pypi.org" for r in server.requests)
    assert not runtime.cuda_dir.exists() or list(runtime.cuda_dir.iterdir()) == []
    assert runtime.ready()


def test_only_one_library_on_path_is_not_enough(tmp_path, server, monkeypatch):
    elsewhere = tmp_path / "half"
    elsewhere.mkdir()
    (elsewhere / "cublas64_12.dll").write_bytes(b"x")
    monkeypatch.setenv("PATH", str(elsewhere))
    runtime = make_runtime(tmp_path, server)
    assert not runtime.cuda_libs_ready()
    run(runtime)
    # cuBLAS is on PATH but the PATH check is all-or-nothing, so both were fetched into cuda_dir.
    assert (runtime.cuda_dir / "cudnn64_9.dll").exists()


def test_partly_installed_cuda_only_fetches_the_missing_package(tmp_path, server):
    runtime = make_runtime(tmp_path, server)
    runtime.cuda_dir.mkdir(parents=True)
    (runtime.cuda_dir / "cublas64_12.dll").write_bytes(b"already here")
    run(runtime)
    assert (runtime.cuda_dir / "cublas64_12.dll").read_bytes() == b"already here"
    assert (runtime.cuda_dir / "cudnn64_9.dll").exists()
    assert not any("cublas" in str(r.url) for r in server.requests)


# ---- state ------------------------------------------------------------------------------------


def test_model_ready_semantics(tmp_path, server):
    runtime = make_runtime(tmp_path, server)
    assert not runtime.model_ready()
    runtime.model_dir.mkdir(parents=True)
    for name in MODEL_FILES:
        (runtime.model_dir / name).write_bytes(b"x" * 10)
    assert not runtime.model_ready()  # model.bin too small
    (runtime.model_dir / "model.bin").write_bytes(b"x" * 1000)
    assert runtime.model_ready()
    (runtime.model_dir / "vocabulary.json").unlink()
    assert not runtime.model_ready()


def test_ready_needs_both(tmp_path, server):
    runtime = make_runtime(tmp_path, server)
    runtime.model_dir.mkdir(parents=True)
    for name in MODEL_FILES:
        (runtime.model_dir / name).write_bytes(b"x" * 2000)
    assert runtime.model_ready() and not runtime.ready()
    runtime.cuda_dir.mkdir()
    for name in ("cublas64_12.dll", "cudnn64_9.dll"):
        (runtime.cuda_dir / name).write_bytes(b"x")
    assert runtime.ready()


def test_default_min_model_bytes_is_one_gigabyte():
    assert WhisperRuntime.MIN_MODEL_BYTES == 1_000_000_000


def test_default_root_uses_env_override(tmp_path, monkeypatch):
    monkeypatch.setenv("PY_CROW_CAPTIONS_RUNTIME", str(tmp_path / "custom"))
    runtime = WhisperRuntime()
    assert runtime.root == tmp_path / "custom"
    assert runtime.model_dir == tmp_path / "custom" / "model"
    assert runtime.cuda_dir == tmp_path / "custom" / "cuda"


def test_default_root_is_in_user_data(monkeypatch):
    monkeypatch.delenv("PY_CROW_CAPTIONS_RUNTIME", raising=False)
    assert WhisperRuntime().root.name == "captions-runtime"


def test_pinned_packages_and_files():
    assert CUDA_PACKAGES == (("nvidia-cublas-cu12", "12.9.2.10"), ("nvidia-cudnn-cu12", "9.29.0.40"))
    assert MODEL_REPO == "mobiuslabsgmbh/faster-whisper-large-v3-turbo"


def test_gpu_present_is_false_off_windows_or_without_driver(monkeypatch):
    monkeypatch.setattr(wr.sys, "platform", "linux")
    assert WhisperRuntime().gpu_present() is False


def test_gpu_present_handles_missing_driver(monkeypatch):
    import ctypes

    def missing(name):
        raise OSError("not found")

    monkeypatch.setattr(wr.sys, "platform", "win32")
    monkeypatch.setattr(ctypes, "WinDLL", missing, raising=False)
    assert WhisperRuntime().gpu_present() is False
    monkeypatch.setattr(ctypes, "WinDLL", lambda name: object(), raising=False)
    assert WhisperRuntime().gpu_present() is True


def test_activate_is_idempotent_and_tolerates_missing_dir(tmp_path, server, monkeypatch):
    added: list[str] = []

    class Handle:
        def close(self) -> None:
            pass

    monkeypatch.setattr(os, "add_dll_directory", lambda path: added.append(path) or Handle(), raising=False)
    runtime = make_runtime(tmp_path, server)
    runtime.activate()  # cuda_dir does not exist yet
    assert added == [] and str(runtime.cuda_dir) not in os.environ["PATH"]

    runtime.cuda_dir.mkdir(parents=True)
    runtime.activate()
    runtime.activate()
    assert added == [str(runtime.cuda_dir)]
    assert os.environ["PATH"].split(os.pathsep)[0] == str(runtime.cuda_dir)
    assert os.environ["PATH"].split(os.pathsep).count(str(runtime.cuda_dir)) == 1
    assert runtime._dll_handle is not None


def test_remove_deletes_everything(tmp_path, server):
    runtime = make_runtime(tmp_path, server)
    run(runtime)
    runtime.remove()
    assert not runtime.root.exists()
    assert not runtime.ready()
    runtime.remove()  # nothing left: still fine


def test_remove_reports_locked_files(tmp_path, server, monkeypatch):
    runtime = make_runtime(tmp_path, server)
    runtime.root.mkdir()

    def locked(path):
        raise PermissionError(errno.EACCES, "Access is denied")

    monkeypatch.setattr(shutil, "rmtree", locked)
    with pytest.raises(RuntimeDownloadError, match="Could not delete"):
        runtime.remove()


# ---- disk space -------------------------------------------------------------------------------


def test_low_disk_space_fails_fast(tmp_path, server, monkeypatch):
    usage = namedtuple("usage", "total used free")
    monkeypatch.setattr(shutil, "disk_usage", lambda path: usage(10**10, 10**10 - 10**6, 10**6))
    runtime = make_runtime(tmp_path, server, CUDA_FREE_BYTES=1_700_000_000, MODEL_FREE_BYTES=1_650_000_000)
    with pytest.raises(RuntimeDownloadError, match=r"Not enough disk space.*about 3\.4 GB"):
        run(runtime)
    assert server.requests == []
    assert not runtime.root.exists()


def test_disk_space_is_only_needed_for_what_is_missing(tmp_path, server, monkeypatch):
    runtime = make_runtime(tmp_path, server)
    run(runtime)
    shutil.rmtree(runtime.model_dir)
    usage = namedtuple("usage", "total used free")
    monkeypatch.setattr(shutil, "disk_usage", lambda path: usage(10**10, 0, 2_000_000_000))
    runtime.MODEL_FREE_BYTES = 1_650_000_000
    runtime.CUDA_FREE_BYTES = 1_700_000_000  # would not fit, but the DLLs are already there
    run(runtime)
    assert runtime.ready()


def test_write_failure_with_full_disk_is_friendly(tmp_path, server, monkeypatch):
    runtime = make_runtime(tmp_path, server, CUDA_FREE_BYTES=1_700_000_000, MODEL_FREE_BYTES=1_650_000_000)

    def full(*args, **kwargs):
        raise OSError(errno.ENOSPC, "No space left on device")

    monkeypatch.setattr(runtime, "_fetch", full)
    with pytest.raises(RuntimeDownloadError, match="Not enough disk space.*3 GB"):
        run(runtime)
