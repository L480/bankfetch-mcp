import json
import stat

import httpx
import pytest
import respx

from bankfetch import cli, runner
from bankfetch import config as cfgmod
from bankfetch.errors import ProviderError
from bankfetch.http import (
    SEP,
    error_detail,
    http_status,
    make_client,
    redact_text,
    scrub_literals,
)
from bankfetch.model import AccountData, Txn
from bankfetch.providers import amex, c24, hanseatic
from tests.helpers import make_ctx
from tests.test_hanseatic import BASE, HTML, accounts_route, jwt

N = 2**14
SECRETS = ("S3CR3T-ACCESS", "S3CR3T-COOKIE", "PW-FAKE-1", "OTP-424242", "BLUEBOX-9", "DEVTOK-7")


def test_error_detail_fields_truncated_and_redacted():
    resp = httpx.Response(
        400,
        json={
            "error": "invalid_grant",
            "error_description": "x" * 500,
            "message": "token=S3CR3T-ACCESS",
            "code": 17,
        },
    )
    detail = error_detail(resp)
    assert detail.startswith("invalid_grant" + SEP + "x" * 200 + SEP)
    assert "S3CR3T" not in detail and detail.endswith("code 17")
    assert http_status(httpx.Response(500, text="<html>")) == "HTTP 500"
    assert http_status(resp).startswith("HTTP 400: invalid_grant")


@respx.mock
def test_hanseatic_login_error_detail():
    respx.get(hanseatic.SIGN_IN_URL).mock(return_value=httpx.Response(200, text=HTML))
    base = "https://api.example.invalid"

    def token(request):
        if "client_credentials" in request.content.decode():
            return httpx.Response(200, json={"access_token": "g"})
        return httpx.Response(
            400, json={"error": "invalid_grant", "error_description": "Customer locked"}
        )

    respx.post(f"{base}/token").mock(side_effect=token)
    ctx, _ = make_ctx({"login_id": "C", "password": "p"})
    with pytest.raises(ProviderError, match=r"Login failed \(HTTP 400: invalid_grant"):
        hanseatic.fetch(ctx)


@respx.mock
def test_c24_error_detail():
    respx.get(c24.API + c24.P_QR_GENERATE).mock(
        return_value=httpx.Response(503, json={"message": "Maintenance"})
    )
    with pytest.raises(ProviderError, match="HTTP 503: Maintenance"):
        c24.fetch(make_ctx({})[0])


@respx.mock
def test_amex_login_rejected_shows_code_and_texts():
    status = {
        "success": False,
        "reportingCode": "LOGON1012",
        "message": "Account temporarily locked",
        "statusDescription": "Please use the web portal password=PW-FAKE-1",
    }
    respx.post(amex.URL_LOGIN).mock(return_value=httpx.Response(200, json={"status": status}))
    respx.get(amex.URL_LOGOUT).mock(return_value=httpx.Response(200))
    ctx, _ = make_ctx({"user": "u", "password": "p"})
    with pytest.raises(ProviderError) as e:
        amex.fetch(ctx)
    msg = str(e.value)
    assert "LOGON1012" in msg and "locked" in msg and "web portal" in msg
    assert "PW-FAKE-1" not in msg


@respx.mock
def test_debug_file_log_truncates_and_redacts_json_keys():
    respx.post("https://x.example.invalid/t").mock(
        return_value=httpx.Response(
            200,
            json={
                "access_token": "S3CR3T-ACCESS",
                "nested": {
                    "blueboxvalues": "BLUEBOX-9",
                    "pin": ["1", "2"],
                    "DEVICETOKEN": "DEVTOK-7",
                },
                "filler": "f" * 6000,
            },
            headers={"Set-Cookie": "sid=S3CR3T-COOKIE"},
        )
    )
    stderr: list[str] = []
    logged: list[str] = []
    with make_client(True, stderr.append, logged.append) as c:
        c.post("https://x.example.invalid/t?otp=OTP-424242&ok=1", json={"password": "PW-FAKE-1"})
    out = "\n".join(logged)
    for s in SECRETS:
        assert s not in out and s not in "\n".join(stderr)
    assert "POST https://x.example.invalid/t?otp=***&ok=1" in out
    body = next(x for x in logged if x.startswith("< body"))
    assert len(body) < 4200 and "truncated" in body
    stderr_body = next(x for x in stderr if x.startswith("< body"))
    assert len(stderr_body) < 1100


def test_redact_text_jwt_and_structural():
    assert "eyJ" not in redact_text("x eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxIn0.sig y")
    assert "NESTED" not in redact_text(json.dumps({"client_secret": {"a": "NESTED"}}))


