from contextlib import closing

import pytest

from bankfetch import cli, db, runner
from bankfetch import config as cfgmod
from bankfetch.model import AccountData, Txn

N = 2**14


class Mod:
    def __init__(self, fn):
        self.fetch = fn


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


def test_fetch_success_saves_state_and_writes_db(setup, tmp_path, monkeypatch, capsys):
    def ok(ctx):
        return [AccountData("giro-1", "g", [Txn(id="1", booking_date="2026-01-01", amount="1.00")])]

    def ok_state(ctx):
        ctx.state["devicetoken"] = "TOK"
        return ok(ctx)

    monkeypatch.setattr(runner, "get_provider", lambda n: Mod(ok if n == "c24" else ok_state))
    assert cli.main(["--config", str(setup.path), "fetch"]) == 0
    assert (tmp_path / "out" / "bankfetch.db").exists()
    err = capsys.readouterr().err
    assert "giro-1" in err and "newest" in err
    with closing(db.connect(tmp_path / "out")) as conn:
        run = conn.execute("SELECT banks, finished_at, summary FROM runs").fetchone()
    assert run["banks"] == "c24" and run["finished_at"] and "giro-1" in run["summary"]
    assert cli.main(["--config", str(setup.path), "fetch", "hanseatic"]) == 0
    assert setup.load("pw")["banks"]["hanseatic"]["state"]["devicetoken"] == "TOK"


def test_fetch_failure_exit_1(setup, monkeypatch, capsys):
    def boom(ctx):
        raise RuntimeError("nope")

    monkeypatch.setattr(runner, "get_provider", lambda n: Mod(boom))
    assert cli.main(["--config", str(setup.path), "fetch"]) == 1
    assert "nope" in capsys.readouterr().err


def test_fetch_bad_args(setup, capsys):
    assert cli.main(["--config", str(setup.path), "fetch", "nobank"]) == 2
    assert cli.main(["--config", str(setup.path), "fetch", "--since", "x"]) == 2


def test_fetch_persists_state_when_later_bank_aborts(setup, monkeypatch):
    data = setup.load("pw")
    data["banks"]["hanseatic"]["enabled"] = True
    data["banks"]["amex"]["enabled"] = True
    setup.save(data, "pw")

    def first(ctx):
        ctx.state["devicetoken"] = "TOK"
        return []

    def second(ctx):
        raise KeyboardInterrupt

    monkeypatch.setattr(
        runner, "get_provider", lambda n: Mod(first if n == "hanseatic" else second)
    )
    assert cli.main(["--config", str(setup.path), "fetch", "hanseatic", "amex"]) != 0
    assert setup.load("pw")["banks"]["hanseatic"]["state"]["devicetoken"] == "TOK"


def test_fetch_persists_state_when_the_bank_itself_is_aborted(setup, monkeypatch):
    data = setup.load("pw")
    data["banks"]["hanseatic"]["enabled"] = True
    setup.save(data, "pw")

    def aborted(ctx):
        ctx.state["devicetoken"] = "TOK"
        raise KeyboardInterrupt

    monkeypatch.setattr(runner, "get_provider", lambda n: Mod(aborted))
    assert cli.main(["--config", str(setup.path), "fetch", "hanseatic"]) != 0
    assert setup.load("pw")["banks"]["hanseatic"]["state"]["devicetoken"] == "TOK"
