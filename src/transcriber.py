import os
import re
import time
import requests

from . import local_whisper
from .certs import ca_bundle
from .diagnostics import logger

GROQ_URL = "https://api.groq.com/openai/v1/audio/transcriptions"
OPENAI_URL = "https://api.openai.com/v1/audio/transcriptions"
REQUEST_TIMEOUT = (10, 90)
MAX_ATTEMPTS = 3
TRANSIENT_STATUS_CODES = {408, 409, 425, 429, 500, 502, 503, 504}

# Whisper trained on YouTube and falls back to these phrases on near-silence.
# Compare against the normalized transcript (lowercase, punctuation stripped).
HALLUCINATIONS = {
    "thank you", "thank you.", "thank you!",
    "thanks for watching", "thanks for watching!", "thanks for watching.",
    "thanks", "thanks!", "thanks.",
    "bye", "bye!", "bye.", "bye bye", "goodbye",
    "you", "yeah", "yeah.",
    "mm-hmm", "mhm", "uh", "um",
    "subscribe", "please subscribe",
    ".", "...", "",
}


# Whisper's prompt is not an instruction: it is treated as the text that came
# just before this clip, and the model continues in the same languages and
# script. With no language pinned, a prompt that already switches between
# English, Cantonese, Mandarin and Japanese keeps each one in its own writing
# (咗/嚟/畀 for Cantonese, kana for Japanese) instead of translating to English
# or flattening Cantonese into written Mandarin. Traditional characters, since
# that is what Cantonese is written in.
MIXED_LANGUAGE_PRIMER = "OK, 我哋今晚食咩好呀？我們明天見。じゃあ、また明日ね。"

# Han, kana, and CJK/fullwidth punctuation. Hangul is left out: Korean puts
# spaces between words.
_CJK = r"\u3000-\u303f\u3040-\u30ff\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff\uff00-\uffef"
_SPACE_BETWEEN_CJK = re.compile(rf"(?<=[{_CJK}])[ \t]+(?=[{_CJK}])")
# whisper.cpp writes ASCII commas inside Chinese (講緊廣東話,佢); the API writes
# full-width ones. Only converted between Chinese/Japanese text (or at the end),
# so "我煲咗湯, and then" keeps its English comma. Periods are left alone:
# "..." and decimals make them ambiguous.
_HAN_KANA = r"\u3040-\u30ff\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff"
_ASCII_PUNCT_IN_CJK = re.compile(rf"(?<=[{_HAN_KANA}])([,!?;:])[ \t]*(?=[{_HAN_KANA}]|$)")
_FULL_WIDTH = {",": "，", "!": "！", "?": "？", ";": "；", ":": "："}


def _build_prompt(language, prompt, multilingual=True):
    if language or not multilingual:
        return prompt
    return f"{MIXED_LANGUAGE_PRIMER} {prompt}".strip()


def _tidy(text):
    """Whisper sometimes spaces out Chinese and Japanese word by word
    (你今晚 返 唔 返 嚟); those languages are written without spaces."""
    text = _ASCII_PUNCT_IN_CJK.sub(lambda m: _FULL_WIDTH[m.group(1)], text)
    return _SPACE_BETWEEN_CJK.sub("", text).strip()


# Subtitle credits Whisper invents on noise, in any language. A transcript
# containing one of these is the credit line, not something you said.
HALLUCINATION_MARKERS = (
    "amara.org",
    "subtitles by",
    "請不吝點贊",
    "请不吝点赞",
    "ご視聴ありがとうございました",
)


def _squash(text):
    return re.sub(r"[^\w]", "", text).lower()


def _is_hallucination(text, multilingual=True):
    normalized = re.sub(r"[^\w\s]", "", text).strip().lower()
    if normalized in HALLUCINATIONS or text.strip().lower() in HALLUCINATIONS:
        return True
    lowered = text.lower()
    if any(marker in lowered for marker in HALLUCINATION_MARKERS):
        return True
    if not multilingual:
        return False
    # On near-silence Whisper can repeat the tail of its prompt back.
    squashed = _squash(text)
    return bool(squashed) and squashed in _squash(MIXED_LANGUAGE_PRIMER)


class TranscriptionError(Exception):
    pass


def _error_body(response):
    text = response.text.strip()
    if len(text) > 500:
        return text[:497] + "..."
    return text


# Groq (and OpenAI) fronts their API with Cloudflare, which refuses commercial
# VPN and datacenter exit IPs. The upload succeeds in full and *then* comes back
# 403 "check your network settings" — which reads like a local misconfiguration
# and sends you auditing DNS, certs and MTU. It is none of those: the exit IP is
# simply not welcome. Retrying cannot help, so name the real cause instead.
_NETWORK_BLOCK_MARKERS = (
    "check your network settings",
    "access denied",
)

_VPN_BLOCK_MESSAGE = (
    "{provider} refused this request (403) because it does not accept your "
    "current exit IP address — this is what a VPN or proxy looks like to them. "
    "The recording uploaded fine; only the source address was rejected. "
    "Fix: turn the VPN off, or add SpeakrFlow to your VPN's split tunnel "
    "exclusions so its traffic bypasses the tunnel."
)