@pytest.fixture
def setup(tmp_path, monkeypatch):
    monkeypatch.setattr(cfgmod.ConfigStore.__init__, "__defaults__", (N,))
    store = cfgmod.ConfigStore(tmp_path / "c.enc", n=N)
    data = cfgmod.new_config()
    data["output_dir"] = str(tmp_path / "out")
    for name in ("hanseatic", "amex", "scalable"):
        data["banks"][name]["enabled"] = False
    store.save(data, "pw")
    monkeypatch.setattr("getpass.getpass", lambda prompt="": "pw")
    return store


class Mod:
    def __init__(self, fn):
        self.fetch = fn


def test_fetch_writes_last_run_log(setup, tmp_path, monkeypatch, capsys):
    def prov(ctx):
        ctx.prompter.info("Info message visible")
        code = ctx.prompter.ask_code("Code eingeben", 6)
        ctx.prompter.show_qr("QR-PAYLOAD-SECRET", "QR scannen")
        assert code
        if ctx.cfg.get("fail"):
            raise RuntimeError("broken access_token=S3CR3T-ACCESS")
        return [AccountData("giro-1", "g", [Txn(id="1", booking_date="2026-01-01", amount="1.00")])]

    monkeypatch.setattr(runner, "get_provider", lambda n: Mod(prov))
    from bankfetch.prompter import FakePrompter

    monkeypatch.setattr(runner, "TerminalPrompter", lambda: FakePrompter(["CODE-ANSWER"]))
    assert cli.main(["--config", str(setup.path), "fetch"]) == 0
    log = tmp_path / "out" / "last-run.log"
    assert stat.S_IMODE(log.stat().st_mode) == 0o600
    text = log.read_text()
    assert "Info message visible" in text and "giro-1" in text and "newest" in text
    assert (
        "CODE-ANSWER" not in text and "QR-PAYLOAD-SECRET" not in text and "pw" not in text.split()
    )
    assert "Log:" in capsys.readouterr().err

    data = setup.load("pw")
    data["banks"]["c24"]["fail"] = True
    setup.save(data, "pw")
    monkeypatch.setattr(runner, "TerminalPrompter", lambda: FakePrompter(["CODE-ANSWER"]))
    assert cli.main(["--config", str(setup.path), "fetch", "--debug"]) == 1
    text = log.read_text()
    assert "ERROR c24: RuntimeError" in text and "Traceback" in text
    assert "Info message visible" in text  # overwritten, not appended: single run header
    assert text.count("bankfetch run") == 1
    for s in (*SECRETS, "CODE-ANSWER", "QR-PAYLOAD-SECRET"):
        assert s not in text


@pytest.mark.parametrize(
    ("answer", "default", "expected"),
    [
        ("y", False, True),
        ("J", False, True),
        ("yes", False, True),
        ("n", True, False),
        ("", True, True),
    ],
)
def test_yes_accepts_y_and_j(monkeypatch, answer, default, expected):
    monkeypatch.setattr("builtins.input", lambda prompt="": answer)
    assert cli._yes("ok?", default) is expected


def test_scrub_literals_longest_first_and_ignores_empty():
    assert (
        scrub_literals("a LOGINID-77 LOGINID-7 x", ("LOGINID-7", "", "LOGINID-77")) == "a *** *** x"
    )


@respx.mock
def test_debug_trace_scrubs_literal_login_id(setup, tmp_path, monkeypatch, capsys):
    data = setup.load("pw")
    data["banks"]["hanseatic"].update(enabled=True, login_id="LOGINID-8841", password="pw-fake")
    data["banks"]["c24"]["enabled"] = False
    setup.save(data, "pw")
    respx.get(hanseatic.SIGN_IN_URL).mock(return_value=httpx.Response(200, text=HTML))

    def token(request):
        if "client_credentials" in request.content.decode():
            return httpx.Response(200, json={"access_token": "generic"})
        if "devicetoken" not in request.headers:
            return httpx.Response(200, json={"id_token": jwt({"sca_id": "SCA1"})})
        return httpx.Response(200, json={"access_token": "usertok"})

    respx.post(f"{BASE}/token").mock(side_effect=token)
    respx.get(f"{BASE}{hanseatic.SCA_CUSTOMER}LOGINID-8841/status/SCA1").mock(
        return_value=httpx.Response(
            200, json={"status": "complete", "resultData": {"DEVICETOKEN": "DEV-TOKEN"}}
        )
    )
    accounts_route(respx)
    respx.get(url__startswith=f"{BASE}{hanseatic.TRANSACTIONS}").mock(
        return_value=httpx.Response(200, json={"transactions": [], "more": False})
    )
    cli.main(["--config", str(setup.path), "fetch", "--debug", "hanseatic"])
    text = (tmp_path / "out" / "last-run.log").read_text()
    assert "/status/SCA1" in text and "/customer/***/status/SCA1" in text
    assert "LOGINID-8841" not in text and "LOGINID-8841" not in capsys.readouterr().err
