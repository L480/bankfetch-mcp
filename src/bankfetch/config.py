import copy
import json
import os
import tempfile
from pathlib import Path
from typing import Any

from . import crypto
from .errors import ConfigError
from .model import Json
from .providers import PROVIDERS, provider_names

BANKS = provider_names()
SECRET_KEYS: frozenset[str] = frozenset().union(*(p.INFO.secret_keys for p in PROVIDERS.values()))
STATEFUL = tuple(b for b, p in PROVIDERS.items() if "state" in p.INFO.defaults)

DEFAULTS: Json = {
    "output_dir": "~/bankfetch-data",
    "overlap_days": 14,
    "banks": {name: copy.deepcopy(p.INFO.defaults) for name, p in PROVIDERS.items()},
}


def default_path(override: str | None = None) -> Path:
    raw = override or os.environ.get("BANKFETCH_CONFIG") or "~/.config/bankfetch/config.enc"
    return Path(raw).expanduser()


def new_config() -> Json:
    return copy.deepcopy(DEFAULTS)


def output_dir_override() -> str | None:
    return os.environ.get("BANKFETCH_OUTPUT_DIR") or None


def normalize(data: Json) -> Json:
    merged = new_config()
    for key in ("output_dir", "overlap_days"):
        if key in data:
            merged[key] = data[key]
    banks = data.get("banks")
    if banks is None:
        banks = {}
    if not isinstance(banks, dict):
        raise ConfigError("'banks' must be an object.")
    for bank, vals in banks.items():
        if not isinstance(vals, dict):
            raise ConfigError(f"Bank '{bank}' must be an object.")
        merged["banks"].setdefault(bank, {}).update(vals)
    for bank in STATEFUL:
        merged["banks"][bank].setdefault("state", {})
    days = merged["overlap_days"]
    if not isinstance(days, int) or isinstance(days, bool) or days < 0:
        raise ConfigError("overlap_days must be a non-negative integer.")
    return merged


def redact(data: Json) -> Json:
    def walk(node: Any, key: str | None = None) -> Any:
        if isinstance(node, dict):
            if key in ("state", "cards"):
                return dict.fromkeys(node, "***")
            return {k: walk(v, k) for k, v in node.items()}
        if key in SECRET_KEYS and node not in ("", None):
            return "***"
        return node

    out: Json = walk(data)
    return out


def set_value(data: Json, dotted: str, value: str) -> None:
    parts = dotted.split(".")
    if len(parts) == 3 and parts[1] == "cards" and parts[0] == "amex":
        data["banks"]["amex"].setdefault("cards", {})[parts[2]] = value
        return
    if len(parts) != 2 or parts[0] not in data["banks"]:
        raise ConfigError(f"Unknown key '{dotted}' (form: <bank>.<key>).")
    bank, key = parts
    if key == "state":
        raise ConfigError("'state' is managed by the program.")
    current = data["banks"][bank].get(key)
    if isinstance(current, bool):
        if value.lower() not in ("true", "false", "1", "0", "yes", "no", "ja", "nein"):
            raise ConfigError(f"{dotted} expects true/false.")
        data["banks"][bank][key] = value.lower() in ("true", "1", "yes", "ja")
    else:
        data["banks"][bank][key] = value


def _write_atomic(path: Path, blob: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.parent.chmod(0o700)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".config-", suffix=".tmp")
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "wb") as fh:
            fh.write(blob)
            fh.flush()
            os.fsync(fh.fileno())
        Path(tmp).replace(path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


class ConfigStore:
    def __init__(self, path: Path, n: int = crypto.DEFAULT_N):
        self.path = path
        self.n = n

    def exists(self) -> bool:
        return self.path.is_file()

    def load(self, password: str) -> Json:
        if not self.exists():
            raise ConfigError(f"No configuration at {self.path}. Run first: bankfetch init")
        plain = crypto.decrypt(self.path.read_bytes(), password)
        try:
            return normalize(json.loads(plain))
        except json.JSONDecodeError as exc:
            raise ConfigError("Configuration does not contain valid JSON.") from exc

    def save(self, data: Json, password: str) -> None:
        blob = crypto.encrypt(json.dumps(data, indent=2).encode(), password, n=self.n)
        _write_atomic(self.path, blob)
