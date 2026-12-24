from pathlib import Path

import pytest

from hermes_artifacts.config import ConfigError, load

GOOD = {
    "APP_ORIGIN": "https://artifacts.example.com:10000",
    "CONTENT_ORIGIN": "https://content.example.net",
    "OWNER_LOGIN": "owner@example.com",
    "INTERNAL_CIDRS": "100.64.0.0/10, fd7a:115c:a1e0::/48",
    "DATA_DIR": "/data",
}


def test_loads_a_complete_environment():
    s = load(GOOD)
    assert s.app_origin == "https://artifacts.example.com:10000"
    assert s.content_origin == "https://content.example.net"
    assert [str(n) for n in s.internal_cidrs] == ["100.64.0.0/10", "fd7a:115c:a1e0::/48"]
    assert s.store == Path("/data/store")
    assert s.flags == Path("/data/flags")
    assert s.token_key == Path("/data/secret/token.key")
    assert s.brand_dir is None


@pytest.mark.parametrize("name", GOOD)
@pytest.mark.parametrize("value", [None, "", "  "])
def test_every_setting_is_required(name, value):
    env = {k: v for k, v in GOOD.items() if k != name}
    if value is not None:
        env[name] = value
    with pytest.raises(ConfigError, match=name):
        load(env)


def test_trailing_slash_is_dropped():
    assert (
        load(GOOD | {"APP_ORIGIN": "https://artifacts.example.com/"}).app_origin
        == "https://artifacts.example.com"
    )


@pytest.mark.parametrize(
    "value",
    [
        "artifacts.example.com",
        "ftp://artifacts.example.com",
        "https://artifacts.example.com/path",
        "https://user:pw@artifacts.example.com",
        "https://artifacts.example.com?x=1",
        "https://artifacts.example.com:notaport",
        "https://a.example.com; script-src *",
        "https://*",
    ],
)
def test_rejects_values_that_are_not_plain_origins(value):
    with pytest.raises(ConfigError, match="APP_ORIGIN"):
        load(GOOD | {"APP_ORIGIN": value})


@pytest.mark.parametrize("value", ["https://artifacts.example.com", "https://ARTIFACTS.example.com:8443"])
def test_content_must_live_on_another_host(value):
    with pytest.raises(ConfigError, match="different host"):
        load(GOOD | {"CONTENT_ORIGIN": value})


@pytest.mark.parametrize("value", ["0.0.0.0/0", "100.64.0.0/10,::/0", "nonsense", "10.0.0.1/8", ","])
def test_rejects_unsafe_or_invalid_networks(value):
    with pytest.raises(ConfigError, match="INTERNAL_CIDRS"):
        load(GOOD | {"INTERNAL_CIDRS": value})


def test_data_dir_must_be_absolute():
    with pytest.raises(ConfigError, match="DATA_DIR"):
        load(GOOD | {"DATA_DIR": "data"})


def test_errors_do_not_echo_credentials():
    with pytest.raises(ConfigError) as e:
        load(GOOD | {"APP_ORIGIN": "https://user:hunter2@artifacts.example.com"})
    assert "hunter2" not in str(e.value)
