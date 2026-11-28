"""本机配置与三个根：查找、读取、校验与初始化。

三个根是本机配置目录、数据根（生成库）与状态目录。每个根的查找次序是显式给出的路径
（命令行选项）、`PIXELGATE_*_DIR` 环境变量、`XDG_*_HOME` 之下的 `pixelgate`、home 之下的
缺省位置，前者覆盖后者；`XDG_*_HOME` 只在设置并且是绝对路径时采用。根在调用
`resolve_roots` 时解析，不在导入时固定。

本机配置目录与数据根只由 `init_roots` 建立；状态目录由写入它的模块按需建立。目录的
权限是 0700，文件是 0600，写入一律排他创建，不覆盖已有的文件。格式版本、它的核对与写入
的办法只在 `library` 里定义，本模块引用它们。

配置是本机配置目录里的 `config.toml`，键的清单是 `Config` 的字段。校验失败的说明只写
键名，不回显取值。
"""

import os
import tomllib
from dataclasses import dataclass
from importlib import resources
from pathlib import Path
from urllib.parse import urlsplit

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StrictBool,
    StrictInt,
    StrictStr,
    ValidationError,
    field_validator,
)

from pixelgate.errors import ErrorCategory, PixelgateError
from pixelgate.library import (
    FORMAT_FILENAME,
    FORMAT_VERSION,
    INIT_HINT,
    check_data_root,
    check_format,
    ensure_dir,
    write_new,
)

APP_NAME = "pixelgate"
CONFIG_FILENAME = "config.toml"
DEFAULT_MODEL = "gpt-image-2.6-sunburst"
DEFAULT_MAX_PARALLEL = 6

GATEWAY_SCHEME = "http"
GATEWAY_HOST = "127.0.0.1"
GATEWAY_PATH = "/v1"
#: http 的缺省端口。httpx 把与协议缺省相同的端口归一化为空，传输层的守卫比对端口时
#: 就会对不上，所以配置层不接受它。
HTTP_DEFAULT_PORT = 80
PORT_MAX = 65535


@dataclass(frozen=True, slots=True)
class Roots:
    """三个根的绝对路径。"""

    config_dir: Path
    data_dir: Path
    state_dir: Path


