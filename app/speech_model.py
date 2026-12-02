"""Load the local MLX Nemotron ASR model only when voice mode is requested."""

from __future__ import annotations

import platform


DEFAULT_MODEL = "mlx-community/nemotron-3.5-asr-streaming-0.6b-8bit"
# Pinned Hub commit: a changed upstream repo can't silently swap the local speech model.
DEFAULT_REVISION = "7279359e4481b5e9e185a318bd618e429c6d86cd"


def load_speech_model(model_id: str = DEFAULT_MODEL) -> object:
    """Load Nemotron from the Hugging Face cache and require its streaming API."""

    if platform.system() != "Darwin" or platform.machine() not in {"arm64", "aarch64"}:
        raise RuntimeError("MLX-Audio speech recognition requires an Apple Silicon Mac.")
    try:
        from mlx_audio.stt import load
    except ImportError as error:
        raise RuntimeError(
            "MLX-Audio is not installed in this Python environment; "
            "reinstall Jev Pilot with its dependencies."
        ) from error

    model = load(model_id, **({"revision": DEFAULT_REVISION} if model_id == DEFAULT_MODEL else {}))
    if not callable(getattr(model, "create_streaming_session", None)):
        raise RuntimeError(
            f"{model_id} did not expose MLX-Audio's streaming-session API. "
            "Reinstall Jev Pilot with its pinned dependencies and retry."
        )
    return model
