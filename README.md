# SpeakrFlow

A free, local Wispr Flow clone for macOS. Hold a key, talk, release — it transcribes and pastes wherever your cursor is. Lives in the menu bar.

## How it works
- Hold the configured key (default: **Right Option**) to record
- Release to transcribe (Groq's `whisper-large-v3` by default — fast and basically free)
- Speak any mix of languages in one clip — e.g. English, Cantonese, Mandarin and Japanese — and each comes out in its own writing (Chinese characters, kana), not translated to English
- There is no minimum recording length; silence is skipped.
- The result is pasted at your cursor and saved to history
- Whatever was on your clipboard before (text, images, files) is put back right after the paste

## Setup

```bash
git clone <your-fork>
cd speakr-flow
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env
# Open .env and paste your key from https://console.groq.com/keys
```

## Run

From source (dev):
```bash
python scripts/build_native.py
python run.py
```

As a real `.app` you can drop in `/Applications`:
```bash
pip install py2app
python setup.py py2app
open dist/SpeakrFlow.app
# then drag dist/SpeakrFlow.app to /Applications
```

To start it at login: System Settings → General → Login Items → add `SpeakrFlow.app`.

## macOS permissions

The first time it runs, macOS will ask you to grant:
- **Microphone** — to record audio
- **Accessibility** — so the global hotkey works
- **Input Monitoring** — same reason

If hotkeys silently stop working, it's almost always one of these toggles. System Settings → Privacy & Security.

The app re-enables its key listener automatically when macOS disables it (which happens after sleep/wake or heavy throttling), so the hotkey should survive sleep. If it ever still dies, check the Status line in the menu and the toggles above.

## Menu bar

The icon shows what the app is doing:
- **Plain mic** — idle, waiting for the hotkey
- **Red mic** — recording
- **"… Ns" next to the icon** — finishing the recording or waiting for transcription, counting seconds

Click the 🎙 icon for:
- **Status** line (Idle / Recording… / Finishing recording… / Transcribing…) and the result of the last attempt (✓/⚠ with time and details)
- **Retry Last Recording** — re-sends the newest recording if its transcription failed (network error, VPN block, empty result), so you don't have to say it again
- Recent transcriptions (click any to copy)
- Clear history
- **Search Transcripts…** — search everything you've ever dictated (also in Settings)
- **Open Settings…** — provider, model, hotkey, language, prompt, auto-paste, etc.
- Reload `.env`
- Quit

## Choosing a microphone

Open **Settings… → Microphone**. **Mac default** follows the current macOS
input device. Or choose a specific microphone, such as **MacBook Pro Microphone**,
your iPhone, or AirPods, then click **Save**. SpeakrFlow remembers that choice
across restarts and uses it for the next recording, independently of your audio
output. You can listen through AirPods while recording from your Mac or iPhone.

The list refreshes when you open it; **Refresh** also picks up newly connected
devices. An iPhone must be available through
[Continuity Camera](https://support.apple.com/en-us/102546) to appear.
If a chosen mic disconnects, it stays selected and is marked **unavailable**;
reconnect it or choose another mic. SpeakrFlow reports the missing microphone
instead of silently recording from a different one. System sound settings are
never changed.

## Providers

Default: **Groq** with `whisper-large-v3`. Sign up at https://console.groq.com — has a generous free tier.
`whisper-large-v3-turbo` is about as fast on Groq, but it rewrites spoken
Cantonese as standard written Chinese and handles switching languages mid-sentence worse.

Alt: **OpenAI** with `whisper-1`. Switch in Settings.

## Languages

Leave **Language** blank in Settings to auto-detect. It handles several
languages in one clip: switch between English, Cantonese, Mandarin, Japanese and
others mid-sentence, and each part is written in its own script. Cantonese comes
out as written Cantonese (咗, 嚟, 畀) in Traditional characters. Set a language
code (e.g. `ja`) only if you always speak just that one language.

Click the menu bar icon to switch **Mode**:

- **Multilingual** (the default) uses the model set in Settings
  (`whisper-large-v3`) with a mixed-language context prompt.
- **English** is the original setup: `whisper-large-v3-turbo` on Groq, without
  the mixed-language prompt. Use it when you're only speaking English and
  Multilingual mode turns some of your English into Chinese.

The mode is saved straight away and applies to the next recording.

## Local mode (no internet)

Choose **Engine → Local (on this Mac)** on Apple silicon with macOS 14 or
later. SpeakrFlow runs Whisper through a bundled WhisperKit server. Core ML
uses CPU and Neural Engine compute units for the audio encoder and text
decoder. Audio preprocessing runs on the CPU.

- **English** loads Whisper large-v3-turbo (about 630 MB).
- **Multilingual** loads the full Whisper large-v3 (about 950 MB) and uses the
  same mixed-language context prompt and language settings as online mode.
- On first use, SpeakrFlow downloads the selected Core ML model and tokenizer
  to `~/Library/Application Support/SpeakrFlow/models/`, checks the files,
  and loads the model in the background. Core ML specializes it for your Mac
  on first load. Subsequent dictation works offline.
- The server listens on loopback and keeps the selected model loaded until
  you switch models, select Online, or quit. Building from source requires
  Xcode with the Swift toolchain. The installed app includes the helper.

The models are pinned conversions of the OpenAI checkpoints published in
[WhisperKit's Core ML model repository](https://huggingface.co/argmaxinc/whisperkit-coreml).

The **Context prompt** is not an instruction. Whisper reads it as text that came
just before your recording and carries on in the same style. Use it for
spellings, such as names and jargon (`SpeakrFlow, Groq, 譚詠麟`). A sentence
written in English, like "Never add thank you", pushes the model toward English
and can make it translate everything you say into English.

## Searching transcripts

**Search Transcripts…** (menu bar, or the button in Settings) searches every
transcript in `~/.speakrflow`. Results are grouped by recording, with one row per
place the phrase was said. Pick a row to see the full transcript with every
match highlighted. **Play** replays the audio, and **Show in Finder** reveals the
file. With the search box empty, the window lists all recordings, newest first.
Press ↓ or Return in the search box to jump into the results.

## Config + data

User data is stored in `~/Library/Application Support/SpeakrFlow/`:
- `config.json` — settings
- `history.json` — transcription history

Every recording is also archived in `~/.speakrflow/`, numbered in order:
`1.wav` with its transcript in `1.txt`, then `2.wav`/`2.txt`, and so on. If a
transcription fails, its `.wav` is kept without a `.txt`.

API keys live in `.env` (gitignored). If there's no `.env` yet, just paste your
Groq key into **Settings… → Groq API key** and click Save — SpeakrFlow creates
the `.env` for you (`~/Library/Application Support/SpeakrFlow/.env` for the
`.app`). On first launch without a key, Settings opens automatically.

Diagnostics are saved to `~/Library/Logs/SpeakrFlow/app.log` (rotated automatically).
They include startup identity, recording failures, and API response codes, without
logging API keys, audio, or transcript text. macOS crash reports are in
`~/Library/Logs/DiagnosticReports/`.

When a call exposes the built-in mic as multiple quiet channels, SpeakrFlow uses
Apple's voice-processing input. It prepares that input on audio-device events,
records only while the hotkey is held, and returns to ordinary input after the
call. External microphones retain the existing capture path. No macOS preferences
are changed. The native callback bridge is compiled automatically by the app build
(source runs need the extra build step above and Apple's command-line tools).
