"""Run Whisper on this Mac with whisper.cpp instead of a cloud API.

A whisper-server process (from `brew install whisper-cpp`) is kept running
with the model loaded, so each recording costs only inference time, not the
second or two it takes to load a model. It listens on 127.0.0.1 only and
speaks the same multipart form as Groq/OpenAI, answering {"text": ...}, so
transcriber.py posts to it like any other provider.

The models are the ggml conversions of the same open weights Groq runs, 5-bit
quantized (accuracy is indistinguishable in practice, a third of the size).
The multilingual primer works the same way locally: whisper.cpp takes the
prompt as preceding text and auto-detects the language just like the API.
"""
import os
import shutil
import signal
import socket
import subprocess
import threading
import time

import requests

from .diagnostics import logger
from .paths import DATA_DIR

MODELS_DIR = DATA_DIR / "models"
PID_FILE = DATA_DIR / "whisper-server.pid"
LOG_FILE = DATA_DIR / "whisper-server.log"

# Mode -> ggml model file. Same split as online: full large-v3 for mixed
# languages, turbo for English.
MODEL_FILES = {
    "multilingual": "ggml-large-v3-q5_0.bin",
    "english": "ggml-large-v3-turbo-q5_0.bin",
}
_DOWNLOAD_BASE = "https://huggingface.co/ggerganov/whisper.cpp/resolve/main/"

# The app gets launchd's bare PATH, not your shell's, so look where Homebrew
# installs rather than trusting PATH alone.
_SERVER_CANDIDATES = (
    "/opt/homebrew/bin/whisper-server",
    "/usr/local/bin/whisper-server",
)
STARTUP_TIMEOUT = 90


class LocalWhisperError(Exception):
    pass


def model_path(mode):
    return MODELS_DIR / MODEL_FILES[mode]


def server_binary():
    for candidate in _SERVER_CANDIDATES:
        if os.access(candidate, os.X_OK):
            return candidate
    return shutil.which("whisper-server")


def missing_requirement(mode):
    """A user-facing reason local mode can't run yet, or None."""
    if not server_binary():
        return "whisper.cpp isn't installed. Run: brew install whisper-cpp"
    if not model_path(mode).exists():
        return f"The local model {MODEL_FILES[mode]} hasn't been downloaded yet."
    return None


def _free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def kill_stale_server():
    """A crash or force-quit leaves the server running, holding ~1.5 GB.
    Only kill the pid if it's still a whisper-server, never a recycled pid."""
    try:
        pid = int(PID_FILE.read_text().strip())
    except (OSError, ValueError):
        return
    try:
        cmd = subprocess.run(["ps", "-o", "command=", "-p", str(pid)],
                             capture_output=True, text=True, timeout=5).stdout
    except Exception:
        cmd = ""
    if "whisper-server" in cmd:
        logger.info("Stopping leftover whisper-server pid=%d", pid)
        try:
            os.kill(pid, signal.SIGTERM)
        except OSError:
            pass
    PID_FILE.unlink(missing_ok=True)


class LocalServer:
    def __init__(self):
        self._lock = threading.Lock()
        self._proc = None
        self._model = None
        self._port = None

    def url(self, mode):
        """Start (or switch) the server for this mode and return its
        inference URL. Blocks until the model is loaded."""
        path = model_path(mode)
        with self._lock:
            if self._proc and self._proc.poll() is None and self._model == path:
                return self._inference_url()
            problem = missing_requirement(mode)
            if problem:
                raise LocalWhisperError(problem)
            self._stop_locked()
            self._start_locked(path)
            return self._inference_url()

    def _inference_url(self):
        return f"http://127.0.0.1:{self._port}/inference"

    def _start_locked(self, path):
        self._port = _free_port()
        cmd = [
            server_binary(), "-m", str(path),
            "--host", "127.0.0.1", "--port", str(self._port),
            "-l", "auto",
            "-t", str(max(4, min(8, (os.cpu_count() or 4) - 2))),
        ]
        logger.info("Starting whisper-server model=%s port=%d", path.name, self._port)
        log = open(LOG_FILE, "ab")
        try:
            self._proc = subprocess.Popen(cmd, stdout=log, stderr=log,
                                          stdin=subprocess.DEVNULL, cwd=str(DATA_DIR))
        finally:
            log.close()
        self._model = path
        PID_FILE.write_text(str(self._proc.pid))

        started = time.monotonic()
        while time.monotonic() - started < STARTUP_TIMEOUT:
            if self._proc.poll() is not None:
                self._proc = None
                raise LocalWhisperError(
                    f"whisper-server exited while loading {path.name}. See {LOG_FILE}")
            try:
                requests.get(f"http://127.0.0.1:{self._port}/", timeout=1)
                logger.info("whisper-server ready in %.1fs", time.monotonic() - started)
                return
            except requests.RequestException:
                time.sleep(0.2)
        self._stop_locked()
        raise LocalWhisperError(f"whisper-server didn't start within {STARTUP_TIMEOUT}s")

    def _stop_locked(self):
        if self._proc and self._proc.poll() is None:
            logger.info("Stopping whisper-server")
            self._proc.terminate()
            try:
                self._proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                self._proc.kill()
        self._proc = None
        self._model = None
        PID_FILE.unlink(missing_ok=True)

    def stop(self):
        with self._lock:
            self._stop_locked()


# Created at import but starts nothing until the first local transcription.
server = LocalServer()


def download_model(mode, progress=None):
    """Download the model for a mode into MODELS_DIR. progress(done, total)
    is called as bytes arrive. Writes to a .part file and renames at the end,
    so an interrupted download never looks like a finished model."""
    name = MODEL_FILES[mode]
    target = model_path(mode)
    if target.exists():
        return target
    MODELS_DIR.mkdir(parents=True, exist_ok=True)
    part = target.with_suffix(target.suffix + ".part")
    logger.info("Downloading local model %s", name)
    with requests.get(_DOWNLOAD_BASE + name, stream=True, timeout=(10, 60)) as r:
        r.raise_for_status()
        total = int(r.headers.get("content-length") or 0)
        done = 0
        with open(part, "wb") as f:
            for chunk in r.iter_content(chunk_size=1 << 20):
                f.write(chunk)
                done += len(chunk)
                if progress:
                    progress(done, total)
    if total and part.stat().st_size != total:
        part.unlink(missing_ok=True)
        raise LocalWhisperError(f"Download of {name} was incomplete")
    part.rename(target)
    logger.info("Downloaded local model %s", name)
    return target
