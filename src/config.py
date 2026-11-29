import json
import os
import threading
from .paths import CONFIG_FILE

DEFAULTS = {
    "provider": "groq",                      # "groq" or "openai"
    # Full v3, not turbo: turbo rewrites spoken Cantonese as written Mandarin
    # and handles mid-sentence language switches worse. Same speed on Groq.
    "model": "whisper-large-v3",             # groq default; openai uses "whisper-1"
    "hotkey": "right_option",                # see hotkey.py for valid values
    "input_device_uid": None,                # None follows the live macOS default
    "input_device_name": "",                 # display name when the mic is disconnected
    "auto_paste": True,                      # paste transcription at cursor
    "play_sounds": True,                     # start/stop chimes
    "language": "",                          # blank = auto-detect, mixed languages OK
    "prompt": "",                            # optional context prompt for Whisper
    "mode": "multilingual",                  # "multilingual" or "english"; switch from the menu bar
    "engine": "online",                      # "online" (provider API) or "local" (Core ML Whisper)
    "history_limit": 50,
}

_LOCK = threading.RLock()
VALID_PROVIDERS = {"groq", "openai"}
DEFAULT_MODELS = {
    "groq": DEFAULTS["model"],
    "openai": "whisper-1",
}

# Transcription modes, switched from the menu bar's Mode submenu.
#   multilingual: the configured model plus a mixed-language primer, so English,
#                 Cantonese and Mandarin each stay in their own script.
#   english:      the original setup (turbo, no primer). Better when you only
#                 speak English, since the primer can pull English toward Cantonese.
MODES = ("multilingual", "english")
MODE_LABELS = {
    "multilingual": "Multilingual (English + 廣東話 + 普通話)",
    "english": "English",
}
ENGLISH_MODELS = {
    "groq": "whisper-large-v3-turbo",
    "openai": "whisper-1",
}


ENGINES = ("online", "local")


def provider_for(cfg):
    """Where to send audio: the online provider, or "local" for Core ML Whisper."""
    return "local" if cfg["engine"] == "local" else cfg["provider"]


def model_for(cfg):
    """The model to use for the current engine and mode."""
    if cfg["engine"] == "local":
        from .local_whisper import MODEL_FILES
        return MODEL_FILES[cfg["mode"]]
    if cfg["mode"] == "english":
        return ENGLISH_MODELS[cfg["provider"]]
    return cfg["model"]


def normalize(data):
    if not isinstance(data, dict):
        data = {}
    cfg = dict(DEFAULTS)
    cfg.update(data)

    if cfg.get("provider") not in VALID_PROVIDERS:
        cfg["provider"] = DEFAULTS["provider"]

    model = str(cfg.get("model", "")).strip()
    other_provider_defaults = {
        default_model
        for provider, default_model in DEFAULT_MODELS.items()
        if provider != cfg["provider"]
    }
    if not model or model in other_provider_defaults:
        model = DEFAULT_MODELS[cfg["provider"]]
    cfg["model"] = model

    cfg["hotkey"] = str(cfg.get("hotkey") or DEFAULTS["hotkey"])
    uid = cfg.get("input_device_uid")
    cfg["input_device_uid"] = uid if isinstance(uid, str) and uid else None
    cfg["input_device_name"] = str(cfg.get("input_device_name") or "") if cfg["input_device_uid"] else ""
    cfg["language"] = str(cfg.get("language") or "").strip()
    cfg["prompt"] = str(cfg.get("prompt") or "").strip()
    if cfg.get("mode") not in MODES:
        cfg["mode"] = DEFAULTS["mode"]
    if cfg.get("engine") not in ENGINES:
        cfg["engine"] = DEFAULTS["engine"]
    cfg["auto_paste"] = bool(cfg.get("auto_paste"))
    cfg["play_sounds"] = bool(cfg.get("play_sounds"))
    try:
        cfg["history_limit"] = max(1, int(cfg.get("history_limit", 50)))
    except (TypeError, ValueError):
        cfg["history_limit"] = DEFAULTS["history_limit"]

    return cfg


def load():
    with _LOCK:
        if not CONFIG_FILE.exists():
            save(DEFAULTS)
            return dict(DEFAULTS)
        try:
            with open(CONFIG_FILE, encoding="utf-8") as f:
                data = json.load(f)
        except (OSError, json.JSONDecodeError, TypeError):
            data = {}
        cfg = normalize(data)
        if cfg != data:
            save(cfg)
        return cfg


def save(cfg):
    with _LOCK:
        normalized = normalize(cfg)
        CONFIG_FILE.parent.mkdir(parents=True, exist_ok=True)
        tmp = CONFIG_FILE.with_suffix(CONFIG_FILE.suffix + ".tmp")
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(normalized, f, indent=2)
            f.write("\n")
        os.replace(tmp, CONFIG_FILE)
        return normalized
