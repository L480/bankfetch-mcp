import sys
import types

import pytest

from bankfetch import config as cfgmod
from bankfetch import providers
from bankfetch.errors import ProviderError
from bankfetch.providers.base import ProviderInfo


def test_registry_is_sorted_and_complete():
    assert providers.provider_names() == ("amex", "c24", "hanseatic", "scalable")
    assert providers.provider_names() == cfgmod.BANKS
    for name, mod in providers.PROVIDERS.items():
        assert mod.INFO.name == name and callable(mod.fetch)


def test_config_derived_from_registry():
    assert {"password", "login_id", "user", "cards"} == cfgmod.SECRET_KEYS
    assert cfgmod.DEFAULTS["banks"]["scalable"] == {"enabled": False, "sc_path": "sc"}
    assert cfgmod.DEFAULTS["banks"]["hanseatic"]["state"] == {}
    assert cfgmod.STATEFUL == ("amex", "hanseatic")


def test_normalize_fills_bank_added_after_init():
    old = {"output_dir": "x", "banks": {"c24": {"enabled": False}}}
    merged = cfgmod.normalize(old)
    assert merged["banks"]["c24"] == {"enabled": False}
    assert merged["banks"]["scalable"] == {"enabled": False, "sc_path": "sc"}
    assert merged["banks"]["amex"]["otp_order"] == "ES"
    assert merged["banks"]["hanseatic"]["state"] == {}


def test_new_config_does_not_share_defaults():
    cfgmod.new_config()["banks"]["hanseatic"]["state"]["x"] = 1
    assert cfgmod.DEFAULTS["banks"]["hanseatic"]["state"] == {}


def test_get_provider_unknown():
    with pytest.raises(ProviderError, match="Unknown bank 'nope'"):
        providers.get_provider("nope")


def _fake_package(monkeypatch, tmp_path, files):
    for key in [k for k in sys.modules if k.startswith("fakeproviders.")]:
        monkeypatch.delitem(sys.modules, key)
    pkg = tmp_path / "fakeproviders"
    pkg.mkdir()
    (pkg / "__init__.py").write_text("")
    for name, body in files.items():
        (pkg / f"{name}.py").write_text(body)
    monkeypatch.syspath_prepend(str(tmp_path))
    mod = types.ModuleType("fakeproviders")
    mod.__path__ = [str(pkg)]
    monkeypatch.setitem(sys.modules, "fakeproviders", mod)
    monkeypatch.setattr(providers, "__path__", [str(pkg)])
    monkeypatch.setattr(providers, "__name__", "fakeproviders")


def test_discovery_skips_underscore_and_base(monkeypatch, tmp_path):
    ok = (
        "from bankfetch.providers.base import ProviderInfo\n"
        "INFO = ProviderInfo(name='zed', label='Z', defaults={})\n"
        "def fetch(ctx): return []\n"
    )
    _fake_package(monkeypatch, tmp_path, {"zed": ok, "_hidden": "raise RuntimeError", "base": "x"})
    assert list(providers._discover()) == ["zed"]


@pytest.mark.parametrize(
    ("body", "msg"),
    [
        ("def fetch(ctx): return []\n", "'INFO'"),
        (
            "from bankfetch.providers.base import ProviderInfo\n"
            "INFO = ProviderInfo(name='bad', label='B', defaults={})\n",
            "'fetch'",
        ),
        (
            "from bankfetch.providers.base import ProviderInfo\n"
            "INFO = ProviderInfo(name='other', label='B', defaults={})\n"
            "def fetch(ctx): return []\n",
            "INFO.name 'other'",
        ),
    ],
)
def test_discovery_fails_loudly(monkeypatch, tmp_path, body, msg):
    _fake_package(monkeypatch, tmp_path, {"bad": body})
    with pytest.raises(ProviderError, match=msg):
        providers._discover()


def test_provider_info_is_frozen():
    info = ProviderInfo(name="a", label="A", defaults={})
    with pytest.raises(AttributeError):
        info.name = "b"  # type: ignore[misc]
