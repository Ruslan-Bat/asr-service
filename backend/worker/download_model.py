"""One-shot model downloader used by the GPU `model-downloader` init service."""

from __future__ import annotations

import os
import sys

from backend.shared.config import get_settings
from backend.shared.logging import configure_logging, get_logger


def main() -> None:
    """Download Faster-Whisper CTranslate2 weights into HF_HOME for offline GPU startup."""
    settings = get_settings()
    configure_logging("model-downloader", settings.log_level)
    logger = get_logger(__name__)

    if os.environ.get("HF_HUB_OFFLINE") == "1":
        logger.error("model_downloader_offline_mode_enabled")
        sys.exit(1)

    from faster_whisper.utils import download_model  # pyright: ignore[reportMissingImports]

    logger.info(
        "model_download_started",
        model_name=settings.asr_model_name,
        hf_home=os.environ.get("HF_HOME"),
    )
    local_path = download_model(settings.asr_model_name, local_files_only=False)
    logger.info(
        "model_download_completed",
        model_name=settings.asr_model_name,
        local_path=str(local_path),
    )


if __name__ == "__main__":
    main()