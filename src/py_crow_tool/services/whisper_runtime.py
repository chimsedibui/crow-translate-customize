"""Local Whisper runtime: the NVIDIA CUDA libraries and the speech model, fetched on demand.

Nothing here touches Qt. The ~1.2 GB of CUDA DLLs and the ~1.6 GB model are far too big for the
exe, so they are downloaded once, on the user's explicit click, into the user's app-data folder:

* The DLLs come out of NVIDIA's own pip wheels (pinned versions on PyPI). A wheel is just a zip, so
  the ``bin/*.dll`` members are copied flat into ``cuda/`` and the wheel is thrown away.
* The model comes from Hugging Face, file by file.

Every download resumes where it stopped (``.part`` files), is verified against a published sha256
when there is one, and only gets its final name after that, so a crash never leaves a file that
looks finished but is not.
"""
from __future__ import annotations

import errno
import hashlib
import os
import re
import shutil
import sys
import threading
import zipfile
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

import httpx
import platformdirs

CUDA_PACKAGES = (("nvidia-cublas-cu12", "12.9.2.10"), ("nvidia-cudnn-cu12", "9.29.0.40"))
MODEL_REPO = "mobiuslabsgmbh/faster-whisper-large-v3-turbo"
MODEL_FILES = ("config.json", "preprocessor_config.json", "tokenizer.json", "vocabulary.json", "model.bin")

# The DLL whose presence means "this package is fully installed". It is extracted last, so a
# crash in the middle of an extraction never leaves the marker behind.
_CUDA_MARKERS = {"nvidia-cublas-cu12": "cublas64_12.dll", "nvidia-cudnn-cu12": "cudnn64_9.dll"}
_PYPI_JSON = "https://pypi.org/pypi/{name}/{version}/json"
_MODEL_URL = "https://huggingface.co/{repo}/resolve/main/{file}"
_SHA256 = re.compile(r"[0-9a-f]{64}")
_MB = 1_000_000

ProgressCallback = Callable[[float, str], None]


class DownloadCancelled(Exception):
    """The user cancelled; partial files are kept so the next attempt resumes."""


class RuntimeDownloadError(Exception):
    """A download problem, worded for the end user."""


class _Retryable(Exception):
    """An attempt failed in a way worth retrying (carries what to tell the user if it keeps failing)."""

    def __init__(self, reason: str, *, offline: bool = False) -> None:
        super().__init__(reason)
        self.reason = reason
        self.offline = offline


@dataclass
class _Piece:
    """One file to download."""

    what: str  # "Download of the speech model": start of the error message
    label: str  # "speech model": shown in the progress message
    url: str
    part: Path
    final: Path
    size: int | None
    sha256: str | None
    package: str | None = None  # set for CUDA wheels


def _default_client() -> httpx.Client:
    # Redirects are followed by default (file downloads); the one call that must see the redirect
    # itself (the Hugging Face HEAD) opts out per request.
    return httpx.Client(
        follow_redirects=True,
        timeout=httpx.Timeout(30, read=60),
        headers={"User-Agent": "PyCrowTool"},
    )


