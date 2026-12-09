import base64
import json
import os
import stat

import pytest

from bankfetch import cli, crypto
from bankfetch import config as cfgmod
from bankfetch.errors import ConfigError, WrongPassword

N = 2**14


def test_roundtrip():
    blob = crypto.encrypt(b'{"a": 1}', "pw", n=N)
    assert crypto.decrypt(blob, "pw") == b'{"a": 1}'


def test_envelope_shape_and_fresh_nonce():
    a = json.loads(crypto.encrypt(b"x", "pw", n=N))
    b = json.loads(crypto.encrypt(b"x", "pw", n=N))
    assert {"v", "kdf", "n", "r", "p", "salt", "nonce", "ct"} == set(a)
    assert (a["v"], a["kdf"], a["r"], a["p"]) == (1, "scrypt", 8, 1)
    assert len(base64.b64decode(a["salt"])) == 16
    assert a["nonce"] != b["nonce"] and a["salt"] != b["salt"]


def test_default_n_is_spec_value():
    assert crypto.DEFAULT_N == 131072


def test_wrong_password():
    blob = crypto.encrypt(b"x", "pw", n=N)
    with pytest.raises(WrongPassword) as exc:
        crypto.decrypt(blob, "other")
    assert "wrong password" in str(exc.value).lower()
    assert exc.value.exit_code == 2


@pytest.mark.parametrize("field", ["ct", "salt", "nonce", "v", "r", "p", "kdf"])
def test_tamper_detected(field):
    env = json.loads(crypto.encrypt(b"secret", "pw", n=N))
    if field in ("ct", "salt", "nonce"):
        raw = bytearray(base64.b64decode(env[field]))
        raw[0] ^= 1
        env[field] = base64.b64encode(bytes(raw)).decode()
    elif field == "kdf":
        env[field] = "pbkdf2"
    else:
        env[field] = env[field] + 1
    with pytest.raises((WrongPassword, ConfigError)):
        crypto.decrypt(json.dumps(env).encode(), "pw")


def test_tamper_n_detected_by_aad():
    env = json.loads(crypto.encrypt(b"secret", "pw", n=N))
    env["n"] = N * 2
    with pytest.raises(WrongPassword):
        crypto.decrypt(json.dumps(env).encode(), "pw")


def test_absurd_n_rejected():
    env = json.loads(crypto.encrypt(b"secret", "pw", n=N))
    env["n"] = 2**30
    with pytest.raises(ConfigError):
        crypto.decrypt(json.dumps(env).encode(), "pw")


def test_garbage_file():
    with pytest.raises(ConfigError):
        crypto.decrypt(b"not json", "pw")


def test_store_save_load_perms(store):
    data = cfgmod.new_config()
    data["banks"]["hanseatic"]["password"] = "hunter2"
    store.save(data, "pw")
    assert stat.S_IMODE(store.path.stat().st_mode) == 0o600
    assert stat.S_IMODE(store.path.parent.stat().st_mode) == 0o700
    assert store.load("pw")["banks"]["hanseatic"]["password"] == "hunter2"
    assert b"hunter2" not in store.path.read_bytes()
    assert [p.name for p in store.path.parent.iterdir()] == ["config.enc"]


def test_store_rewrite_changes_nonce(store):
    data = cfgmod.new_config()
    store.save(data, "pw")
    first = json.loads(store.path.read_bytes())["nonce"]
    store.save(data, "pw")
    assert json.loads(store.path.read_bytes())["nonce"] != first


def test_load_missing(store):
    with pytest.raises(ConfigError):
        store.load("pw")


def test_redaction():
    data = cfgmod.new_config()
    data["banks"]["hanseatic"].update(
        login_id="12345", password="hunter2", state={"devicetoken": "T0K"}
    )
    data["banks"]["amex"].update(user="me@example.invalid", password="pw2")
    out = json.dumps(cfgmod.redact(data))
    for secret in ("12345", "hunter2", "T0K", "me@example.invalid", "pw2"):
        assert secret not in out
    assert cfgmod.redact(data)["banks"]["hanseatic"]["password"] == "***"
    assert cfgmod.redact(data)["banks"]["scalable"]["sc_path"] == "sc"
    assert cfgmod.redact(data)["banks"]["amex"]["otp_order"] == "ES"


def test_set_value_types():
    data = cfgmod.new_config()
    cfgmod.set_value(data, "scalable.enabled", "false")
    cfgmod.set_value(data, "amex.otp_order", "SE")
    assert data["banks"]["scalable"]["enabled"] is False
    assert data["banks"]["amex"]["otp_order"] == "SE"
    cfgmod.set_value(data, "amex.cards.12345", "TOK")
    assert data["banks"]["amex"]["cards"] == {"12345": "TOK"}
    assert "TOK" not in json.dumps(cfgmod.redact(data))
    with pytest.raises(ConfigError):
        cfgmod.set_value(data, "nobank.x", "1")
    with pytest.raises(ConfigError):
        cfgmod.set_value(data, "amex.state", "1")


def test_normalize_fills_defaults_and_validates():
    data = cfgmod.normalize({"banks": {"c24": {"enabled": False}}})
    assert data["banks"]["hanseatic"]["state"] == {}
    assert data["banks"]["c24"]["enabled"] is False
    with pytest.raises(ConfigError):
        cfgmod.normalize({"overlap_days": -1})


