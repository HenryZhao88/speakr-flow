"""Keep the local Core ML Whisper server warm across recordings."""
import os
from pathlib import Path
import platform
import signal
import socket
import subprocess
import sys
import threading
import time

import requests
from AppKit import (NSWorkspace, NSWorkspaceLaunchAsync, NSWorkspaceLaunchConfigurationArguments,
                    NSWorkspaceLaunchNewInstance, NSWorkspaceLaunchWithoutActivation,
                    NSWorkspaceLaunchWithoutAddingToRecents)
from Foundation import NSURL

from .coreml_models import MODEL_FILES, download_model, model_path
from .diagnostics import logger
from .paths import DATA_DIR, PROJECT_ROOT

PID_FILE = DATA_DIR / "whisper-server.pid"
LOG_FILE = DATA_DIR / "whisper-server.log"
# Core ML specializes each newly installed model for this Mac on first load.
STARTUP_TIMEOUT = 600


class LocalWhisperError(Exception):
    pass


def server_binary():
    if getattr(sys, "frozen", False):
        path = Path(sys.executable).parent.parent / "Resources" / "native"
    else:
        path = PROJECT_ROOT / "build" / "native"
    path = path / "SpeakrWhisper.app" / "Contents" / "MacOS" / "SpeakrWhisper"
    return str(path) if os.access(path, os.X_OK) else None


def runtime_requirement():
    if platform.machine() != "arm64" or int(platform.mac_ver()[0].split(".")[0] or 0) < 14:
        return "Local Core ML transcription requires Apple silicon and macOS 14 or later."
    if not server_binary():
        return "The local Whisper helper is missing. Rebuild SpeakrFlow with scripts/build_native.py."
    return None


def missing_requirement(mode):
    problem = runtime_requirement()
    if problem:
        return problem
    if not model_path(mode).is_dir():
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
    # Match both this helper and an orphan left by the previous app version.
    if (server_binary() and cmd.startswith(server_binary() + " ")) or (
        cmd.startswith(("/opt/homebrew/bin/whisper-server -m ", "/usr/local/bin/whisper-server -m "))
        and str(DATA_DIR / "models") in cmd
    ):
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
            if self._proc and not self._proc.isTerminated() and self._model == path:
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
        # Launch Services supplies the app identity that aned uses to cache
        # specialized graphs. Direct exec can silently send Core ML to CPU.
        app_url = NSURL.fileURLWithPath_(str(Path(server_binary()).parents[2]))
        options = (NSWorkspaceLaunchAsync | NSWorkspaceLaunchNewInstance | NSWorkspaceLaunchWithoutActivation
                   | NSWorkspaceLaunchWithoutAddingToRecents)
        arguments = {NSWorkspaceLaunchConfigurationArguments: [str(path), str(self._port), str(LOG_FILE)]}
        logger.info("Starting Core ML Whisper model=%s port=%d", path.name, self._port)
        self._proc, error = NSWorkspace.sharedWorkspace().launchApplicationAtURL_options_configuration_error_(
            app_url, options, arguments, None
        )
        if not self._proc:
            raise LocalWhisperError(f"Could not launch the local Whisper helper: {error}")
        self._model = path
        PID_FILE.write_text(str(self._proc.processIdentifier()))

        started = time.monotonic()
        while time.monotonic() - started < STARTUP_TIMEOUT:
            if self._proc.isTerminated():
                self._stop_locked()
                raise LocalWhisperError(
                    f"whisper-server exited while loading {path.name}. See {LOG_FILE}")
            try:
                health = requests.get(f"http://127.0.0.1:{self._port}/health", timeout=1)
                if health.json() != {"model": path.name, "pid": str(self._proc.processIdentifier())}:
                    self._stop_locked()
                    raise LocalWhisperError("Local Whisper helper identity mismatch")
                logger.info("whisper-server ready in %.1fs", time.monotonic() - started)
                return
            except (requests.RequestException, ValueError):
                time.sleep(0.2)
        self._stop_locked()
        raise LocalWhisperError(f"whisper-server didn't start within {STARTUP_TIMEOUT}s")

    def _stop_locked(self):
        if self._proc and not self._proc.isTerminated():
            logger.info("Stopping whisper-server")
            pid = self._proc.processIdentifier()
            try:
                os.kill(pid, signal.SIGTERM)
                deadline = time.monotonic() + 5
                while time.monotonic() < deadline:
                    os.kill(pid, 0)
                    time.sleep(0.05)
                self._proc.forceTerminate()
            except ProcessLookupError:
                pass
        self._proc = None
        self._model = None
        PID_FILE.unlink(missing_ok=True)

    def stop(self):
        with self._lock:
            self._stop_locked()


# Created at import but starts nothing until the first local transcription.
server = LocalServer()