class WhisperRuntime:
    MIN_MODEL_BYTES = 1_000_000_000  # model.bin is ~1.6 GB; anything under 1 GB is not the model
    # Disk space needed up front (wheel + extracted DLLs at the peak, model with some headroom).
    CUDA_FREE_BYTES = 1_700_000_000
    MODEL_FREE_BYTES = 1_650_000_000
    CHUNK_SIZE = 1 << 20
    RETRIES = 5  # consecutive failed attempts on one request before giving up
    BACKOFF_S = 1.0  # first wait; grows linearly

    def __init__(self, root: Path | None = None, *, client_factory: Callable[[], httpx.Client] | None = None) -> None:
        if root is None:
            override = os.environ.get("PY_CROW_CAPTIONS_RUNTIME")
            root = Path(override) if override else platformdirs.user_data_path("PyCrowTool", "CrowTranslate") / "captions-runtime"
        self.root = Path(root)
        self._client_factory = client_factory or _default_client
        self._dll_handle: object | None = None
        self._activated = False

    # ---- locations -------------------------------------------------------------------------

    @property
    def model_dir(self) -> Path:
        return self.root / "model"

    @property
    def cuda_dir(self) -> Path:
        return self.root / "cuda"

    @property
    def _downloads_dir(self) -> Path:
        return self.root / "downloads"

    # ---- state -----------------------------------------------------------------------------

    def gpu_present(self) -> bool:
        """True when an NVIDIA driver is installed (it provides nvcuda.dll)."""
        if sys.platform != "win32":
            return False
        try:
            import ctypes

            ctypes.WinDLL("nvcuda")
        except OSError:
            return False
        return True

    def cuda_libs_ready(self) -> bool:
        """cuBLAS and cuDNN are in our folder, or already installed somewhere on PATH."""
        names = tuple(_CUDA_MARKERS.values())
        if all((self.cuda_dir / name).is_file() for name in names):
            return True
        entries = [Path(entry) for entry in os.environ.get("PATH", "").split(os.pathsep) if entry]
        return all(any((entry / name).is_file() for entry in entries) for name in names)

    def model_ready(self) -> bool:
        try:
            if not all((self.model_dir / name).is_file() for name in MODEL_FILES):
                return False
            return (self.model_dir / "model.bin").stat().st_size >= self.MIN_MODEL_BYTES
        except OSError:
            return False

    def ready(self) -> bool:
        return self.cuda_libs_ready() and self.model_ready()

    def activate(self) -> None:
        """Make our CUDA DLLs loadable by this process. Safe to call repeatedly."""
        if self._activated or not self.cuda_dir.is_dir():
            return
        directory = str(self.cuda_dir)
        if hasattr(os, "add_dll_directory"):
            # The handle must stay referenced: the directory is dropped from the search path when it is closed.
            self._dll_handle = os.add_dll_directory(directory)
        current = os.environ.get("PATH", "")
        if directory not in current.split(os.pathsep):
            os.environ["PATH"] = directory + os.pathsep + current if current else directory
        self._activated = True

    def remove(self) -> None:
        """Delete everything this class downloaded."""
        if not self.root.exists():
            return
        try:
            shutil.rmtree(self.root)
        except OSError as error:
            # Windows refuses to delete a DLL or model file that is still loaded.
            raise RuntimeDownloadError(
                f"Could not delete the local captions data ({error.strerror or error}). "
                "Stop the captions, close any program using it and try again."
            ) from error

    # ---- download --------------------------------------------------------------------------

    def download(self, progress: ProgressCallback, cancel: threading.Event) -> None:
        """Fetch whatever is missing. Blocking: run it on a worker thread."""
        try:
            self._download(progress, cancel)
        except (DownloadCancelled, RuntimeDownloadError):
            raise
        except OSError as error:
            raise self._os_failure(error) from error
        except httpx.HTTPError as error:  # defensive: should have been mapped already
            raise RuntimeDownloadError("The download was interrupted. Check your internet connection and try again.") from error

    def _download(self, progress: ProgressCallback, cancel: threading.Event) -> None:
        packages: list[tuple[str, str]] = []
        if not self.cuda_libs_ready():
            packages = [(n, v) for n, v in CUDA_PACKAGES if not (self.cuda_dir / _CUDA_MARKERS[n]).is_file()]
        model_files = [f for f in MODEL_FILES if not (self.model_dir / f).is_file()]
        if not packages and not model_files:
            progress(1.0, "Everything is already downloaded")
            return

        self._check_disk_space(bool(packages), bool(model_files))
        for directory in (self.root, self.cuda_dir, self.model_dir, self._downloads_dir):
            directory.mkdir(parents=True, exist_ok=True)

        with self._client_factory() as client:
            progress(0.0, "Checking what needs to be downloaded...")
            pieces = [self._wheel_piece(client, name, version, cancel) for name, version in packages]
            pieces += [self._model_piece(client, name, cancel) for name in model_files]
            known = [p.size for p in pieces if p.size is not None]
            total = sum(known)
            finished = 0  # bytes of pieces that are completely done

            def overall(extra: int) -> float:
                # Held below 1.0 until everything is verified and installed (and when a size is unknown).
                return min((finished + extra) / total, 0.99) if total else 0.0

            def report(piece: _Piece, done: int) -> None:
                if piece.size and piece.size >= _MB:
                    detail = f": {done // _MB} of {piece.size // _MB} MB"
                elif done >= _MB:
                    detail = f": {done // _MB} MB"
                else:
                    detail = ""
                progress(overall(done), f"Downloading {piece.label}{detail}")

            for piece in pieces:
                if cancel.is_set():
                    raise DownloadCancelled()
                # A wheel that was verified and renamed before a crash only needs installing.
                if not (piece.package and piece.final.is_file()):
                    self._fetch(client, piece, cancel, lambda done, p=piece: report(p, done))
                    self._verify(piece, cancel, lambda p=piece: progress(overall(p.size or 0), f"Verifying {p.label}..."))
                    os.replace(piece.part, piece.final)
                if piece.package:
                    progress(overall(piece.size or 0), f"Installing {piece.label}...")
                    self._install_wheel(piece)
                finished += piece.size or 0
        try:
            self._downloads_dir.rmdir()  # only succeeds when empty
        except OSError:
            pass
        progress(1.0, "Download complete")

    # ---- metadata --------------------------------------------------------------------------

    def _wheel_piece(self, client: httpx.Client, name: str, version: str, cancel: threading.Event) -> _Piece:
        what = "Download of the NVIDIA libraries"
        label = "cuDNN libraries" if "cudnn" in name else "cuBLAS libraries"
        response = self._send(client, "GET", _PYPI_JSON.format(name=name, version=version), cancel, what)
        self._require_ok(response, what)
        try:
            files = response.json()["urls"]
            entry = next(f for f in files if str(f["filename"]).endswith("win_amd64.whl"))
            url = str(entry["url"])
            filename = Path(str(entry["filename"])).name
        except (ValueError, KeyError, TypeError, StopIteration) as error:
            raise RuntimeDownloadError(f"{what} failed: no Windows build of {name} {version} was found.") from error
        digest = str(entry.get("digests", {}).get("sha256") or "").lower()
        size = entry.get("size")
        return _Piece(
            what=what,
            label=label,
            url=url,
            part=self._downloads_dir / (filename + ".part"),
            final=self._downloads_dir / filename,
            size=size if isinstance(size, int) and size > 0 else None,
            sha256=digest if _SHA256.fullmatch(digest) else None,
            package=name,
        )

    def _model_piece(self, client: httpx.Client, name: str, cancel: threading.Event) -> _Piece:
        what = "Download of the speech model"
        url = _MODEL_URL.format(repo=MODEL_REPO, file=name)
        # Look at the redirect itself: for large (LFS) files Hugging Face puts the real size and
        # sha256 in x-linked-* headers of the 302. Small files answer 200 with no checksum.
        response = self._send(client, "HEAD", url, cancel, what, follow_redirects=False)
        # A renamed repo answers 307 to its new path on the same host first; follow those hops
        # (not the CDN hop, which is the one carrying x-linked-size).
        for _ in range(5):
            target = response.headers.get("location")
            if not (response.is_redirect and target) or "x-linked-size" in response.headers:
                break
            moved = response.url.join(target)
            if moved.host != response.url.host:
                break
            response = self._send(client, "HEAD", str(moved), cancel, what, follow_redirects=False)
        size: int | None = None
        digest: str | None = None
        linked = response.headers.get("x-linked-size")
        if linked and linked.isdigit():
            size = int(linked)
            etag = response.headers.get("x-linked-etag", "").strip()
            etag = etag.removeprefix("W/").strip('"').lower()
            digest = etag if _SHA256.fullmatch(etag) else None
        elif response.status_code == 200:
            length = response.headers.get("content-length", "")
            size = int(length) if length.isdigit() else None
        elif not response.is_redirect:
            self._require_ok(response, what)
        return _Piece(
            what=what,
            label="speech model",
            url=url,
            part=self.model_dir / (name + ".part"),
            final=self.model_dir / name,
            size=size,
            sha256=digest,
        )

    # ---- transfer --------------------------------------------------------------------------

    def _fetch(self, client: httpx.Client, piece: _Piece, cancel: threading.Event, on_bytes: Callable[[int], None]) -> None:
        """Download one piece into its .part file, resuming and retrying as needed."""
        failures = 0
        while True:
            if cancel.is_set():
                raise DownloadCancelled()
            offset = piece.part.stat().st_size if piece.part.exists() else 0
            if piece.size is not None and offset > piece.size:
                piece.part.unlink()
                offset = 0
            if piece.size is not None and offset == piece.size:
                on_bytes(offset)
                return
            on_bytes(offset)
            try:
                if self._stream(client, piece, offset, cancel, on_bytes):
                    return
                problem = _Retryable("the connection was interrupted")  # body ended short
            except _Retryable as error:
                problem = error
            # An attempt that moved the file forward does not count against the retry budget:
            # on a flaky line a 1.6 GB file needs many resumes.
            new_offset = piece.part.stat().st_size if piece.part.exists() else 0
            failures = 0 if new_offset > offset else failures + 1
            if failures > self.RETRIES:
                raise self._friendly(problem, piece.what)
            self._pause(max(failures, 1), cancel)

    def _stream(self, client: httpx.Client, piece: _Piece, offset: int, cancel: threading.Event, on_bytes: Callable[[int], None]) -> bool:
        """One GET attempt. True when the file is complete; False when the body ended short."""
        headers = {"Accept-Encoding": "identity"}  # identity: Range offsets must match stored bytes
        if offset:
            headers["Range"] = f"bytes={offset}-"
        try:
            with client.stream("GET", piece.url, headers=headers, follow_redirects=True) as response:
                if response.status_code == 416:  # our partial file is not usable; start over
                    piece.part.unlink(missing_ok=True)
                    raise _Retryable("the server rejected the resume request")
                if response.status_code >= 500:
                    raise _Retryable(f"the server had a problem (HTTP {response.status_code})")
                self._require_ok(response, piece.what)
                position = offset
                if offset and response.status_code == 206 and self._range_start(response) in (None, offset):
                    mode = "ab"
                else:
                    mode, position = "wb", 0  # no resume support (plain 200): restart from zero
                with piece.part.open(mode) as out:
                    for chunk in response.iter_raw(self.CHUNK_SIZE):
                        if cancel.is_set():
                            raise DownloadCancelled()
                        out.write(chunk)
                        position += len(chunk)
                        on_bytes(position)
        except httpx.TransportError as error:
            raise _Retryable(str(error) or type(error).__name__, offline=isinstance(error, (httpx.ConnectError, httpx.ConnectTimeout))) from error
        if piece.size is not None:
            if position > piece.size:
                piece.part.unlink(missing_ok=True)
                raise RuntimeDownloadError(f"{piece.what} failed: the file was larger than expected. Try again.")
            return position == piece.size
        return True

    @staticmethod
    def _range_start(response: httpx.Response) -> int | None:
        match = re.match(r"bytes (\d+)-", response.headers.get("content-range", ""))
        return int(match.group(1)) if match else None

    def _send(self, client: httpx.Client, method: str, url: str, cancel: threading.Event, what: str, **kwargs) -> httpx.Response:
        """A small request (metadata) with the same retry rules as the big transfers."""
        failures = 0
        while True:
            if cancel.is_set():
                raise DownloadCancelled()
            try:
                response = client.request(method, url, **kwargs)
                if response.status_code < 500:
                    return response
                problem = _Retryable(f"the server had a problem (HTTP {response.status_code})")
            except httpx.TransportError as error:
                problem = _Retryable(str(error) or type(error).__name__, offline=isinstance(error, (httpx.ConnectError, httpx.ConnectTimeout)))
            failures += 1
            if failures > self.RETRIES:
                raise self._friendly(problem, what)
            self._pause(failures, cancel)

    def _pause(self, failures: int, cancel: threading.Event) -> None:
        if cancel.wait(self.BACKOFF_S * failures):
            raise DownloadCancelled()

    # ---- verification and install ----------------------------------------------------------

    def _verify(self, piece: _Piece, cancel: threading.Event, announce: Callable[[], None]) -> None:
        if piece.size is not None and piece.part.stat().st_size != piece.size:
            piece.part.unlink(missing_ok=True)
            raise RuntimeDownloadError(f"{piece.what} failed: the file arrived incomplete. Try again.")
        if piece.sha256 is None:
            return
        announce()
        digest = hashlib.sha256()
        with piece.part.open("rb") as handle:
            while chunk := handle.read(self.CHUNK_SIZE):
                if cancel.is_set():
                    raise DownloadCancelled()
                digest.update(chunk)
        if digest.hexdigest() != piece.sha256:
            piece.part.unlink(missing_ok=True)
            raise RuntimeDownloadError(f"{piece.what} failed: the downloaded file was damaged (checksum mismatch). Try again.")

    def _install_wheel(self, piece: _Piece) -> None:
        """Copy the wheel's bin/*.dll files flat into cuda/, then delete the wheel."""
        marker = _CUDA_MARKERS[piece.package or ""]
        try:
            with zipfile.ZipFile(piece.final) as wheel:
                members = [i for i in wheel.infolist() if i.filename.lower().endswith(".dll") and "/bin/" in i.filename]
                if not any(Path(i.filename).name.lower() == marker for i in members):
                    raise RuntimeDownloadError(f"{piece.what} failed: the package did not contain {marker}.")
                members.sort(key=lambda i: Path(i.filename).name.lower() == marker)  # marker goes last
                for info in members:
                    target = self.cuda_dir / Path(info.filename).name
                    temp = target.with_name(target.name + ".tmp")
                    with wheel.open(info) as source, temp.open("wb") as out:
                        shutil.copyfileobj(source, out, self.CHUNK_SIZE)
                    os.replace(temp, target)  # never leave half a DLL under its real name
        except zipfile.BadZipFile as error:
            piece.final.unlink(missing_ok=True)
            raise RuntimeDownloadError(f"{piece.what} failed: the downloaded package was damaged. Try again.") from error
        piece.final.unlink(missing_ok=True)

    # ---- errors ----------------------------------------------------------------------------

    def _check_disk_space(self, need_cuda: bool, need_model: bool) -> None:
        need = (self.CUDA_FREE_BYTES if need_cuda else 0) + (self.MODEL_FREE_BYTES if need_model else 0)
        probe = self.root
        while not probe.exists() and probe != probe.parent:
            probe = probe.parent  # the folder is created later; measure the drive it will be on
        try:
            free = shutil.disk_usage(probe).free
        except OSError:
            return  # cannot tell; let the download itself find out
        if free < need:
            raise RuntimeDownloadError(
                f"Not enough disk space: the download needs about {need / 1e9:.1f} GB free, "
                f"but only {free / 1e9:.1f} GB is available on that drive."
            )

    def _os_failure(self, error: OSError) -> RuntimeDownloadError:
        if error.errno == errno.ENOSPC:
            need = (self.CUDA_FREE_BYTES + self.MODEL_FREE_BYTES) / 1e9
            return RuntimeDownloadError(f"Not enough disk space: the download needs about {need:.0f} GB free. Free some space and try again.")
        return RuntimeDownloadError(f"Could not write to {self.root} ({error.strerror or error}).")

    @staticmethod
    def _require_ok(response: httpx.Response, what: str) -> None:
        if response.status_code >= 400:
            raise RuntimeDownloadError(f"{what} failed: the server answered HTTP {response.status_code} for {response.url.host}.")

    @staticmethod
    def _friendly(problem: _Retryable, what: str) -> RuntimeDownloadError:
        if problem.offline:
            return RuntimeDownloadError("No internet connection. Check your network and try again.")
        if problem.reason.startswith("the server"):
            return RuntimeDownloadError(f"{what} failed: {problem.reason}. Try again later.")
        return RuntimeDownloadError(f"{what} failed: the connection was interrupted. Check your internet connection and try again.")
