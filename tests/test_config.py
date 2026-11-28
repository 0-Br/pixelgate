"""错误类别、三个根的查找、配置的校验与初始化。"""

import tomllib
from collections.abc import Callable, Mapping
from pathlib import Path

import pytest

from conftest import ROOT_ENV, TomlValue
from pixelgate.config import (
    CONFIG_FILENAME,
    FORMAT_FILENAME,
    Config,
    Roots,
    check_roots,
    init_roots,
    load_config,
    resolve_roots,
    template_text,
)
from pixelgate.errors import ErrorCategory, PixelgateError

type WriteConfig = Callable[[Mapping[str, TomlValue]], Path]

# -----------------------------------------------------------------------------
# 错误类别


def test_every_category_has_message() -> None:
    for category in ErrorCategory:
        error = PixelgateError(category)
        assert error.category is category
        assert error.message_safe.strip()


def test_message_safe_appends_detail() -> None:
    plain = PixelgateError(ErrorCategory.UPSTREAM_ERROR).message_safe
    error = PixelgateError(
        ErrorCategory.UPSTREAM_ERROR, detail="状态码 503", http_status=503
    )
    assert error.message_safe.startswith(plain)
    assert error.message_safe.endswith("状态码 503")
    assert error.http_status == 503


def test_category_list_matches_design() -> None:
    assert {category.value for category in ErrorCategory} == {
        "config_invalid",
        "auth_helper_failed",
        "request_invalid",
        "input_missing",
        "input_undecodable",
        "input_too_large",
        "not_found",
        "approval_required",
        "target_denied",
        "gateway_unreachable",
        "upstream_interrupted",
        "timeout",
        "response_too_large",
        "upstream_error",
        "upstream_no_image",
        "upstream_bad_image",
        "library_error",
        "cancelled",
        "internal_error",
    }


# -----------------------------------------------------------------------------
# 三个根


def _clear_root_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in ROOT_ENV:
        monkeypatch.delenv(name, raising=False)


def test_roots_not_under_home() -> None:
    home = Path.home().resolve()
    roots = resolve_roots()
    for path in (roots.config_dir, roots.data_dir, roots.state_dir):
        assert not path.resolve().is_relative_to(home)


