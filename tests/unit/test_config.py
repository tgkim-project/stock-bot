from pathlib import Path

import pytest
from pydantic import SecretStr

from stockbot.config import AppConfig, ConfigError, Secrets, load_config

REPO_ROOT = Path(__file__).resolve().parents[2]


def test_defaults_when_no_file():
    cfg = load_config(None)
    assert cfg.toss.base_url == "https://openapi.tossinvest.com"
    assert cfg.token_cache_path == Path("data") / "token.json"


def test_repo_settings_file_is_valid():
    cfg = load_config(REPO_ROOT / "config" / "settings.yaml")
    assert cfg.toss.rate_limit_safety_factor == 0.7


def test_invalid_value_raises(tmp_path):
    p = tmp_path / "s.yaml"
    p.write_text("toss:\n  rate_limit_safety_factor: 5\n", encoding="utf-8")
    with pytest.raises(ConfigError):
        load_config(p)


def test_missing_file_raises(tmp_path):
    with pytest.raises(ConfigError):
        load_config(tmp_path / "nope.yaml")


def test_secrets_normalization():
    s = Secrets(  # type: ignore[call-arg]
        _env_file=None,
        toss_client_id="  abc \n",
        toss_client_secret=SecretStr(" xyz "),
        toss_account_seq="",
    )
    assert s.toss_client_id == "abc"
    assert s.toss_client_secret.get_secret_value() == "xyz"
    assert s.toss_account_seq is None


def test_secrets_from_env_file(tmp_path):
    env = tmp_path / ".env"
    env.write_text("TOSS_CLIENT_ID=id1\nTOSS_CLIENT_SECRET=sec1\nTOSS_ACCOUNT_SEQ=3\n", encoding="utf-8")
    s = Secrets(_env_file=env)  # type: ignore[call-arg]
    assert (s.toss_client_id, s.toss_account_seq) == ("id1", 3)
    assert "sec1" not in repr(s)  # 비밀값은 repr 에 노출되지 않는다


def test_require_credentials():
    with pytest.raises(ConfigError, match="TOSS_CLIENT_SECRET"):
        Secrets(_env_file=None, toss_client_id="id").require_credentials()  # type: ignore[call-arg]


def test_app_config_rejects_unknown_mode():
    with pytest.raises(Exception):
        AppConfig(mode="yolo")  # type: ignore[arg-type]