def _friendly_error(response, provider):
    """Turn a provider HTTP error into something that names the actual problem."""
    body = _error_body(response)
    lowered = body.lower()
    label = provider.capitalize()

    if response.status_code == 403 and any(m in lowered for m in _NETWORK_BLOCK_MARKERS):
        return _VPN_BLOCK_MESSAGE.format(provider=label)

    if response.status_code == 401:
        return (
            f"{label} rejected the API key (401). Check the "
            f"{provider.upper()}_API_KEY line in your .env, then use "
            f"“Reload .env” from the menu bar. Server said: {body}"
        )

    return f"{response.status_code}: {body}"


def _post_with_retries(url, key, files, data, provider="the provider"):
    last_error = None
    for attempt in range(1, MAX_ATTEMPTS + 1):
        file_obj = files["file"][1]
        try:
            file_obj.seek(0)
        except Exception:
            pass

        try:
            logger.info("Transcription request provider=%s model=%s attempt=%d",
                        provider, data.get("model"), attempt)
            response = requests.post(
                url,
                headers={"Authorization": f"Bearer {key}"},
                files=files,
                data=data,
                timeout=REQUEST_TIMEOUT,
                # Resolved per request, not once at import: this process runs
                # for weeks, and requests' own cached bundle path can be swept
                # out from under it. See src/certs.py.
                verify=ca_bundle(),
            )
        except requests.RequestException as e:
            logger.warning("Transcription network failure: %s", e)
            last_error = e
            if attempt == MAX_ATTEMPTS:
                raise TranscriptionError(f"Network error: {e}") from e
            time.sleep(0.5 * attempt)
            continue

        logger.info("Transcription response provider=%s status=%s", provider, response.status_code)
        if response.ok:
            return response

        if response.status_code in TRANSIENT_STATUS_CODES and attempt < MAX_ATTEMPTS:
            time.sleep(0.5 * attempt)
            continue

        raise TranscriptionError(_friendly_error(response, provider))

    raise TranscriptionError(f"Network error: {last_error}")


# A long recording on a laptop can take a minute or more to transcribe locally.
LOCAL_TIMEOUT = (5, 600)


def _post_local(files, data, multilingual):
    """POST to the bundled whisper-server, starting it if needed. If the
    server died since the last request, the first attempt fails to connect
    and the second starts a fresh one."""
    mode = "multilingual" if multilingual else "english"
    for attempt in (1, 2):
        try:
            url = local_whisper.server.url(mode)
        except local_whisper.LocalWhisperError as e:
            raise TranscriptionError(str(e)) from e
        files["file"][1].seek(0)
        try:
            logger.info("Transcription request provider=local model=%s attempt=%d",
                        data.get("model"), attempt)
            response = requests.post(url, files=files, data=data, timeout=LOCAL_TIMEOUT)
        except requests.RequestException as e:
            logger.warning("Local whisper-server request failed: %s", e)
            if attempt == 2:
                raise TranscriptionError(f"Local transcription failed: {e}") from e
            continue
        logger.info("Transcription response provider=local status=%s", response.status_code)
        if response.ok:
            return response
        raise TranscriptionError(f"Local whisper-server error {response.status_code}: "
                                 f"{_error_body(response)}")


def transcribe(wav_buffer, provider, model, language="", prompt="", multilingual=True):
    if provider == "local":
        url = key = None
    elif provider == "groq":
        url = GROQ_URL
        key = os.environ.get("GROQ_API_KEY")
        if not key:
            raise TranscriptionError("No Groq API key — paste one in Settings…")
    elif provider == "openai":
        url = OPENAI_URL
        key = os.environ.get("OPENAI_API_KEY")
        if not key:
            raise TranscriptionError("OPENAI_API_KEY not set in .env")
    else:
        raise TranscriptionError(f"Unknown provider: {provider}")

    files = {"file": ("audio.wav", wav_buffer, "audio/wav")}
    data = {"model": model, "response_format": "json"}
    if language:
        data["language"] = language
    prompt = _build_prompt(language, prompt, multilingual)
    if prompt:
        data["prompt"] = prompt

    if provider == "local":
        response = _post_local(files, data, multilingual)
    else:
        response = _post_with_retries(url, key, files, data, provider=provider)
    try:
        payload = response.json()
    except ValueError as e:
        raise TranscriptionError("Transcription provider returned invalid JSON") from e

    text = str(payload.get("text", ""))
    if provider == "local":
        # whisper.cpp returns one line per segment, and a segment can start
        # with the punctuation that ends the previous one ("See\n, like").
        text = re.sub(r"\s*\n\s*(?=[,.!?;:，。！？；：、])", "", text)
        text = re.sub(r"\s*\n\s*", " ", text)
    text = _tidy(text)
    if not text:
        logger.info("Transcription provider returned empty text")
        return ""
    if _is_hallucination(text, multilingual):
        logger.info("Transcript suppressed by phrase filter: characters=%d", len(text))
        return ""
    return text