def test_env_overrides_default(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PIXELGATE_DATA_DIR", str(tmp_path / "elsewhere"))
    assert resolve_roots().data_dir == tmp_path / "elsewhere"


def test_explicit_overrides_env(tmp_path: Path) -> None:
    roots = resolve_roots(config_dir=tmp_path / "explicit")
    assert roots.config_dir == tmp_path / "explicit"


def test_relative_env_made_absolute(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("PIXELGATE_STATE_DIR", "relative-state")
    assert resolve_roots().state_dir == tmp_path / "relative-state"


def test_default_locations_under_home(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _clear_root_env(monkeypatch)
    for name in ("XDG_CONFIG_HOME", "XDG_DATA_HOME", "XDG_STATE_HOME"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    roots = resolve_roots()
    assert roots == Roots(
        config_dir=tmp_path / "home" / ".config" / "pixelgate",
        data_dir=tmp_path / "home" / ".local" / "share" / "pixelgate",
        state_dir=tmp_path / "home" / ".local" / "state" / "pixelgate",
    )


def test_absolute_xdg_used(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _clear_root_env(monkeypatch)
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg-config"))
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "xdg-data"))
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "xdg-state"))
    roots = resolve_roots()
    assert roots.config_dir == tmp_path / "xdg-config" / "pixelgate"
    assert roots.data_dir == tmp_path / "xdg-data" / "pixelgate"
    assert roots.state_dir == tmp_path / "xdg-state" / "pixelgate"


def test_relative_xdg_ignored(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _clear_root_env(monkeypatch)
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("XDG_CONFIG_HOME", "relative-config")
    monkeypatch.setenv("XDG_DATA_HOME", "relative-data")
    monkeypatch.setenv("XDG_STATE_HOME", "relative-state")
    roots = resolve_roots()
    assert roots.config_dir == tmp_path / "home" / ".config" / "pixelgate"
    assert roots.data_dir == tmp_path / "home" / ".local" / "share" / "pixelgate"
    assert roots.state_dir == tmp_path / "home" / ".local" / "state" / "pixelgate"


def test_resolve_does_not_create(roots: Roots) -> None:
    resolve_roots()
    assert not roots.config_dir.exists()
    assert not roots.data_dir.exists()
    assert not roots.state_dir.exists()


# -----------------------------------------------------------------------------
# 模板


def test_template_covers_every_key() -> None:
    parsed = tomllib.loads(template_text())
    assert set(parsed) == set(Config.model_fields)


def test_template_validates_with_real_helper(key_helper: Path) -> None:
    parsed = tomllib.loads(template_text())
    parsed["client_key_helper"] = str(key_helper)
    config = Config.model_validate(parsed)
    assert config.sheet_font is None
    assert config.gateway_start_command == ()
    assert config.strip_metadata is False


# -----------------------------------------------------------------------------
# 配置的校验


def _config_error(roots: Roots) -> PixelgateError:
    with pytest.raises(PixelgateError) as caught:
        load_config(roots)
    assert caught.value.category is ErrorCategory.CONFIG_INVALID
    return caught.value


def test_valid_config_loads_with_defaults(
    roots: Roots, write_config: WriteConfig, valid_config: dict[str, TomlValue]
) -> None:
    write_config(valid_config)
    config = load_config(roots)
    assert config.port == 18317
    assert config.model == "gpt-image-2.6-sunburst"
    assert config.max_parallel == 6
    assert config.open_command == ()
    assert config.sheet_font is None
    assert config.strip_metadata is False


def test_strip_metadata_must_be_boolean(
    roots: Roots, write_config: WriteConfig, valid_config: dict[str, TomlValue]
) -> None:
    write_config({**valid_config, "strip_metadata": 1})
    assert "strip_metadata" in _config_error(roots).message_safe


def test_unknown_key_reports_only_key_name(
    roots: Roots, write_config: WriteConfig, valid_config: dict[str, TomlValue]
) -> None:
    write_config({**valid_config, "colour": "value-that-must-not-leak"})
    error = _config_error(roots)
    assert "colour" in error.message_safe
    assert "value-that-must-not-leak" not in error.message_safe


def test_missing_required_key_reports_key_name(
    roots: Roots, write_config: WriteConfig, valid_config: dict[str, TomlValue]
) -> None:
    del valid_config["client_key_helper"]
    write_config(valid_config)
    assert "client_key_helper" in _config_error(roots).message_safe


@pytest.mark.parametrize(
    "base_url",
    [
        "http://192.0.2.10:18317/v1",
        "http://localhost:18317/v1",
        "https://127.0.0.1:18317/v1",
        "http://127.0.0.1/v1",
        "http://127.0.0.1:80/v1",
        "http://127.0.0.1:18317/v2",
        "http://user:pw@127.0.0.1:18317/v1",
        "http://127.0.0.1:18317/v1?x=1",
    ],
)
def test_base_url_rejected(
    roots: Roots,
    write_config: WriteConfig,
    valid_config: dict[str, TomlValue],
    base_url: str,
) -> None:
    write_config({**valid_config, "base_url": base_url})
    error = _config_error(roots)
    assert "base_url" in error.message_safe
    assert base_url not in error.message_safe


def test_helper_not_executable_rejected(
    roots: Roots, write_config: WriteConfig, valid_config: dict[str, TomlValue]
) -> None:
    helper = Path(str(valid_config["client_key_helper"]))
    helper.chmod(0o600)
    write_config(valid_config)
    assert "client_key_helper" in _config_error(roots).message_safe


def test_helper_relative_path_rejected(
    roots: Roots, write_config: WriteConfig, valid_config: dict[str, TomlValue]
) -> None:
    write_config({**valid_config, "client_key_helper": "bin/client-key-helper"})
    assert "client_key_helper" in _config_error(roots).message_safe


def test_helper_missing_rejected(
    roots: Roots,
    write_config: WriteConfig,
    valid_config: dict[str, TomlValue],
    tmp_path: Path,
) -> None:
    write_config({**valid_config, "client_key_helper": str(tmp_path / "absent")})
    assert "client_key_helper" in _config_error(roots).message_safe


def test_max_parallel_must_be_positive(
    roots: Roots, write_config: WriteConfig, valid_config: dict[str, TomlValue]
) -> None:
    write_config({**valid_config, "max_parallel": 0})
    assert "max_parallel" in _config_error(roots).message_safe


def test_sheet_font_must_exist(
    roots: Roots,
    write_config: WriteConfig,
    valid_config: dict[str, TomlValue],
    tmp_path: Path,
) -> None:
    write_config({**valid_config, "sheet_font": str(tmp_path / "absent.ttf")})
    assert "sheet_font" in _config_error(roots).message_safe


def test_command_lists_loaded(
    roots: Roots, write_config: WriteConfig, valid_config: dict[str, TomlValue]
) -> None:
    write_config(
        {
            **valid_config,
            "gateway_start_command": ["gateway-ctl", "start"],
            "open_command": ["viewer"],
        }
    )
    config = load_config(roots)
    assert config.gateway_start_command == ("gateway-ctl", "start")
    assert config.open_command == ("viewer",)


def test_unparseable_config_rejected(roots: Roots) -> None:
    roots.config_dir.mkdir(parents=True)
    (roots.config_dir / CONFIG_FILENAME).write_text(
        "base_url = = secret\n", encoding="utf-8"
    )
    assert "secret" not in _config_error(roots).message_safe


def test_missing_config_dir_mentions_init(roots: Roots) -> None:
    assert "pixelgate init" in _config_error(roots).message_safe


def test_missing_config_file_mentions_init(roots: Roots) -> None:
    roots.config_dir.mkdir(parents=True)
    assert "pixelgate init" in _config_error(roots).message_safe


# -----------------------------------------------------------------------------
# 初始化与根的核对


def test_init_creates_roots_and_template(roots: Roots, loose_umask: None) -> None:
    created = init_roots(roots)
    config_path = roots.config_dir / CONFIG_FILENAME
    format_path = roots.data_dir / FORMAT_FILENAME
    assert {roots.config_dir, config_path, roots.data_dir, format_path} <= set(created)
    assert config_path.read_text(encoding="utf-8") == template_text()
    assert format_path.read_text(encoding="utf-8").strip() == "2"
    for directory in (roots.config_dir, roots.data_dir):
        assert directory.stat().st_mode & 0o777 == 0o700
    for file in (config_path, format_path):
        assert file.stat().st_mode & 0o777 == 0o600


def test_init_does_not_create_state_dir(roots: Roots) -> None:
    init_roots(roots)
    assert not roots.state_dir.exists()


def test_init_keeps_existing_config(roots: Roots) -> None:
    init_roots(roots)
    config_path = roots.config_dir / CONFIG_FILENAME
    config_path.write_text("# 使用者改过\n", encoding="utf-8")
    assert init_roots(roots) == []
    assert config_path.read_text(encoding="utf-8") == "# 使用者改过\n"


def test_init_refuses_nonempty_data_root_without_format(roots: Roots) -> None:
    roots.data_dir.mkdir(parents=True)
    (roots.data_dir / "20260101-old").mkdir()
    with pytest.raises(PixelgateError) as caught:
        init_roots(roots)
    assert caught.value.category is ErrorCategory.LIBRARY_ERROR
    assert not roots.config_dir.exists()
    assert sorted(p.name for p in roots.data_dir.iterdir()) == ["20260101-old"]


def test_init_refuses_format_mismatch(roots: Roots) -> None:
    roots.data_dir.mkdir(parents=True)
    (roots.data_dir / FORMAT_FILENAME).write_text("1\n", encoding="utf-8")
    with pytest.raises(PixelgateError) as caught:
        init_roots(roots)
    assert caught.value.category is ErrorCategory.LIBRARY_ERROR
    assert not roots.config_dir.exists()


def test_init_accepts_empty_data_root(roots: Roots) -> None:
    roots.data_dir.mkdir(parents=True)
    created = init_roots(roots)
    assert roots.data_dir / FORMAT_FILENAME in created
    assert roots.data_dir not in created


def test_check_roots_passes_after_init(roots: Roots) -> None:
    init_roots(roots)
    check_roots(roots)


def test_check_roots_missing_data_root_mentions_init(roots: Roots) -> None:
    with pytest.raises(PixelgateError) as caught:
        check_roots(roots)
    assert caught.value.category is ErrorCategory.CONFIG_INVALID
    assert "pixelgate init" in caught.value.message_safe


def test_check_roots_format_mismatch(roots: Roots) -> None:
    init_roots(roots)
    (roots.data_dir / FORMAT_FILENAME).write_text("3\n", encoding="utf-8")
    with pytest.raises(PixelgateError) as caught:
        check_roots(roots)
    assert caught.value.category is ErrorCategory.LIBRARY_ERROR


def test_check_roots_missing_format_with_content(roots: Roots) -> None:
    roots.data_dir.mkdir(parents=True)
    (roots.data_dir / "stray.txt").write_text("x", encoding="utf-8")
    with pytest.raises(PixelgateError) as caught:
        check_roots(roots)
    assert caught.value.category is ErrorCategory.LIBRARY_ERROR
