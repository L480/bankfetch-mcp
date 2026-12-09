import httpx
import respx

from bankfetch import runner
from bankfetch.http import make_client, redact_headers, redact_text
from bankfetch.model import AccountData, Txn
from bankfetch.prompter import FakePrompter
from bankfetch.providers import base


@respx.mock
def test_debug_redaction():
    respx.post("https://x.example.invalid/token").mock(
        return_value=httpx.Response(
            200,
            json={"access_token": "ACCESS123", "other": "visible"},
            headers={"Set-Cookie": "sid=COOKIE456"},
        )
    )
    lines: list[str] = []
    with make_client(True, lines.append) as c:
        c.post(
            "https://x.example.invalid/token?otp=777888",
            headers={"Authorization": "Bearer BEARER789", "Cookie": "a=COOKIE000", "X-Ok": "fine"},
            data={"password": "PASSWORD1", "loginId": "LOGIN2", "grant_type": "x"},
        )
        c.post("https://x.example.invalid/token", json={"password": "PW2", "otp": "123456", "n": 1})
    out = "\n".join(lines)
    for secret in (
        "ACCESS123",
        "COOKIE456",
        "BEARER789",
        "COOKIE000",
        "PASSWORD1",
        "LOGIN2",
        "777888",
        "PW2",
        "123456",
    ):
        assert secret not in out, secret
    assert "visible" in out and "fine" in out and "grant_type=x" in out


def test_redact_helpers():
    assert "SECRET" not in redact_text('{"encryptedValue":"SECRET","a":"b"}')
    assert redact_headers({"x-axp-account-token": "T", "Accept": "a"}) == {
        "x-axp-account-token": "***",
        "Accept": "a",
    }


def test_no_debug_no_output():
    lines: list[str] = []
    with respx.mock:
        respx.get("https://x.example.invalid/").mock(return_value=httpx.Response(200))
        with make_client(False, lines.append) as c:
            c.get("https://x.example.invalid/")
    assert lines == []


def test_wait_for_times_out():
    t = [0.0]
    ctx = base.Context(
        {},
        {},
        FakePrompter(),
        lambda s: None,
        sleep=lambda s: t.__setitem__(0, t[0] + s),
        clock=lambda: t[0],
    )
    import pytest

    from bankfetch.errors import ProviderError

    with pytest.raises(ProviderError, match="Timeout"):
        ctx.wait_for(lambda: None, "App-Freigabe", interval=5, timeout=300)
    assert t[0] >= 300


class _Mod:
    def __init__(self, fn):
        self.fetch = fn


def test_one_bank_failing_does_not_abort_others(tmp_path, monkeypatch):
    def ok(ctx):
        return [AccountData("giro-1", "g", [Txn(id="1", booking_date="2026-01-01", amount="1.00")])]

    def boom(ctx):
        raise RuntimeError("broken token=ABC123")

    mods = {"hanseatic": _Mod(boom), "c24": _Mod(ok)}
    monkeypatch.setattr(runner, "get_provider", lambda n: mods[n])
    from bankfetch import config as cfgmod

    data = cfgmod.new_config()
    data["output_dir"] = str(tmp_path)
    rows, dirty = runner.run_banks(data, ["hanseatic", "c24"], FakePrompter())
    assert rows[0].error and "ABC123" not in rows[0].error
    assert rows[1].new == "1" and _accounts(tmp_path) == ["c24/giro-1"]
    assert "broken" in runner.format_summary(rows)


def test_output_dir_env_overrides_config(tmp_path, monkeypatch):
    from bankfetch import config as cfgmod

    def ok(ctx):
        return [AccountData("giro-1", "g", [Txn(id="1", booking_date="2026-01-01", amount="1.00")])]

    monkeypatch.setattr(runner, "get_provider", lambda n: _Mod(ok))
    data = cfgmod.new_config()
    data["output_dir"] = str(tmp_path / "from-config")
    monkeypatch.setenv("BANKFETCH_OUTPUT_DIR", str(tmp_path / "from-env"))
    runner.run_banks(data, ["c24"], FakePrompter())
    assert _accounts(tmp_path / "from-env") == ["c24/giro-1"]
    assert not (tmp_path / "from-config").exists()
    assert data["output_dir"] == str(tmp_path / "from-config")


def _accounts(directory):
    from contextlib import closing

    from bankfetch import db

    with closing(db.connect(directory)) as conn:
        return [r[0] for r in conn.execute("SELECT id FROM accounts")]
