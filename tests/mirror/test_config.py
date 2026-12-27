"""配置的默认值与校验。"""

import pytest

from note_cue_mirror.config import load_config
from note_cue_mirror.errors import ConfigError


def test_defaults() -> None:
    config = load_config({})
    assert (config.history_versions, config.cache_ttl) == (3, "24h")
    assert config.upstream_releases_url == "https://github.com/xiaocLoveMoney/note-cue/releases"
    assert config.upstream_api_url == "https://api.github.com/repos/xiaocLoveMoney/note-cue/releases"
    assert config.upstream_image_prefix == "ghcr.io/xiaoclovemoney"
    assert config.pinned_image_prefix == "127.0.0.1:5010/xiaoclovemoney"
    assert str(config.releases_dir) == "/opt/note-cue-mirror/releases"
    assert str(config.state_dir) == "/var/lib/note-cue-mirror"
    assert str(config.allowed_signers_path) == "/opt/note-cue-hub/current/deploy/node/allowed_signers"


def test_empty_value_means_default() -> None:
    assert load_config({"MIRROR_HISTORY_VERSIONS": "", "MIRROR_CACHE_TTL": ""}) == load_config({})


@pytest.mark.parametrize(
    ("name", "value"),
    [
        ("MIRROR_HISTORY_VERSIONS", "0"),
        ("MIRROR_HISTORY_VERSIONS", "20"),
        ("MIRROR_CACHE_TTL", "1m"),
        ("MIRROR_CACHE_TTL", "9999h"),
        ("MIRROR_UPSTREAM_API_URL", "https://api.example.test:8443/a/b"),
        ("MIRROR_UPSTREAM_IMAGE_PREFIX", "registry.example.test/a/b"),
        ("MIRROR_PINNED_IMAGE_PREFIX", "127.0.0.1:65535/a"),
    ],
)
def test_valid_values_are_accepted(name: str, value: str) -> None:
    load_config({name: value})


@pytest.mark.parametrize(
    ("name", "value"),
    [
        *(("MIRROR_HISTORY_VERSIONS", value) for value in ("-1", "21", "3.0", "03", " 3", "٣", "three", "9" * 5000)),
        # 不带单位会被当成纳秒；0 是永不过期
        *(("MIRROR_CACHE_TTL", value) for value in ("24", "0h", "24d", "1h30m", "10000h", "24h\n", "-1h", "24H")),
        *(
            (name, value)
            for name in ("MIRROR_UPSTREAM_RELEASES_URL", "MIRROR_UPSTREAM_API_URL")
            for value in (
                "http://github.com/a",
                "https://github.com/a/",
                "https://github.com/a?b=c",
                "https://user@github.com/a",
                "https://github.com/a b",
                "https://github.com/a\n",
                "file:///etc/passwd",
                "https://",
            )
        ),
        *(("MIRROR_UPSTREAM_IMAGE_PREFIX", value) for value in ("ghcr.io/A", "ghcr.io/a/", "-x/a", "ghcr.io/a@b")),
        *(
            ("MIRROR_PINNED_IMAGE_PREFIX", value)
            for value in (
                "localhost:5010/a",
                "ghcr.io/a",
                "127.0.0.1/a",
                "127.0.0.1:5010",
                "127.0.0.1:0/a",
                "127.0.0.1:65536/a",
                "127.0.0.1.example.test:5010/a",
                "127.0.0.1:5010/A",
            )
        ),
    ],
)
def test_invalid_value_is_refused_with_its_name(name: str, value: str) -> None:
    with pytest.raises(ConfigError, match=name):
        load_config({name: value})
