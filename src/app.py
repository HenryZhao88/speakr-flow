import atexit
import io
import sys
import threading
import time
from pathlib import Path

import objc
import rumps
import pyperclip
from dotenv import load_dotenv
from AppKit import NSWorkspace, NSWorkspaceDidWakeNotification
from Foundation import (
    NSObject,
    NSProcessInfo,
    NSActivityUserInitiatedAllowingIdleSystemSleep,
)
from PyObjCTools import AppHelper

from . import (archive, config, env_file, history, local_whisper, paste, settings_window,
               status, transcript_search)
from .diagnostics import logger
from .paths import ENV_FILE
from .recorder import Recorder
from .transcriber import transcribe, TranscriptionError
from .hotkey import HoldHotkey


load_dotenv(ENV_FILE)


def _resolve_asset(filename):
    """Find an asset whether running from source or inside the py2app bundle."""
    here = Path(__file__).resolve().parent.parent
    candidates = [
        here / "assets" / filename,
        Path(sys.executable).resolve().parent.parent / "Resources" / "assets" / filename,
    ]
    for c in candidates:
        if c.exists():
            return str(c)
    return None


PROVIDERS = ["groq", "openai"]


class _WakeObserver(NSObject):
    """Bridges NSWorkspaceDidWakeNotification to a plain Python callback."""

    def initWithHandler_(self, handler):
        self = objc.super(_WakeObserver, self).init()
        if self is None:
            return None
        self._handler = handler
        return self

    def workspaceDidWake_(self, _notification):
        self._handler()


