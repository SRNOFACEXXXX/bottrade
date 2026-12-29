import pytest

from bottrade import config, data


@pytest.fixture(scope="session")
def md():
    return data.synthetic(700, seed=3)


@pytest.fixture
def cfg(tmp_path):
    c = config.load()
    c.state_dir = str(tmp_path / "state")
    c.strategy.use_macro = False
    return c
