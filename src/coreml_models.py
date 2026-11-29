"""Install the two Whisper Core ML conversions and their offline tokenizer."""
import hashlib
import json
import sys
import tempfile
from pathlib import Path

import requests

from .certs import ca_bundle
from .paths import DATA_DIR, PROJECT_ROOT

MODELS_DIR = DATA_DIR / "models"
MODEL_FILES = {
    "multilingual": "openai_whisper-large-v3_947MB",
    "english": "openai_whisper-large-v3-v20240930_626MB",
}


def model_path(mode):
    return MODELS_DIR / MODEL_FILES[mode]


def _manifest():
    resources = (Path(sys.executable).parent.parent / "Resources"
                 if getattr(sys, "frozen", False) else PROJECT_ROOT)
    return json.loads((resources / "assets" / "whisper-models.json").read_text())


def _download_file(session, url, destination, size, checksum, on_chunk):
    # Hugging Face publishes SHA-256 for LFS objects and Git blob IDs otherwise.
    digest = hashlib.sha256() if len(checksum) == 64 else hashlib.sha1()
    if len(checksum) == 40:
        digest.update(f"blob {size}\0".encode())
    destination.parent.mkdir(parents=True, exist_ok=True)
    with session.get(url, stream=True, timeout=(10, 120), verify=ca_bundle()) as response:
        response.raise_for_status()
        with destination.open("wb") as output:
            for chunk in response.iter_content(1024 * 1024):
                output.write(chunk)
                digest.update(chunk)
                on_chunk(len(chunk))
    if destination.stat().st_size != size or digest.hexdigest() != checksum:
        raise ValueError(f"Incomplete or corrupt download: {destination.name}")


def download_model(mode, progress=None):
    target = model_path(mode)
    if target.is_dir():
        return target
    manifest = _manifest()
    model_url = f"https://huggingface.co/argmaxinc/whisperkit-coreml/resolve/{manifest['model_revision']}/{target.name}"
    tokenizer_url = f"https://huggingface.co/openai/whisper-large-v3/resolve/{manifest['tokenizer_revision']}"
    sources = [(model_url, manifest["models"][target.name]), (tokenizer_url, manifest["tokenizer"])]
    total = sum(size for _, files in sources for size, _ in files.values())
    done = 0

    def on_chunk(count):
        nonlocal done
        done += count
        if progress:
            progress(done, total)

    MODELS_DIR.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=MODELS_DIR) as staging, requests.Session() as session:
        bundle = Path(staging) / target.name
        for base, files in sources:
            for name, (size, checksum) in files.items():
                _download_file(session, f"{base}/{name}", bundle / name, size, checksum, on_chunk)
        try:
            bundle.rename(target)
        except OSError:
            if not target.is_dir():
                raise
    return target
