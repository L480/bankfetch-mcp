import pytest

from bankfetch import config as cfgmod

FAST_N = 2**14


@pytest.fixture
def store(tmp_path):
    return cfgmod.ConfigStore(tmp_path / "cfg" / "config.enc", n=FAST_N)