@pytest.fixture
def fast_kdf(monkeypatch):
    monkeypatch.setattr(crypto, "DEFAULT_N", N)
    monkeypatch.setattr(cfgmod.ConfigStore.__init__, "__defaults__", (N,))


def test_cli_init_show_set(tmp_path, monkeypatch, capsys, fast_kdf):
    path = tmp_path / "c.enc"
    secrets = iter(
        ["pw", "pw", "amex-user", "amex-secret", "HB-ID-0001", "hb-secret"]
        + ["pw"] * 2
        + ["new-secret", "pw"]
    )
    monkeypatch.setattr("getpass.getpass", lambda prompt="": next(secrets))
    answers = iter(["", "", "ES", "", "", "", "", "n"])
    monkeypatch.setattr("builtins.input", lambda prompt="": next(answers))
    assert cli.main(["--config", str(path), "init"]) == 0
    assert stat.S_IMODE(os.stat(path).st_mode) == 0o600
    capsys.readouterr()
    assert cli.main(["--config", str(path), "config", "show"]) == 0
    shown = capsys.readouterr().out
    assert "hb-secret" not in shown and "HB-ID-0001" not in shown
    assert json.loads(shown)["banks"]["hanseatic"]["password"] == "***"
    assert cli.main(["--config", str(path), "config", "set", "hanseatic.password"]) == 0
    store = cfgmod.ConfigStore(path)
    assert store.load("pw")["banks"]["hanseatic"]["password"] == "new-secret"


def test_cli_get_and_reveal(tmp_path, monkeypatch, capsys, fast_kdf):
    store = cfgmod.ConfigStore(tmp_path / "c.enc", n=N)
    data = cfgmod.new_config()
    data["banks"]["amex"]["password"] = "amex-secret"
    store.save(data, "pw")
    monkeypatch.setattr("getpass.getpass", lambda prompt="": "pw")
    assert cli.main(["--config", str(store.path), "config", "get", "amex.password"]) == 0
    assert capsys.readouterr().out == "amex-secret\n"
    assert cli.main(["--config", str(store.path), "config", "show", "--reveal"]) == 0
    assert json.loads(capsys.readouterr().out)["banks"]["amex"]["password"] == "amex-secret"
    assert cli.main(["--config", str(store.path), "config", "get", "amex.nope"]) == 2


def test_cli_wrong_password_exit_2(tmp_path, monkeypatch, capsys, fast_kdf):
    store = cfgmod.ConfigStore(tmp_path / "c.enc", n=N)
    store.save(cfgmod.new_config(), "pw")
    monkeypatch.setattr("getpass.getpass", lambda prompt="": "wrong")
    assert cli.main(["--config", str(store.path), "config", "show"]) == 2
    assert "wrong password" in capsys.readouterr().err.lower()


def test_cli_edit_removes_tempfile(tmp_path, monkeypatch, fast_kdf):
    store = cfgmod.ConfigStore(tmp_path / "c.enc", n=N)
    store.save(cfgmod.new_config(), "pw")
    monkeypatch.setattr("getpass.getpass", lambda prompt="": "pw")
    seen = {}
    editor = tmp_path / "ed.sh"
    editor.write_text(
        '#!/bin/sh\necho "$1" > '
        + str(tmp_path / "seen")
        + '\nsed -i \'s/"overlap_days": 14/"overlap_days": 3/\' "$1"\n'
    )
    editor.chmod(0o755)
    monkeypatch.setenv("EDITOR", str(editor))
    assert cli.main(["--config", str(store.path), "config", "edit"]) == 0
    seen["tmp"] = (tmp_path / "seen").read_text().strip()
    assert not os.path.exists(seen["tmp"])
    assert store.load("pw")["overlap_days"] == 3


def test_cli_edit_invalid_json_keeps_config(tmp_path, monkeypatch, fast_kdf):
    store = cfgmod.ConfigStore(tmp_path / "c.enc", n=N)
    store.save(cfgmod.new_config(), "pw")
    monkeypatch.setattr("getpass.getpass", lambda prompt="": "pw")
    editor = tmp_path / "ed.sh"
    editor.write_text('#!/bin/sh\necho "{broken" > "$1"\n')
    editor.chmod(0o755)
    monkeypatch.setenv("EDITOR", str(editor))
    assert cli.main(["--config", str(store.path), "config", "edit"]) == 2
    assert store.load("pw")["overlap_days"] == 14


def test_cli_edit_without_editor_fails_clearly(tmp_path, monkeypatch, capsys):
    monkeypatch.delenv("EDITOR", raising=False)
    monkeypatch.delenv("VISUAL", raising=False)
    monkeypatch.setattr("shutil.which", lambda name: None)
    assert cli.main(["--config", str(tmp_path / "c.enc"), "config", "edit"]) == 2
    err = capsys.readouterr().err
    assert "config set" in err and "editor" in err.lower()


@pytest.mark.parametrize(
    "bad",
    [{"banks": []}, {"banks": {"amex": "x"}}, {"overlap_days": True}],
)
def test_normalize_rejects_malformed_edits(bad):
    with pytest.raises(ConfigError):
        cfgmod.normalize(bad)