class Config(BaseModel):
    """本机配置 `config.toml` 的内容，字段就是键的完整清单。

    说明
    ----------
    TOML 没有空值，所以两个命令键以空表、`sheet_font` 以空串表示没有设置；
    读入之后分别是空元组与 None。
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    base_url: StrictStr
    client_key_helper: Path
    model: StrictStr = Field(default=DEFAULT_MODEL, min_length=1)
    gateway_start_command: tuple[StrictStr, ...] = ()
    max_parallel: StrictInt = Field(default=DEFAULT_MAX_PARALLEL, ge=1)
    open_command: tuple[StrictStr, ...] = ()
    sheet_font: Path | None = None
    strip_metadata: StrictBool = False

    @field_validator("base_url")
    @classmethod
    def _check_base_url(cls, value: str) -> str:
        """`base_url` 须是回环网关的地址，判据见 `gateway_port`。"""
        gateway_port(value)
        return value

    @field_validator("client_key_helper")
    @classmethod
    def _check_helper(cls, value: Path) -> Path:
        """凭据 helper 须是绝对路径、已有的文件，并且可以执行。"""
        _require_file(value)
        if not os.access(value, os.X_OK):
            raise ValueError("不可执行")
        return value

    @field_validator("gateway_start_command", "open_command")
    @classmethod
    def _check_command(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        """两个命令键的参数表里不得有空串；空表表示没有设置。"""
        if any(not part for part in value):
            raise ValueError("参数表里不得有空串")
        return value

    @field_validator("sheet_font", mode="before")
    @classmethod
    def _empty_font_is_unset(cls, value: object) -> object:
        return None if value == "" else value

    @field_validator("sheet_font")
    @classmethod
    def _check_font(cls, value: Path | None) -> Path | None:
        return None if value is None else _require_file(value)

    @property
    def port(self) -> int:
        """`base_url` 里的端口，供传输层的守卫比对。"""
        return gateway_port(self.base_url)


def _resolve_one(
    explicit: Path | None, env_name: str, xdg_name: str, fallback: tuple[str, ...]
) -> Path:
    """按查找次序取一个根；相对的显式路径与环境变量按当前目录换成绝对路径。"""
    if explicit is not None:
        return Path(explicit).absolute()
    value = os.environ.get(env_name)
    if value:
        return Path(value).absolute()
    xdg = os.environ.get(xdg_name)
    if xdg and Path(xdg).is_absolute():
        return Path(xdg) / APP_NAME
    return Path.home().joinpath(*fallback, APP_NAME)


def _require_file(path: Path) -> Path:
    """核对路径是绝对路径并且指向一个已有的文件。"""
    if not path.is_absolute():
        raise ValueError("须为绝对路径")
    if not path.is_file():
        raise ValueError("不是已有的文件")
    return path


def _key_names(error: ValidationError) -> str:
    """把校验失败的位置换成只含键名的说明。"""
    keys = sorted({str(item["loc"][0]) for item in error.errors() if item["loc"]})
    return "键 " + "、".join(keys) if keys else "配置的顶层不是表"


def resolve_roots(
    *,
    config_dir: Path | None = None,
    data_dir: Path | None = None,
    state_dir: Path | None = None,
) -> Roots:
    """解析三个根，不建立任何目录。

    参数
    ----------
    config_dir, data_dir, state_dir : Path | None
        显式给出的路径，通常来自命令行选项；给出时优先于环境变量与缺省位置。

    返回
    ----------
    Roots
        三个根的绝对路径。
    """
    return Roots(
        config_dir=_resolve_one(
            config_dir, "PIXELGATE_CONFIG_DIR", "XDG_CONFIG_HOME", (".config",)
        ),
        data_dir=_resolve_one(
            data_dir, "PIXELGATE_DATA_DIR", "XDG_DATA_HOME", (".local", "share")
        ),
        state_dir=_resolve_one(
            state_dir, "PIXELGATE_STATE_DIR", "XDG_STATE_HOME", (".local", "state")
        ),
    )


def gateway_port(base_url: str) -> int:
    """校验网关地址的形态并取出显式的端口。

    只接受 `http://127.0.0.1:<端口>/v1`：端口显式写出且不是 80，不带用户名与密码，
    不带查询串与片段，路径恰为 `/v1`。

    参数
    ----------
    base_url : str
        配置里的网关地址。

    返回
    ----------
    int
        端口。

    异常
    ----------
    ValueError
        形态不合法。消息不含地址本身，因为它会进入配置校验的说明。
    """
    parts = urlsplit(base_url)
    if parts.scheme != GATEWAY_SCHEME or parts.hostname != GATEWAY_HOST:
        raise ValueError(f"只接受 {GATEWAY_SCHEME}://{GATEWAY_HOST}")
    if parts.username is not None or parts.password is not None:
        raise ValueError("不得带用户名或密码")
    if parts.query or parts.fragment:
        raise ValueError("不得带查询串或片段")
    if parts.path != GATEWAY_PATH:
        raise ValueError(f"路径须恰为 {GATEWAY_PATH}")
    try:
        port = parts.port
    except ValueError as err:
        raise ValueError("端口超出范围") from err
    if port is None or not 1 <= port <= PORT_MAX:
        raise ValueError("须带显式的端口")
    if port == HTTP_DEFAULT_PORT:
        raise ValueError(f"不接受 http 的缺省端口 {HTTP_DEFAULT_PORT}")
    return port


def load_config(roots: Roots) -> Config:
    """读取并校验本机配置。

    参数
    ----------
    roots : Roots
        三个根；只用到其中的本机配置目录。

    返回
    ----------
    Config
        校验之后的配置。

    异常
    ----------
    PixelgateError
        `config_invalid`：本机配置目录或配置文件不存在（说明里提到 `pixelgate init`），
        文件无法读取或解析，或者键不合法（说明里只有键名）。
    """
    if not roots.config_dir.is_dir():
        raise PixelgateError(
            ErrorCategory.CONFIG_INVALID,
            detail=f"本机配置目录 {roots.config_dir} 不存在，{INIT_HINT}",
        )
    path = roots.config_dir / CONFIG_FILENAME
    try:
        raw = path.read_bytes()
    except FileNotFoundError:
        raise PixelgateError(
            ErrorCategory.CONFIG_INVALID, detail=f"{path} 不存在，{INIT_HINT}"
        ) from None
    except OSError as err:
        raise PixelgateError(
            ErrorCategory.CONFIG_INVALID, detail=f"{path} 无法读取"
        ) from err
    try:
        data = tomllib.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, tomllib.TOMLDecodeError):
        # 不接原异常：解析错误的文本可能引出配置的取值。
        raise PixelgateError(
            ErrorCategory.CONFIG_INVALID, detail=f"{path} 无法解析为 TOML"
        ) from None
    try:
        return Config.model_validate(data)
    except ValidationError as err:
        # 不接原异常：pydantic 的错误文本带着输入的取值。
        raise PixelgateError(
            ErrorCategory.CONFIG_INVALID, detail=_key_names(err)
        ) from None


def template_text() -> str:
    """包里配置模板的全文，是配置唯一的样例。"""
    return (
        resources.files(APP_NAME)
        .joinpath("templates", CONFIG_FILENAME)
        .read_text(encoding="utf-8")
    )


def check_roots(roots: Roots) -> None:
    """核对数据根已经初始化并且格式版本相符，判据见 `library.check_data_root`。

    异常
    ----------
    PixelgateError
        `config_invalid`：数据根不存在，说明里提到 `pixelgate init`；
        `library_error`：数据根的格式不符，或者缺少 `format` 文件。
    """
    check_data_root(roots.data_dir)


def init_roots(roots: Roots) -> list[Path]:
    """建立本机配置目录与数据根，写出配置模板与格式版本。

    先核对数据根：它已经存在而格式不符、或者非空而没有 `format` 文件时报错，此时不写入
    任何文件与目录。已有的配置与 `format` 文件不覆盖。状态目录不在这里建立。

    参数
    ----------
    roots : Roots
        三个根。

    返回
    ----------
    list[Path]
        这一次新建的目录与文件，按建立的先后排列；什么都没有新建时为空表。

    异常
    ----------
    PixelgateError
        `library_error`：数据根不可用，或者建立目录、写文件失败。
    """
    if roots.data_dir.exists():
        check_format(roots.data_dir)
    created = ensure_dir(roots.config_dir)
    config_path = roots.config_dir / CONFIG_FILENAME
    if write_new(config_path, template_text().encode("utf-8")):
        created.append(config_path)
    created += ensure_dir(roots.data_dir)
    format_path = roots.data_dir / FORMAT_FILENAME
    if write_new(format_path, f"{FORMAT_VERSION}\n".encode()):
        created.append(format_path)
    return created
