import os
import threading
from collections.abc import Iterable
from datetime import datetime
from pathlib import Path

from .http import redact_text, scrub_literals
from .prompter import Prompter

LOG_NAME = "last-run.log"


class RunLog:
    """Overwritten per run, 0600; every line passes through redaction."""

    def __init__(self, out_dir: str | Path):
        directory = Path(out_dir).expanduser()
        directory.mkdir(parents=True, exist_ok=True)
        self.path = directory / LOG_NAME
        fd = os.open(self.path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        os.fchmod(fd, 0o600)
        self._fh = os.fdopen(fd, "w", encoding="utf-8")
        self._lock = threading.Lock()
        self._secrets: set[str] = set()
        self.write(f"bankfetch run {datetime.now().astimezone().isoformat(timespec='seconds')}")

    def add_secrets(self, values: Iterable[str]) -> None:
        with self._lock:
            self._secrets.update(values)

    def write(self, text: str) -> None:
        with self._lock:
            scrubbed = scrub_literals(redact_text(text), tuple(self._secrets))
            for line in scrubbed.splitlines() or [""]:
                self._fh.write(line + "\n")
            self._fh.flush()

    def close(self) -> None:
        self._fh.close()


class LoggingPrompter:
    """Mirrors messages (never answers or QR payloads) into the run log."""

    def __init__(self, inner: Prompter, log: RunLog):
        self.inner = inner
        self.log = log

    def info(self, msg: str) -> None:
        self.log.write(msg)
        self.inner.info(msg)

    def ask_code(self, msg: str, digits: int | None = None) -> str:
        self.log.write(f"{msg} [input requested]")
        return self.inner.ask_code(msg, digits)

    def show_qr(self, data: str, msg: str) -> None:
        self.log.write(f"{msg} [QR shown]")
        self.inner.show_qr(data, msg)

    def wait(self, msg: str) -> None:
        self.log.write(msg)
        self.inner.wait(msg)
