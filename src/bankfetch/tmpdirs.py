import os
from pathlib import Path

SHM = Path("/dev/shm")  # noqa: S108


def shm_dir() -> str | None:
    return str(SHM) if SHM.is_dir() and os.access(SHM, os.W_OK) else None
