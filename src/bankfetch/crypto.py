import base64
import json
import os

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.scrypt import Scrypt

from .errors import ConfigError, WrongPassword
from .model import Json

DEFAULT_N = 131072
MIN_N = 2**14
MAX_N = 2**20
HEADER_FIELDS = ("v", "kdf", "n", "r", "p", "salt", "nonce")


def _b64(data: bytes) -> str:
    return base64.b64encode(data).decode("ascii")


def _unb64(text: str) -> bytes:
    return base64.b64decode(text, validate=True)


def _aad(env: Json) -> bytes:
    header = {k: env[k] for k in HEADER_FIELDS}
    return json.dumps(header, sort_keys=True, separators=(",", ":")).encode()


def _derive(password: str, salt: bytes, n: int, r: int, p: int) -> bytes:
    return Scrypt(salt=salt, length=32, n=n, r=r, p=p).derive(password.encode("utf-8"))


def encrypt(plaintext: bytes, password: str, n: int = DEFAULT_N) -> bytes:
    salt = os.urandom(16)
    nonce = os.urandom(12)
    env = {
        "v": 1,
        "kdf": "scrypt",
        "n": n,
        "r": 8,
        "p": 1,
        "salt": _b64(salt),
        "nonce": _b64(nonce),
    }
    key = _derive(password, salt, n, 8, 1)
    env["ct"] = _b64(AESGCM(key).encrypt(nonce, plaintext, _aad(env)))
    return json.dumps(env).encode()


def decrypt(blob: bytes, password: str) -> bytes:
    try:
        env = json.loads(blob)
        if env["v"] != 1 or env["kdf"] != "scrypt":
            raise ConfigError("Unknown configuration format.")
        n, r, p = int(env["n"]), int(env["r"]), int(env["p"])
        if not (MIN_N <= n <= MAX_N) or r != 8 or p != 1:
            raise ConfigError("Invalid KDF parameters in the configuration.")
        salt, nonce, ct = _unb64(env["salt"]), _unb64(env["nonce"]), _unb64(env["ct"])
        aad = _aad(env)
    except ConfigError:
        raise
    except (ValueError, KeyError, TypeError) as exc:
        raise ConfigError("Configuration file is corrupt.") from exc
    key = _derive(password, salt, n, r, p)
    try:
        return AESGCM(key).decrypt(nonce, ct, aad)
    except InvalidTag:
        raise WrongPassword() from None
