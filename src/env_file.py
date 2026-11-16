"""Read and write API keys in the .env file.

When the .env doesn't exist yet (a fresh install), saving a key creates it,
so nobody has to hand-copy .env.example around.
"""
import os

from dotenv import load_dotenv

from . import paths

TEMPLATE = (
    "# Get a free key at https://console.groq.com/keys\n"
    "GROQ_API_KEY=\n"
    "OPENAI_API_KEY=\n"
)


def get_key(name):
    return os.environ.get(name, "")


def set_key(name, value):
    """Store NAME=value in the .env (creating it if missing) and load it."""
    value = value.strip()
    env_file = paths.ENV_FILE
    env_file.parent.mkdir(parents=True, exist_ok=True)
    try:
        lines = env_file.read_text(encoding="utf-8").splitlines()
    except FileNotFoundError:
        lines = TEMPLATE.splitlines()

    entry = f"{name}={value}"
    for i, line in enumerate(lines):
        stripped = line.strip()
        if stripped.startswith("export "):
            stripped = stripped[len("export "):].lstrip()
        if stripped.split("=", 1)[0].strip() == name and "=" in stripped:
            lines[i] = entry
            break
    else:
        lines.append(entry)

    tmp = env_file.with_name(env_file.name + ".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write("\n".join(lines) + "\n")
    os.replace(tmp, env_file)
    os.environ[name] = value
    load_dotenv(env_file, override=True)
    return env_file