class SpeakrFlowApp(rumps.App):
    def __init__(self):
        self.icon_idle = _resolve_asset("menubar_icon.png")
        self.icon_recording = _resolve_asset("menubar_icon_recording.png")

        super().__init__(
            "SpeakrFlow",
            icon=self.icon_idle,
            template=True,
            quit_button=None,  # type: ignore[arg-type]  # rumps stubs say str but None is valid
        )
        self.cfg = config.load()
        logger.info("Configuration provider=%s model=%s hotkey=%s env=%s",
                    self.cfg["provider"], self.cfg["model"], self.cfg["hotkey"], ENV_FILE)
        self.recorder = Recorder(self.cfg["input_device_uid"])
        self.recorder.prepare_call_capture()
        self.hotkey = None
        self.busy = False
        self.recording = False
        self._state_lock = threading.RLock()

        self._transcribe_started = None
        self.status_item = rumps.MenuItem(status.status_line("idle"))
        self.status_item.set_callback(None)
        self.last_item = rumps.MenuItem("Last: —")
        self.last_item.set_callback(None)
        self._status_timer = rumps.Timer(self._tick_transcribing, 1)
        # Local mode: model downloads in flight (mode -> status text).
        self._downloads = {}
        self._downloads_lock = threading.Lock()
        self.download_item = None
        local_whisper.kill_stale_server()
        atexit.register(local_whisper.server.stop)

        self._build_menu()
        self._start_hotkey()
        self.hotkey_watchdog = rumps.Timer(self._check_hotkey, 30)
        self.hotkey_watchdog.start()

        # First run with no key: open Settings so the user can paste one in.
        # Saving it there creates the .env automatically.
        if (self.cfg["engine"] == "online" and self.cfg["provider"] == "groq"
                and not env_file.get_key("GROQ_API_KEY")):
            self._first_run_timer = rumps.Timer(self._prompt_for_key, 1)
            self._first_run_timer.start()

        self._activity_token = None
        self._prevent_app_nap()
        if self.cfg["engine"] == "local":
            self._prepare_local()
        self._wake_observer = _WakeObserver.alloc().initWithHandler_(self._on_wake)
        NSWorkspace.sharedWorkspace().notificationCenter().addObserver_selector_name_object_(
            self._wake_observer,
            "workspaceDidWake:",
            NSWorkspaceDidWakeNotification,
            None,
        )

    def _prompt_for_key(self, timer):
        timer.stop()
        self.open_settings(None)

    def _prevent_app_nap(self):
        """App Nap can throttle us enough that macOS kills the event tap."""
        try:
            self._activity_token = NSProcessInfo.processInfo().beginActivityWithOptions_reason_(
                NSActivityUserInitiatedAllowingIdleSystemSleep,
                "SpeakrFlow listens for a global hotkey",
            )
        except Exception as e:
            logger.warning("Could not disable App Nap: %s", e)

    def _on_wake(self):
        # Dark wakes fire this every ~30s overnight, so re-enable the existing
        # tap rather than building a new listener each time.
        if self.hotkey and self.hotkey.ensure_enabled():
            return
        logger.info("System woke from sleep; restarting hotkey listener")
        self._start_hotkey()

    # ---------- icon state ----------

    def _set_recording_icon(self, recording):
        if recording and self.icon_recording:
            self.icon = self.icon_recording
            self.template = False  # render the actual red, don't auto-tint
        else:
            self.icon = self.icon_idle
            self.template = True

    # ---------- status ----------

    def _set_state(self, state):
        """Main-thread only: sync icon, menu bar title, and status menu item."""
        self.status_item.title = status.status_line(state)
        self._set_recording_icon(state == "recording")
        if state in ("finishing", "transcribing"):
            self._transcribe_started = time.monotonic()
            self.title = status.transcribing_title(0)
            self._status_timer.start()
        else:
            self._status_timer.stop()
            self._transcribe_started = None
            self.title = None

    def _set_state_later(self, state):
        AppHelper.callAfter(self._set_state, state)

    def _tick_transcribing(self, _):
        if self._transcribe_started is not None:
            elapsed = time.monotonic() - self._transcribe_started
            self.title = status.transcribing_title(elapsed)

    def _finish_attempt(self, ok, detail):
        self.last_item.title = status.last_line(ok, detail, time.time())
        self._set_state("idle")
        # Refreshes history and whether "Retry Last Recording" is enabled.
        self._rebuild_menu()

    # ---------- menu ----------

    def _build_menu(self):
        # rumps.App auto-creates self.menu as a Menu object; we only ever call
        # .add() on it, never reassign — keeps type checkers from getting confused.
        self.menu.add(self.status_item)
        self.menu.add(self.last_item)
        retry = rumps.MenuItem("Retry Last Recording")
        # Only clickable when the newest recording never got a transcript.
        retry.set_callback(self.retry_last if archive.retryable_recording() else None)
        self.menu.add(retry)
        self.menu.add(rumps.separator)

        self.provider_menu = rumps.MenuItem("Provider")
        for p in PROVIDERS:
            item = rumps.MenuItem(p.capitalize(), callback=self._make_provider_cb(p))
            item.state = 1 if self.cfg["provider"] == p else 0
            self.provider_menu.add(item)

        self.menu.add(self.provider_menu)
        self.menu.add(rumps.separator)
        self._add_mode_items()
        self.menu.add(rumps.separator)
        self._add_engine_items()
        self.menu.add(rumps.separator)
        self._add_history_items()
        self.menu.add(rumps.separator)
        self.menu.add(rumps.MenuItem("Clear History", callback=self.clear_history))
        self.menu.add(rumps.MenuItem("Reload .env", callback=self.reload_env))
        self.menu.add(rumps.separator)
        self.menu.add(rumps.MenuItem("Search Transcripts…", callback=self.open_search))
        self.menu.add(rumps.MenuItem("Settings…", callback=self.open_settings))
        self.menu.add(rumps.MenuItem("Call Microphone Mode…", callback=self.open_microphone_mode))
        self.menu.add(rumps.MenuItem("Quit SpeakrFlow", callback=self.quit))

    def _add_mode_items(self):
        """One click to switch modes, no Settings window."""
        header = rumps.MenuItem("Mode")
        header.set_callback(None)
        self.menu.add(header)
        for mode in config.MODES:
            item = rumps.MenuItem(config.MODE_LABELS[mode], callback=self._make_mode_cb(mode))
            item.state = 1 if self.cfg["mode"] == mode else 0
            self.menu.add(item)

    def _make_mode_cb(self, mode):
        def cb(_):
            self.cfg["mode"] = mode
            self.cfg = config.save(self.cfg)
            logger.info("Transcription mode set to %s", mode)
            if self.cfg["engine"] == "local":
                self._prepare_local()
            self._rebuild_menu()
        return cb

    def _add_engine_items(self):
        header = rumps.MenuItem("Engine")
        header.set_callback(None)
        self.menu.add(header)
        labels = {
            "online": f"Online ({self.cfg['provider'].capitalize()})",
            "local": "Local (on this Mac)",
        }
        for engine in config.ENGINES:
            item = rumps.MenuItem(labels[engine], callback=self._make_engine_cb(engine))
            item.state = 1 if self.cfg["engine"] == engine else 0
            self.menu.add(item)
        self.download_item = None
        status_text = self._download_status()
        if status_text:
            self.download_item = rumps.MenuItem(status_text)
            self.download_item.set_callback(None)
            self.menu.add(self.download_item)

    def _make_engine_cb(self, engine):
        def cb(_):
            self.cfg["engine"] = engine
            self.cfg = config.save(self.cfg)
            logger.info("Transcription engine set to %s", engine)
            if engine == "local":
                self._prepare_local()
            else:
                # Frees the ~1.5 GB the loaded model holds.
                threading.Thread(target=local_whisper.server.stop, daemon=True).start()
            self._rebuild_menu()
        return cb

    # ---------- local Core ML Whisper ----------

    def _download_status(self):
        with self._downloads_lock:
            return next(iter(self._downloads.values()), "")

    def _show_download_status(self):
        """Main-thread only."""
        text = self._download_status()
        if bool(text) != bool(self.download_item):
            self._rebuild_menu()
        elif self.download_item:
            self.download_item.title = text

    def _prepare_local(self):
        """Download the current mode's model if needed, then load it, in the
        background so the first local recording doesn't wait for either."""
        mode = self.cfg["mode"]
        problem = local_whisper.runtime_requirement()
        if problem:
            self._error(problem)
            return
        with self._downloads_lock:
            if mode in self._downloads:
                return
            self._downloads[mode] = ("Loading local model…" if local_whisper.model_path(mode).is_dir()
                                     else "Downloading local model…")

        def progress(done, total):
            pct = int(done * 100 / total) if total else 0
            text = (f"Downloading local model… {pct}% of {total / 1e9:.1f} GB"
                    if total else f"Downloading local model… {done / 1e6:.0f} MB")
            with self._downloads_lock:
                changed = self._downloads.get(mode) != text
                self._downloads[mode] = text
            if changed:
                AppHelper.callAfter(self._show_download_status)

        def worker():
            try:
                AppHelper.callAfter(self._show_download_status)
                if not local_whisper.model_path(mode).is_dir():
                    local_whisper.download_model(mode, progress)
                    with self._downloads_lock:
                        self._downloads[mode] = "Loading local model…"
                    AppHelper.callAfter(self._show_download_status)
                if self.cfg["engine"] == "local" and self.cfg["mode"] == mode:
                    local_whisper.server.url(mode)  # load it now, not on first use
            except Exception as e:
                logger.exception("Preparing local mode failed")
                self._error(f"Local mode: {e}")
            finally:
                with self._downloads_lock:
                    self._downloads.pop(mode, None)
                AppHelper.callAfter(self._show_download_status)

        threading.Thread(target=worker, daemon=True).start()

    def quit(self, _):
        local_whisper.server.stop()
        rumps.quit_application()

    def _add_history_items(self):
        """Append history items in their current spot in the menu."""
        entries = history.load()
        if not entries:
            empty = rumps.MenuItem("(no transcriptions yet)")
            empty.set_callback(None)
            self.menu.add(empty)
            return
        for entry in entries[:5]:
            preview = entry["text"].replace("\n", " ")
            if len(preview) > 60:
                preview = preview[:57] + "…"
            self.menu.add(rumps.MenuItem(
                preview,
                callback=lambda _, t=entry["text"]: self._copy(t),
            ))

    def _rebuild_menu(self):
        """Wipe and re-add — simplest way to refresh history without
        worrying about which keys to delete."""
        for key in list(self.menu.keys()):
            del self.menu[key]
        self._build_menu()

    def _copy(self, text):
        pyperclip.copy(text)
        rumps.notification("SpeakrFlow", "Copied to clipboard", text[:80])

    def _make_provider_cb(self, name):
        def cb(_):
            self.cfg["provider"] = name
            self.cfg = config.save(self.cfg)
            for item in self.provider_menu.values():
                item.state = 1 if item.title.lower() == name else 0
        return cb

    def clear_history(self, _):
        history.clear()
        self._rebuild_menu()

    def reload_env(self, _):
        load_dotenv(ENV_FILE, override=True)
        rumps.notification("SpeakrFlow", "Reloaded .env", str(ENV_FILE))

    # ---------- settings ----------

    def open_settings(self, _):
        settings_window.open_settings(
            on_save=self._on_settings_saved,
            on_history_change=self._rebuild_menu,
        )

    def open_search(self, _):
        transcript_search.open_search()

    def open_microphone_mode(self, _):
        from .voice_capture import show_microphone_modes
        show_microphone_modes()

    def _on_settings_saved(self, new_cfg):
        old_hotkey = self.cfg["hotkey"]
        self.cfg = config.normalize(new_cfg)
        self.recorder.select_input(self.cfg["input_device_uid"])
        if self.cfg["hotkey"] != old_hotkey:
            self._start_hotkey()
        self._rebuild_menu()

    # ---------- recording ----------

    def _start_hotkey(self):
        if self.hotkey:
            self.hotkey.stop()
        self.hotkey = HoldHotkey(
            self.cfg["hotkey"],
            on_press=self._on_hotkey_down,
            on_release=self._on_hotkey_up,
        )
        self.hotkey.start()

    def _check_hotkey(self, _):
        with self._state_lock:
            if self.recording:
                return
            hotkey = self.hotkey
        if not hotkey or not hotkey.ensure_enabled():
            logger.warning("Hotkey listener stopped; restarting")
            self._start_hotkey()

    def _on_hotkey_down(self):
        with self._state_lock:
            if self.busy or self.recording:
                return
            self.recording = True
        self._set_state_later("recording")
        try:
            self.recorder.start()
            logger.info("Recording started")
        except Exception as e:
            with self._state_lock:
                self.recording = False
            self._set_state_later("idle")
            self._error(f"Mic failed: {e}")

    def _on_hotkey_up(self):
        with self._state_lock:
            if self.busy or not self.recording:
                return
            self.recording = False
            self.busy = True
            cfg = dict(self.cfg)
        # Closing the mic is a separate stage from the network request.
        self._set_state_later("finishing")

        def load():
            wav, skip_reason = self.recorder.stop()
            if wav is None:
                logger.info("Recording skipped: %s", skip_reason)
                return None, None, f"skipped: {skip_reason}"

            # Save a copy to Downloads so the user can see it while processing
            from .paths import RECORDING_FILE
            try:
                with open(RECORDING_FILE, "wb") as f:
                    f.write(wav.getvalue())
            except Exception as e:
                logger.warning("Failed to save recording copy: %s", e)

            archive_number = None
            try:
                archive_number = archive.save_recording(wav.getvalue())
                logger.info("Archived recording #%d", archive_number)
            except Exception as e:
                logger.warning("Failed to archive recording: %s", e)
            return wav, archive_number, ""

        self._start_transcription(cfg, load)

    def retry_last(self, _):
        """Re-send the newest archived recording whose transcription failed."""
        with self._state_lock:
            if self.busy or self.recording:
                return
            target = archive.retryable_recording()
            if target is None:
                return
            self.busy = True
            cfg = dict(self.cfg)
        number, audio_path = target
        logger.info("Retrying archived recording #%d", number)

        def load():
            return io.BytesIO(audio_path.read_bytes()), number, ""

        self._start_transcription(cfg, load)

    def _start_transcription(self, cfg, load):
        """Run load() -> (wav or None, archive number, skip detail), then
        transcribe, archive, and paste on a background thread. The caller must
        already have set self.busy."""

        def worker():
            ok = False
            detail = ""
            archive_number = None
            try:
                wav, archive_number, detail = load()
                if wav is None:
                    return

                self._set_state_later("transcribing")
                text = transcribe(
                    wav,
                    provider=config.provider_for(cfg),
                    model=config.model_for(cfg),
                    language=cfg["language"],
                    prompt=cfg["prompt"],
                    multilingual=cfg["mode"] == "multilingual",
                )
                if not text:
                    logger.info("Skipped: empty transcript")
                    detail = "skipped: empty transcript"
                    return
                ok = True
                logger.info("Transcription succeeded: %d characters", len(text))
                detail = text
                history.add(text, limit=cfg["history_limit"])
                try:
                    archive.save_transcript(text, archive_number)
                except Exception as e:
                    logger.warning("Failed to archive transcript: %s", e)
                if cfg["auto_paste"]:
                    try:
                        paste.paste_text(text)
                    except Exception as e:
                        pyperclip.copy(text)
                        self._error(f"Paste failed; copied to clipboard instead: {e}")
                else:
                    pyperclip.copy(text)
            except TranscriptionError as e:
                detail = str(e)
                downloading = self._download_status()
                if cfg["engine"] == "local" and downloading:
                    detail = (f"{downloading} Your recording is saved: use "
                              "Retry Last Recording once the download finishes.")
                self._error(detail)
            except Exception as e:
                logger.exception("Transcription worker failed")
                detail = f"Unexpected: {e}"
                self._error(detail)
            finally:
                # Clean up the recording copy now that we have a response (or error)
                from .paths import RECORDING_FILE
                try:
                    if RECORDING_FILE.exists():
                        RECORDING_FILE.unlink()
                except Exception as e:
                    logger.warning("Failed to delete recording copy: %s", e)

                with self._state_lock:
                    self.busy = False
                # NSMenu changes from a background thread don't flush reliably,
                # so the menu rebuild happens in _finish_attempt on the main loop.
                AppHelper.callAfter(self._finish_attempt, ok, detail)
                if archive_number is not None:
                    AppHelper.callAfter(transcript_search.refresh_if_open)

        threading.Thread(target=worker, daemon=True).start()

    def _error(self, msg):
        logger.error("%s", msg)
        AppHelper.callAfter(self._notify_error, msg)

    def _notify_error(self, msg):
        try:
            rumps.notification("SpeakrFlow", "Error", msg)
        except Exception:
            pass


def _hide_dock_icon():
    """Make this a menu-bar-only app at runtime.

    The py2app bundle uses LSUIElement, but `python run.py` launches under
    the Python framework binary, which shows a rocket in the Dock. Switching
    the activation policy to Accessory hides it for source runs too.
    """
    try:
        from AppKit import NSApplication  # type: ignore[import-not-found]
        # NSApplicationActivationPolicyAccessory = 1
        NSApplication.sharedApplication().setActivationPolicy_(1)
    except Exception:
        pass


def main():
    _hide_dock_icon()
    SpeakrFlowApp().run()


if __name__ == "__main__":
    main()
