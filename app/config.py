"""Resolve user-data paths and load the TypeSafe key without exposing secrets."""

from __future__ import annotations

from collections.abc import Iterator
import io
import os
from pathlib import Path
import re
import tempfile

from dotenv import dotenv_values
from dotenv.parser import parse_stream


KEY_NAME = "TYPESAFE_API_KEY"


class ConfigurationError(RuntimeError):
    """Report missing or unusable local CLI configuration."""


def repository_root() -> Path:
    """Return the repository root from this package's stable location."""

    return Path(__file__).resolve().parents[1]


def user_data_directory() -> Path:
    """Keep installed configuration and reports outside the working directory."""

    return Path.home() / "Library" / "Application Support" / "Jev Pilot"


def user_key_file() -> Path:
    """Name the one file `jvpilot setup` writes."""

    return user_data_directory() / ".env"


def _api_keys(root: Path | None = None) -> Iterator[tuple[str, str]]:
    """Yield each location and its key, first used first."""

    # Environment variables win so CI and temporary overrides need no file change.
    environment_key = os.environ.get("TYPESAFE_API_KEY", "").strip()
    if environment_key:
        yield f"the {KEY_NAME} environment variable", environment_key

    paths = [user_data_directory() / ".env"]
    source = root if root is not None else repository_root()
    # A wheel's site-packages parent is not a checkout or a configuration source.
    if root is not None or (source / "pyproject.toml").is_file():
        paths.insert(0, source / ".env")
    for path in paths:
        values = dotenv_values(path)
        file_key = (values.get("TYPESAFE_API_KEY") or "").strip()
        if file_key:
            yield str(path), file_key


def load_api_key(root: Path | None = None) -> str:
    """Load the key from the environment, checkout .env, then user .env."""

    for _, key in _api_keys(root):
        return key
    raise ConfigurationError(
        f"TYPESAFE_API_KEY is missing. Run `jvpilot setup`, or set it in the environment or {user_data_directory() / '.env'} "
        "(or the source checkout's .env file)."
    )


def api_key_locations(root: Path | None = None) -> list[str]:
    """Name where keys exist, first used first, without returning any key."""

    try:
        return [location for location, _ in _api_keys(root)]
    except (OSError, UnicodeDecodeError) as error:
        name = getattr(error, "filename", None) or "a key file"
        raise ConfigurationError(f"Could not read {name} ({type(error).__name__}).") from None


def save_api_key(key: str) -> Path:
    """Atomically replace only the key line in the private user .env."""

    path = user_key_file()
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    path = path.resolve()  # replace a linked file's target, not the link
    try:
        text = path.read_bytes().decode("utf-8") if path.exists() else ""
    except UnicodeDecodeError:
        raise ConfigurationError(f"Could not read {path} as text; it was left unchanged.") from None
    kept = "".join(
        # The parser attaches blank lines to the binding after them; keep those too.
        item.original.string if item.key != KEY_NAME else re.match(r"(?:\s*\n)?", item.original.string).group()
        for item in parse_stream(io.StringIO(text, newline=""))
    )
    if kept and not kept.endswith(("\n", "\r")):
        kept += "\n"
    # mkstemp creates the file 0600, so the key is never readable by others.
    descriptor, name = tempfile.mkstemp(dir=path.parent, prefix=".env-")
    try:
        with os.fdopen(descriptor, "wb") as file:
            file.write(f"{kept}{KEY_NAME}={key}\n".encode("utf-8"))
        if dotenv_values(name).get(KEY_NAME) != key:
            raise ConfigurationError(f"The key could not be stored safely; {path} was left unchanged.")
        os.replace(name, path)
    except BaseException:
        Path(name).unlink(missing_ok=True)
        raise
    return path
