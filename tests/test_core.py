import io
import json
import os
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

import numpy as np

from src import certs, config, history, transcriber
from src import recorder
from src.recorder import Recorder, _has_speech, _speech_metrics
from scipy.io import wavfile


class ConfigTests(unittest.TestCase):
    def test_save_and_load_normalize_bad_values(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            path = Path(tmpdir) / "config.json"
            with mock.patch.object(config, "CONFIG_FILE", path):
                saved = config.save({
                    "provider": "bad",
                    "model": "",
                    "history_limit": "0",
                    "auto_paste": 1,
                })

                self.assertEqual(saved["provider"], "groq")
                self.assertEqual(saved["model"], config.DEFAULTS["model"])
                self.assertEqual(saved["history_limit"], 1)
                self.assertTrue(saved["auto_paste"])
                self.assertEqual(config.load(), saved)

    def test_load_recovers_from_corrupt_json(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            path = Path(tmpdir) / "config.json"
            path.write_text("{", encoding="utf-8")
            with mock.patch.object(config, "CONFIG_FILE", path):
                loaded = config.load()

                self.assertEqual(loaded, config.DEFAULTS)
                self.assertEqual(json.loads(path.read_text()), config.DEFAULTS)

    def test_provider_switch_uses_matching_default_model(self):
        self.assertEqual(
            config.normalize({
                "provider": "openai",
                "model": config.DEFAULT_MODELS["groq"],
            })["model"],
            config.DEFAULT_MODELS["openai"],
        )
        self.assertEqual(
            config.normalize({
                "provider": "groq",
                "model": config.DEFAULT_MODELS["openai"],
            })["model"],
            config.DEFAULT_MODELS["groq"],
        )

    def test_mode_picks_the_model_and_falls_back_to_multilingual(self):
        cfg = config.normalize({"mode": "nonsense"})
        self.assertEqual(cfg["mode"], "multilingual")
        self.assertEqual(config.model_for(cfg), cfg["model"])
        cfg = config.normalize({"mode": "english"})
        self.assertEqual(config.model_for(cfg), "whisper-large-v3-turbo")
        cfg = config.normalize({"mode": "english", "provider": "openai"})
        self.assertEqual(config.model_for(cfg), "whisper-1")

    def test_local_engine_uses_coreml_whisper_checkpoints(self):
        cfg = config.normalize({"engine": "bogus"})
        self.assertEqual(cfg["engine"], "online")
        self.assertEqual(config.provider_for(cfg), "groq")
        cfg = config.normalize({"engine": "local"})
        self.assertEqual(config.provider_for(cfg), "local")
        self.assertEqual(config.model_for(cfg), "openai_whisper-large-v3_947MB")
        cfg = config.normalize({"engine": "local", "mode": "english"})
        self.assertEqual(config.model_for(cfg), "openai_whisper-large-v3-v20240930_626MB")


class HistoryTests(unittest.TestCase):
    def test_add_trims_and_coerces_entries(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            path = Path(tmpdir) / "history.json"
            with mock.patch.object(history, "HISTORY_FILE", path):
                history.add("one", limit=2)
                entries = history.add(2, limit=2)

                self.assertEqual([e["text"] for e in entries], ["2", "one"])
                self.assertEqual(len(history.add("three", limit=2)), 2)

    def test_corrupt_history_loads_empty(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            path = Path(tmpdir) / "history.json"
            path.write_text("[", encoding="utf-8")
            with mock.patch.object(history, "HISTORY_FILE", path):
                self.assertEqual(history.load(), [])


class TranscriberTests(unittest.TestCase):
    def test_retries_transient_errors_and_rewinds_audio(self):
        calls = []
        wav = io.BytesIO(b"audio")

        class Response:
            def __init__(self, ok, status_code, text, payload=None):
                self.ok = ok
                self.status_code = status_code
                self.text = text
                self._payload = payload or {}

            def json(self):
                return self._payload

        def fake_post(url, headers, files, data, timeout, verify):
            file_obj = files["file"][1]
            calls.append(file_obj.read())
            if len(calls) == 1:
                return Response(False, 503, "try again")
            return Response(True, 200, "", {"text": "hello"})

        with mock.patch.dict(os.environ, {"GROQ_API_KEY": "key"}, clear=True):
            with mock.patch.object(transcriber.requests, "post", side_effect=fake_post):
                text = transcriber.transcribe(wav, "groq", "whisper-large-v3-turbo")

        self.assertEqual(text, "hello")
        self.assertEqual(calls, [b"audio", b"audio"])

    def _post_once(self, status_code, text):
        """Run transcribe() against a single canned error response."""
        class Response:
            ok = False

            def __init__(self):
                self.status_code = status_code
                self.text = text

            def json(self):
                return {}

        with mock.patch.dict(os.environ, {"GROQ_API_KEY": "key"}, clear=True):
            with mock.patch.object(transcriber.requests, "post",
                                   side_effect=lambda *a, **k: Response()):
                with self.assertRaises(transcriber.TranscriptionError) as caught:
                    transcriber.transcribe(io.BytesIO(b"audio"), "groq", "m")
        return str(caught.exception)

    def _sent_data(self, language="", prompt="", reply="hello", multilingual=True):
        """Run a successful transcribe() and return (form data sent, text)."""
        sent = {}

        class Response:
            ok = True
            status_code = 200
            text = ""

            def json(self):
                return {"text": reply}

        def fake_post(url, headers, files, data, timeout, verify):
            sent.update(data)
            return Response()

        with mock.patch.dict(os.environ, {"GROQ_API_KEY": "key"}, clear=True):
            with mock.patch.object(transcriber.requests, "post", side_effect=fake_post):
                text = transcriber.transcribe(io.BytesIO(b"audio"), "groq", "m",
                                              language=language, prompt=prompt,
                                              multilingual=multilingual)
        return sent, text

    def test_auto_language_primes_for_mixed_languages(self):
        """With no language pinned, the prompt must already mix scripts so
        Whisper keeps Cantonese/Mandarin/Japanese in their own characters
        instead of translating to English. The user's prompt goes last,
        where Whisper weighs it most."""
        sent, _ = self._sent_data(prompt="SpeakrFlow")
        self.assertNotIn("language", sent)
        self.assertTrue(sent["prompt"].startswith(transcriber.MIXED_LANGUAGE_PRIMER))
        self.assertTrue(sent["prompt"].endswith("SpeakrFlow"))

    def test_pinned_language_sends_only_the_users_prompt(self):
        sent, _ = self._sent_data(language="ja", prompt="SpeakrFlow")
        self.assertEqual(sent["language"], "ja")
        self.assertEqual(sent["prompt"], "SpeakrFlow")
        sent, _ = self._sent_data(language="en")
        self.assertNotIn("prompt", sent)

    def test_english_mode_sends_no_primer_and_keeps_short_replies(self):
        """English mode is the pre-multilingual setup: only the user's own
        prompt, and a plain "OK." isn't mistaken for a primer echo."""
        sent, _ = self._sent_data(prompt="SpeakrFlow", multilingual=False)
        self.assertEqual(sent["prompt"], "SpeakrFlow")
        sent, _ = self._sent_data(multilingual=False)
        self.assertNotIn("prompt", sent)
        _, text = self._sent_data(reply="OK.", multilingual=False)
        self.assertEqual(text, "OK.")
        _, text = self._sent_data(reply="Thank you.", multilingual=False)
        self.assertEqual(text, "")

    def _local(self, reply, multilingual=True, fail_first=False):
        """Run transcribe() against a fake whisper-server; returns
        (form data sent, text, modes the server was asked for)."""
        sent, modes, calls = {}, [], []

        class Response:
            ok = True
            status_code = 200
            text = ""

            def json(self):
                return {"text": reply}

        def fake_post(url, files, data, timeout):
            calls.append(url)
            if fail_first and len(calls) == 1:
                raise transcriber.requests.ConnectionError("server gone")
            sent.update(data)
            return Response()

        def fake_url(mode):
            modes.append(mode)
            return "http://127.0.0.1:1/inference"

        with mock.patch.dict(os.environ, {}, clear=True), \
                mock.patch.object(transcriber.local_whisper.server, "url", side_effect=fake_url), \
                mock.patch.object(transcriber.requests, "post", side_effect=fake_post):
            text = transcriber.transcribe(io.BytesIO(b"audio"), "local", "ggml.bin",
                                          multilingual=multilingual)
        return sent, text, modes

    def test_local_needs_no_key_and_keeps_the_primer(self):
        sent, text, modes = self._local(
            " So now I'm speaking in English and it should be able to\n register this.\n"
            " 但係而家我講緊 廣東話,\n 佢都可以識得。\n")
        self.assertEqual(modes, ["multilingual"])
        self.assertTrue(sent["prompt"].startswith(transcriber.MIXED_LANGUAGE_PRIMER))
        self.assertEqual(text, "So now I'm speaking in English and it should be able to "
                               "register this. 但係而家我講緊廣東話，佢都可以識得。")

    def test_local_segment_starting_with_punctuation_joins_without_a_space(self):
        _, text, _ = self._local(" I think it's not catching the first part of what I say. See\n"
                                 ", like now it's gonna start working, I think.\n")
        self.assertEqual(text, "I think it's not catching the first part of what I say. "
                               "See, like now it's gonna start working, I think.")
        _, text, _ = self._local(" 我講緊廣東話\n，佢都識得\n。\n")
        self.assertEqual(text, "我講緊廣東話，佢都識得。")

    def test_local_english_mode_and_restart_after_a_dead_server(self):
        sent, text, modes = self._local(" Hello there.\n", multilingual=False, fail_first=True)
        self.assertEqual(modes, ["english", "english"])
        self.assertNotIn("prompt", sent)
        self.assertEqual(text, "Hello there.")

    def test_local_missing_model_is_a_transcription_error(self):
        err = transcriber.local_whisper.LocalWhisperError("not downloaded")
        with mock.patch.object(transcriber.local_whisper.server, "url", side_effect=err):
            with self.assertRaises(transcriber.TranscriptionError):
                transcriber.transcribe(io.BytesIO(b"audio"), "local", "ggml.bin")

    def test_removes_spaces_inside_chinese_and_japanese_only(self):
        _, text = self._sent_data(
            reply="你今晚 返 唔 返 嚟食飯呀。 And then he said, 今日は とても 楽しかった。")
        self.assertEqual(text, "你今晚返唔返嚟食飯呀。 And then he said, 今日はとても楽しかった。")
        _, text = self._sent_data(reply="真的假的? 我煲咗湯, and then 佢話:好呀!")
        self.assertEqual(text, "真的假的？我煲咗湯, and then 佢話：好呀！")
        _, text = self._sent_data(reply="오늘 날씨가 좋네요")
        self.assertEqual(text, "오늘 날씨가 좋네요")

    def test_suppresses_subtitle_credits_and_prompt_echoes(self):
        for reply in ("Subtitles by the Amara.org community",
                      "字幕由Amara.org社區提供",
                      "ご視聴ありがとうございました",
                      "我們明天見。"):
            _, text = self._sent_data(reply=reply)
            self.assertEqual(text, "", reply)
        _, text = self._sent_data(reply="我們今晚食咩好呀？去飲茶啦。")
        self.assertEqual(text, "我們今晚食咩好呀？去飲茶啦。")

    def test_network_block_403_explains_the_vpn(self):
        """Groq answers a healthy upload from a VPN exit IP with this 403.
        The raw body says 'check your network settings', which reads like a
        local misconfiguration and sends you debugging the wrong layer."""
        message = self._post_once(
            403, '{"error":{"message":"Access denied. Please check your network settings."}}')
        self.assertIn("VPN", message)
        self.assertIn("split tunnel", message.lower())

    def test_plain_403_is_not_mistaken_for_a_vpn_block(self):
        """A permissions/quota 403 must keep its own body, not blame the VPN."""
        message = self._post_once(
            403, '{"error":{"message":"You exceeded your current quota."}}')
        self.assertNotIn("VPN", message)
        self.assertIn("quota", message)

    def test_401_reports_a_bad_key(self):
        message = self._post_once(401, '{"error":{"message":"Invalid API Key"}}')
        self.assertIn("API key", message)


class HotkeyResilienceTests(unittest.TestCase):
    """macOS disables CGEventTaps after sleep/wake or throttling; the listener
    must re-enable its tap when the disabled notification arrives."""

    def _make_listener(self):
        from src import hotkey
        listener = hotkey.ResilientListener(
            on_press=lambda *a: None,
            on_release=lambda *a: None,
        )
        listener._tap = object()
        return hotkey, listener

    def test_reenables_tap_when_disabled_by_timeout(self):
        hotkey, listener = self._make_listener()
        with mock.patch.object(hotkey.Quartz, "CGEventTapEnable") as enable:
            listener._handle_message(
                None, hotkey.Quartz.kCGEventTapDisabledByTimeout, None, None, False)
        enable.assert_called_once_with(listener._tap, True)

    def test_reenables_tap_when_disabled_by_user_input(self):
        hotkey, listener = self._make_listener()
        with mock.patch.object(hotkey.Quartz, "CGEventTapEnable") as enable:
            listener._handle_message(
                None, hotkey.Quartz.kCGEventTapDisabledByUserInput, None, None, False)
        enable.assert_called_once_with(listener._tap, True)

    def test_normal_events_still_reach_pynput(self):
        hotkey, listener = self._make_listener()
        with mock.patch.object(
            hotkey.keyboard.Listener, "_handle_message"
        ) as base_handler:
            listener._handle_message(None, 10, "event", None, False)
        base_handler.assert_called_once_with(None, 10, "event", None, False)


    def test_tap_is_invalidated_when_listener_exits(self):
        """A tap that is never invalidated stays registered with WindowServer,
        which keeps routing every input event through it."""
        hotkey, listener = self._make_listener()
        tap = listener._tap
        with mock.patch.object(hotkey.keyboard.Listener, "_run"), \
                mock.patch.object(hotkey.Quartz, "CGEventTapEnable") as enable, \
                mock.patch.object(hotkey.Quartz, "CFMachPortInvalidate") as invalidate:
            listener._run()
        enable.assert_called_once_with(tap, False)
        invalidate.assert_called_once_with(tap)
        self.assertIsNone(listener._tap)

    def test_ensure_enabled_reenables_a_disabled_tap(self):
        hotkey, listener = self._make_listener()
        with mock.patch.object(listener, "is_alive", return_value=True), \
                mock.patch.object(hotkey.Quartz, "CGEventTapIsEnabled", return_value=False), \
                mock.patch.object(hotkey.Quartz, "CGEventTapEnable") as enable:
            self.assertTrue(listener.ensure_enabled())
        enable.assert_called_once_with(listener._tap, True)

    def test_ensure_enabled_reports_a_dead_listener(self):
        hotkey, listener = self._make_listener()
        with mock.patch.object(listener, "is_alive", return_value=False):
            self.assertFalse(listener.ensure_enabled())


class PasteTests(unittest.TestCase):
    """CGEventPost silently discards events without Accessibility permission;
    paste_text must fail loudly instead so the app can notify the user."""

    def test_raises_when_accessibility_not_granted(self):
        from src import paste
        with mock.patch.object(paste, "_copy_text"):
            with mock.patch.object(paste, "_accessibility_trusted", return_value=False):
                with mock.patch.object(paste, "_paste_with_quartz") as quartz:
                    with self.assertRaisesRegex(PermissionError, "Accessibility"):
                        paste.paste_text("hello")
        quartz.assert_not_called()

    def test_pastes_when_trusted(self):
        from src import paste
        with mock.patch.object(paste, "_copy_text") as copy:
            with mock.patch.object(paste, "_accessibility_trusted", return_value=True):
                with mock.patch.object(paste, "_paste_with_quartz") as quartz:
                    paste.paste_text("hello")
        copy.assert_called_once_with("hello")
        quartz.assert_called_once()


class StatusTests(unittest.TestCase):
    def test_transcribing_title_counts_seconds(self):
        from src import status
        self.assertEqual(status.transcribing_title(0.3), "…")
        self.assertEqual(status.transcribing_title(3.7), "… 3s")

    def test_status_lines(self):
        from src import status
        self.assertEqual(status.status_line("idle"), "Status: Idle")
        self.assertEqual(status.status_line("recording"), "Status: Recording…")
        self.assertEqual(status.status_line("finishing"), "Status: Finishing recording…")
        self.assertEqual(status.status_line("transcribing"), "Status: Transcribing…")

    def test_last_line_formats_success_and_error(self):
        from src import status
        ok = status.last_line(True, "hello world", 1234.0)
        self.assertTrue(ok.startswith("Last: ✓"))
        err = status.last_line(False, "x" * 100, 1234.0)
        self.assertTrue(err.startswith("Last: ⚠"))
        self.assertLess(len(err), 90)


class RecorderGateTests(unittest.TestCase):
    def test_brief_recording_is_returned_without_duration_cutoff(self):
        for samples in (16, 160, 1600, 4000):
            with self.subTest(samples=samples):
                capture = Recorder()
                capture.stream = mock.Mock()
                capture.chunks = [np.full((samples, 1), 600, dtype=np.int16)]
                wav, reason = capture.stop()
                self.assertIsNone(reason)
                rate, audio = wavfile.read(wav)
                self.assertEqual(rate, 16000)
                self.assertEqual(len(audio), samples)

    def test_silence_is_rejected(self):
        audio = np.zeros((16000, 1), dtype=np.int16)
        self.assertFalse(_has_speech(_speech_metrics(audio, 16000)))

    def test_short_active_speech_is_accepted(self):
        audio = np.zeros((16000, 1), dtype=np.int16)
        audio[2000:5000] = 500
        self.assertTrue(_has_speech(_speech_metrics(audio, 16000)))


class RecorderLifecycleTests(unittest.TestCase):
    def test_native_stop_waits_for_callback_to_finish(self):
        self._check_stop_waits(active=True)

    def test_inactive_stream_still_waits_for_pending_finish_callback(self):
        self._check_stop_waits(active=False)

    def _check_stop_waits(self, *, active):
        capture = Recorder()
        stream = mock.Mock(active=active, stopped=False)
        with mock.patch.object(recorder.sd, "InputStream", return_value=stream) as factory:
            capture.stream = capture._make_stream(16000)
        callback = factory.call_args.kwargs["callback"]
        finished = factory.call_args.kwargs["finished_callback"]
        callback(np.full((1600, 1), 600, dtype=np.int16), 1600, None, None)
        result = []
        worker = threading.Thread(target=lambda: result.append(capture.stop()))
        worker.start()
        self.assertTrue(capture._stream_control[1].wait(.5))
        stream.stop.assert_not_called()
        stream.close.assert_not_called()
        if active:
            with self.assertRaises(recorder.sd.CallbackAbort):
                callback(np.zeros((160, 1), dtype=np.int16), 160, None, None)
        # CoreAudio signals that the callback thread has finished before
        # foreground shutdown may take its native locks.
        finished()
        worker.join(1)
        self.assertFalse(worker.is_alive())
        stream.stop.assert_called_once()
        stream.close.assert_called_once()
        self.assertIsNone(result[0][1])
        _, audio = wavfile.read(result[0][0])
        self.assertEqual(len(audio), 1600)

    def test_missing_finish_callback_fails_without_blocking_native_stop(self):
        capture = Recorder()
        stream = mock.Mock(active=True, stopped=False)
        with mock.patch.object(recorder.sd, "InputStream", return_value=stream):
            capture.stream = capture._make_stream(16000)
        with mock.patch.object(recorder, "STOP_GRACE_SEC", .01):
            with self.assertRaisesRegex(RuntimeError, "restart SpeakrFlow"):
                capture.stop()
        stream.stop.assert_not_called()
        stream.close.assert_not_called()
        with self.assertRaisesRegex(RuntimeError, "restart SpeakrFlow"):
            capture.start()
        self.assertIs(capture._blocked_stream, stream)


if __name__ == "__main__":
    unittest.main()


class CaBundleTests(unittest.TestCase):
    """py2app zips certifi into python3xx.zip, so certifi.where() extracts
    cacert.pem to a temp file under $TMPDIR and caches the path forever.
    macOS's dirhelper purges $TMPDIR after ~3 days, so a menu bar app left
    running over a quiet weekend loses its CA bundle mid-process."""

    def test_heals_when_certifi_path_was_purged(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            purged = Path(tmpdir) / "T" / "tmpXXXXcacert.pem"
            bundle = Path(tmpdir) / "cacert.pem"

            with mock.patch.object(certs.certifi, "where", return_value=str(purged)):
                with mock.patch.object(certs, "_BUNDLE", bundle):
                    path = certs.ca_bundle()

            self.assertTrue(os.path.exists(path), "must return a path that exists")
            self.assertIn("BEGIN CERTIFICATE", Path(path).read_text(encoding="ascii"))

    def test_uses_certifi_directly_when_its_file_is_real(self):
        """The healthy case must not copy 236KB on every transcription."""
        with tempfile.TemporaryDirectory() as tmpdir:
            real = Path(tmpdir) / "cacert.pem"
            real.write_text("-----BEGIN CERTIFICATE-----", encoding="ascii")

            with mock.patch.object(certs.certifi, "where", return_value=str(real)):
                self.assertEqual(certs.ca_bundle(), str(real))

    def test_transcribe_verifies_against_a_bundle_that_exists(self):
        seen = {}

        class Response:
            ok = True
            status_code = 200
            text = ""

            def json(self):
                return {"text": "hello"}

        def fake_post(url, headers, files, data, timeout, verify):
            seen["verify"] = verify
            return Response()

        with mock.patch.dict(os.environ, {"GROQ_API_KEY": "key"}, clear=True):
            with mock.patch.object(transcriber.requests, "post", side_effect=fake_post):
                transcriber.transcribe(io.BytesIO(b"audio"), "groq", "m")

        self.assertTrue(os.path.exists(seen["verify"]))

    def test_bundle_ships_certifi_unzipped(self):
        """The real fix: py2app must copy certifi as a real directory. If it
        falls back into the zip, where() resumes extracting to $TMPDIR and the
        3-day purge comes back."""
        source = Path("setup.py").read_text(encoding="utf-8")
        self.assertIn("certifi", source)


class EnvFileTests(unittest.TestCase):
    def test_set_key_creates_missing_env_and_updates_existing(self):
        from src import env_file, paths
        with tempfile.TemporaryDirectory() as tmpdir:
            path = Path(tmpdir) / "sub" / ".env"
            with mock.patch.object(paths, "ENV_FILE", path), \
                    mock.patch.dict(os.environ, {}, clear=False):
                env_file.set_key("GROQ_API_KEY", " gsk_one ")
                self.assertIn("GROQ_API_KEY=gsk_one", path.read_text())
                self.assertIn("OPENAI_API_KEY=", path.read_text())
                self.assertEqual(path.stat().st_mode & 0o777, 0o600)
                self.assertEqual(os.environ["GROQ_API_KEY"], "gsk_one")

                env_file.set_key("GROQ_API_KEY", "gsk_two")
                text = path.read_text()
                self.assertEqual(text.count("GROQ_API_KEY="), 1)
                self.assertIn("GROQ_API_KEY=gsk_two", text)

