# 出图工具箱的重新设计：执行计划

- 日期：2026-11-28。
- 目标：把 pixelgate 重写为由库、命令行与 MCP 服务三层组成的出图工具箱，成批、并行、可后台，带用量的提示与授权、完整的记录与看图的入口。
- 方法概述：旧的四个模块与它们的测试整体退场，按设计的模块划分重新建立；每个模块连同它的测试一批完成，测试先于实现写出并先看着它失败；最后重写文档、指令层与调研档案。
- Spec：`docs/specs/2026-11-28-toolbox-redesign-design.md`，条款文本以设计文档为准。设计、本计划与两份调研档案在批次 1 进入仓库，此后各批都能读到。
- 范围外：按量付费的 API 路线与型号的选择；界面插件；通用的修图与排版；依赖的增减与 `uv.lock`；版本号的修改与 tag（发版另行进行）。
- 分支：`feat-toolbox-redesign`。
- 批次：7。

## Global Constraints

- 不增减运行时依赖，`uv.lock` 不动；请求经现有的 `openai` 客户端发出，配置与批次文件用标准库的 `tomllib` 读取（本 plan 的范围外）。
- 除输入图之外，请求只带型号名、提示词与透明背景三个字段；一批用同一个客户端，并行的线程里不改写进程的环境（设计 §6.3、§11）。
- 请求发出之前的失败与上游明确返回的错误记 `failed`，发出之后结果不明的失败记 `unknown`，任何异常下记录都换成终态（设计 §5.2）。
- 提示的百分点 50、80、100 与大额的份额十分之一是代码里的常量，不做成配置；授权的检查在提交时与每个请求发出之前各一处（设计 §7）。
- 安全边界里的数值照设计 §6.3 与 §11：输入图 32 MiB、边长 8192、总像素 16777216，响应体 64 MiB，helper 5 秒超时、输出恰为一行 64 位小写十六进制，提示词 32000 个字符。
- `docs/decisions.md` 与 `docs/iteration.md` 不在分支上改，合并之后在主分支上改写（本 plan 的“合并之后在主分支上做的”一节）。
- `started` 的记录先于请求写盘，状态只允许从 `started` 换出，请求发出之后的失败记 `unknown`（设计 §5.2）。
- 三种失败的重发规则照设计 §6.4，网关的拉起一批之内至多一次。
- 安全边界的各条照设计 §11：只连配置里的回环地址与两个图像端点；client key 不进入日志、记录、结果与异常的文本；目录 0700、文件 0600；不覆盖已有的文件。
- 三个根的查找次序与环境变量照设计 §4；根在用到时解析，不在导入时固定；本机配置目录与数据根只由 `pixelgate init` 建立。
- 配置的键照设计 §4 的表，未知的键与缺少的必需键报错，配置不设格式版本。
- 数据根的格式版本是整数 2，不符或者缺少 `format` 文件而目录非空时拒绝读写（设计 §5.4）。
- 兼容影响（设计 §14）：旧的 `config.json` 不读取，不写兼容的分支；旧的生成库不迁移，新的版本遇到它时拒绝并写明处理的办法；MCP 的入口改为 `pixelgate serve`；旧的两个工具名不保留。
- 错误类别的清单照设计 §12；`ErrorCategory` 是它在代码里唯一的定义点。
- 测试全部离线，三个根在被测的包第一次导入之前指到临时目录，重发的间隔与等待的周期经参数注入（设计 §13）。
- 每批一个提交；每个提交上 `ruff check .`、`ruff format --check .`、`basedpyright --pythonpath .venv/bin/python` 与 `uv run --locked pytest -q` 都通过（本 plan 的批次依赖图）。
- 注释、docstring 与面向使用者的字符串使用中文；docstring 用 NumPy 风格的中文节标题（仓库既有的写法）。

## 文件结构

| 文件 | 动作 | 职责与改法 | 消费者 |
| --- | --- | --- | --- |
| `src/pixelgate/schemas.py`、`client.py`、`artifacts.py` | 删除 | 旧的模型、调用流程与产物落盘，整体退场 | 旧的四个测试文件，一并删除 |
| `tests/test_schemas.py`、`test_client.py`、`test_artifacts.py`、`test_server.py` | 删除 | 随旧模块退场；`test_server.py` 在批次 5 重新建立 | 无 |
| `config.example.json` | 删除 | 样例改为包里的模板 | README |
| `src/pixelgate/errors.py` | 新建 | 错误类别与业务异常 | 其余全部模块 |
| `src/pixelgate/config.py` | 新建 | 根的解析、配置的读取与校验、初始化 | `gateway.py`、`quota.py`、`batch.py`、`server.py`、`cli.py`，`tests/conftest.py` |
| `src/pixelgate/templates/config.toml` | 新建 | 配置的模板，带每个键的注释 | `config.py`，`tests/test_config.py` |
| `src/pixelgate/gateway.py` | 新建 | 凭据 helper、传输守卫、两种请求、响应与额度响应头的解析、网关的拉起 | `batch.py`，`tests/fake_gateway.py` |
| `src/pixelgate/imaging.py` | 新建 | 解码验真、参考图缩小、总览图、视图、透明统计、导出转码 | `library.py`、`batch.py`、`server.py`、`cli.py` |
| `src/pixelgate/library.py` | 新建 | 数据模型，生成库的读写、标记、谱系、清理、预设、格式版本与锁 | `quota.py`、`batch.py`、`server.py`、`cli.py` |
| `src/pixelgate/quota.py` | 新建 | 读数、提示、估算、授权 | `batch.py`、`server.py`、`cli.py` |
| `src/pixelgate/batch.py` | 新建 | 提示词合成、批次的执行、结果的文本 | `server.py`、`cli.py` |
| `src/pixelgate/server.py` | 重写 | MCP 服务的六个工具、说明与指南 | `cli.py` 的 `serve` |
| `src/pixelgate/guide/*.md` | 新建 | 指南，一个主题一个文件 | `server.py`、`cli.py`，`tests/test_server.py` |
| `src/pixelgate/cli.py` | 新建 | 命令行入口 | `pyproject.toml` 的 `[project.scripts]` |
| `tests/conftest.py` | 重写 | 根的隔离，假网关、helper 与配置的夹具 | 全部测试 |
| `tests/fake_gateway.py` | 新建 | 监听回环地址的假网关 | `tests/conftest.py` |
| `tests/test_config.py`、`test_gateway.py`、`test_imaging.py`、`test_library.py`、`test_quota.py`、`test_batch.py`、`test_server.py`、`test_cli.py` | 新建或重写 | 每个模块一个测试文件 | 无 |
| `pyproject.toml` | 修改 | 入口改为 `pixelgate.cli:main`，说明文字改写 | 构建与测试 |
| `ruff.toml` | 新建 | 仓库自带的检查与格式配置 | 检查命令 |
| `README.md`、`AGENTS.md`、`docs/architecture.md` | 重写 | 按新的设计陈述现状 | 使用者与维护者 |
| `docs/specs/2026-11-28-toolbox-redesign-design.md`、`docs/plans/2026-11-28-toolbox-redesign.md` | 新建（批次 1） | 设计与本计划 | 各批的任务；`docs/decisions.md` 的入口 |
| `docs/surveys/subscription-image-route.md`、`docs/surveys/gateway-image-forwarding.md` | 新建（批次 1） | 订阅路线图像接口的实测规则；网关对图像请求的转发 | `AGENTS.md` 的登记表，设计 §2，指南 |

## 批次依赖图

| 批次 | 内容 | 依赖 | 改动面 | 可并行性 |
| --- | --- | --- | --- | --- |
| 1 | 设计、计划与调研档案进入仓库；旧模块退场；错误、配置、模板、最小的命令行、测试的根隔离、检查配置 | 无 | `docs/specs/`、`docs/plans/`、`docs/surveys/`；删除旧文件；`errors.py`、`config.py`、`templates/`、`cli.py`、`server.py`（暂时清空为占位的模块）、`tests/conftest.py`、`tests/test_config.py`、`tests/test_cli.py`、`pyproject.toml`、`ruff.toml` | 串行 |
| 2 | 网关与假网关 | 1 | `gateway.py`、`tests/fake_gateway.py`、`tests/conftest.py`、`tests/test_gateway.py` | 与批次 3 的改动面只在 `tests/conftest.py` 相交，串行 |
| 3 | 图像处理与生成库 | 1 | `imaging.py`、`library.py`、`tests/test_imaging.py`、`tests/test_library.py`、`tests/conftest.py` | 串行 |
| 4 | 用量与批次的执行 | 2、3 | `quota.py`、`batch.py`、`tests/test_quota.py`、`tests/test_batch.py` | 串行 |
| 5 | MCP 服务与指南 | 4 | `server.py`、`guide/`、`tests/test_server.py` | 串行 |
| 6 | 完整的命令行 | 4、5 | `cli.py`、`tests/test_cli.py` | 串行 |
| 7 | 说明现状的文档与指令层 | 5、6 | `README.md`、`AGENTS.md`、`docs/architecture.md` | 串行 |

批次 1 先把设计、本计划与两份调研档案放进仓库，把旧的模块与测试整体删去，同时立起错误、配置与一个只有 `init` 与 `check` 的命令行，使入口从第一批起就指向新的代码，此后每一批的提交都能通过全部检查，各批的任务引用的设计与档案也都在仓库里。批次 6 的 `guide` 与 `serve` 两个子命令用到批次 5 的产出，所以排在批次 5 之后。批次 2 与批次 3 互不依赖，各自可以独立验证与回滚。批次 4 把请求、记录与用量接成一条完整的出图流程，是最需要单独回滚的一批。批次 5 与批次 6 是同一个核心之上的两个入口。批次 7 只改文字，放在最后，使文档描述的是已经验证过的实现。

## 任务

### 批次 1

- [ ] **T1.0 设计、计划与调研档案**：Create `docs/specs/2026-11-28-toolbox-redesign-design.md`、`docs/plans/2026-11-28-toolbox-redesign.md`、`docs/surveys/subscription-image-route.md` 与 `docs/surveys/gateway-image-forwarding.md`。前一份档案写订阅路线的图像接口实测到的规则、额度的窗口、官方文字与实测不一致之处，以及官方资料里各型号的定位；后一份写网关对图像请求的校验、改写、重发与响应头的转发。两份都只陈述事实，带核对的日期与出处，不写账户与本机的信息。
  验证：两份档案各以一级标题开头，每一节有核对的日期；人工核对一项：每条读数都能在实测的结果表或点名的源码位置里找到。
- [ ] **T1.1 旧模块退场与检查配置**：Delete `src/pixelgate/schemas.py`、`client.py`、`artifacts.py`、`tests/test_schemas.py`、`test_client.py`、`test_artifacts.py`、`test_server.py`、`config.example.json`；Modify `src/pixelgate/server.py`，只留模块的 docstring；Modify `pyproject.toml`，`[project.scripts]` 改为 `pixelgate = "pixelgate.cli:main"`，`description` 改为“经本机回环网关调用订阅图像后端的出图工具箱”；Create `ruff.toml`，内容由维护者提供的检查标准逐键抄出，另写 `src = ["src", "tests"]` 与 `[lint.isort] known-first-party = ["pixelgate"]`。
  验证：`ruff check .` 与 `ruff format --check .` 为零。
- [ ] **T1.2 错误类别与业务异常**：Create `src/pixelgate/errors.py`，类别照设计 §12。
  Interfaces：Produces=`class ErrorCategory(StrEnum)`；`class PixelgateError(Exception)`，构造为 `PixelgateError(category: ErrorCategory, *, detail: str | None = None, http_status: int | None = None)`，属性 `category`、`http_status`、`message_safe`；`message_safe` 由类别的固定中文说明加可选的 `detail` 组成。
  验证：并入 T1.3 的测试；`tests/test_config.py::test_every_category_has_message` 断言每个类别都有固定的说明。
- [ ] **T1.3 根、配置与初始化**：Create `src/pixelgate/config.py`、`src/pixelgate/templates/config.toml`、`tests/test_config.py`；整份重写 `tests/conftest.py`（旧的内容导入已经删去的模块），在导入 `pixelgate` 之前把三个环境变量指到一个临时目录。键、缺省值与查找次序照设计 §4。
  Interfaces：Consumes=T1.2 的 `PixelgateError`。Produces=`@dataclass(frozen=True, slots=True) class Roots`，字段 `config_dir: Path`、`data_dir: Path`、`state_dir: Path`；`resolve_roots(*, config_dir: Path | None = None, data_dir: Path | None = None, state_dir: Path | None = None) -> Roots`；`class Config(BaseModel)`，字段照设计 §4 的键名，另有属性 `port: int`；`load_config(roots: Roots) -> Config`；`init_roots(roots: Roots) -> list[Path]`，返回新建的路径，已有的配置不覆盖；常量 `FORMAT_VERSION = 2` 定义在 `library.py`，批次 3 之前 `init_roots` 写 `format` 文件时用本模块的私有常量，批次 3 改为引用 `library.FORMAT_VERSION`。
  验证：`uv run --locked pytest -q tests/test_config.py` 通过，其中有：模板能被解析并覆盖 `Config` 的全部键；未知的键、缺少必需的键报 `config_invalid` 且说明里只有键名；`base_url` 的非回环地址、缺端口与 80 端口被拒绝；环境变量覆盖缺省位置，`XDG_*` 的相对路径不被采用；根缺失时报错并提到 `pixelgate init`；数据根非空而没有 `format` 时 `init_roots` 报 `library_error` 且不写入任何文件；helper 的路径不是可执行文件时报错；三个根都不在 home 之下。
- [ ] **T1.4 最小的命令行**：Create `src/pixelgate/cli.py` 与 `tests/test_cli.py`，子命令只有 `init` 与 `check`；三个根的选项 `--config-dir`、`--data-dir`、`--state-dir` 写在子命令之后，每个子命令都认。
  Interfaces：Consumes=T1.3 的 `resolve_roots`、`load_config`、`init_roots`。Produces=`main(argv: list[str] | None = None) -> int`；退出码照设计 §10。
  验证：`uv run --locked pytest -q tests/test_cli.py` 通过：`init` 建立目录与模板、权限 0700 与 0600、第二次运行不覆盖；`check` 在配置合法时打印 ok 并返回 0，不合法时返回 2。全部检查与全部测试通过之后提交。

### 批次 2

- [ ] **T2.1 假网关**：Create `tests/fake_gateway.py`；Modify `tests/conftest.py`，加假网关、凭据 helper 替身与合法配置三个夹具。假网关在回环地址的临时端口上提供 `/v1/images/generations` 与 `/v1/images/edits`，按用例返回 PNG、错误的状态码、延迟、截断的响应与 `X-Codex-*` 响应头，并记下每个请求的路径、请求体的字段名与 `Authorization` 头是否存在。
  Interfaces：Produces=夹具 `fake_gateway`（属性 `port`、`requests`，方法 `queue(response)`）、`key_helper`（返回替身的路径）、`config`（返回 `Config`）。
  验证：并入 T2.2。
- [ ] **T2.2 网关模块**：Create `src/pixelgate/gateway.py` 与 `tests/test_gateway.py`。传输守卫、环境变量的摘除、helper 的调用契约与响应体的字节上限沿用设计 §11；请求照设计 §6.3。
  Interfaces：Consumes=`Config`、`PixelgateError`、T2.1 的夹具。Produces=`@dataclass(frozen=True, slots=True) class QuotaReading`，字段 `used_percent: int`、`window_minutes: int`、`reset_at: int`（秒级时间戳）、`active_limit: str | None`、`has_credits: bool | None`、`credits_balance: str | None`（响应头的原文，空串记 None）、`observed_at: str`；`class InputImage`，字段 `name: str`、`data: bytes`、`mime: str`；`class ImageResult`，字段 `data: bytes`、`upstream_size: str | None`、`upstream_quality: str | None`、`background: str | None`、`input_tokens: int | None`、`output_tokens: int | None`、`request_id: str | None`、`quota: QuotaReading | None`；`class Gateway`，构造为 `Gateway(config: Config, *, timeout: float = 600.0)`，方法 `send(self, *, prompt: str, transparent: bool, images: Sequence[InputImage]) -> ImageResult`（只发一次，失败抛 `PixelgateError`）与 `start(self) -> bool`（运行 `gateway_start_command`，没有配置时返回 False）；`read_client_key(config: Config) -> str`；`parse_quota(headers: Mapping[str, str]) -> QuotaReading | None`。
  验证：`uv run --locked pytest -q tests/test_gateway.py` 通过，其中有：生成请求的请求体只有 `model`、`prompt`，要求透明时多一个 `background`；修改请求除输入图之外只有这三个字段，父图在第一张；别的主机、端口与路径在建立连接之前被拒绝为 `target_denied`；代理与 `OPENAI_*` 环境变量不起作用，同一个 `Gateway` 被八个线程同时调用 `send` 时仍然如此，并且 `send` 期间进程的环境没有被改写；helper 的输出不是合法文本时记 `auth_helper_failed`；client key 不出现在 `ImageResult` 的任何字段里；连不上记 `gateway_unreachable`，读响应时中断记 `upstream_interrupted`，超时记 `timeout`，状态码错误记 `upstream_error` 并带状态码，没有图片记 `upstream_no_image`，超出字节上限记 `response_too_large`；响应头解析成 `QuotaReading`，没有响应头时为 None；client key 不出现在日志与异常的文本里；helper 输出的形态不对记 `auth_helper_failed`。全部检查与全部测试通过之后提交。

### 批次 3

- [ ] **T3.1 图像处理**：Create `src/pixelgate/imaging.py` 与 `tests/test_imaging.py`。像素上限、解压炸弹的处理与受支持的格式照设计 §6.3 与 §11；视图照设计 §8。测试用的图片都由代码构造。
  Interfaces：Consumes=`PixelgateError`。Produces=`class Decoded`，字段 `format: str`、`width: int`、`height: int`、`mode: str`；`decode(data: bytes, *, bad: ErrorCategory, oversize: ErrorCategory) -> Decoded`；`prepare_input(data: bytes) -> tuple[bytes, Decoded]`，长边超过 2048 时返回缩小之后的 PNG；`class AlphaStats`，字段 `transparent: float`、`opaque: float`、`partial: float`；`alpha_stats(data: bytes) -> AlphaStats | None`；`render_view(data: bytes, *, max_edge: int | None = None, crop: tuple[float, float, float, float] | None = None, background: str | None = None) -> bytes`；`class SheetTile`，字段 `label: str`、`caption: str | None`、`data: bytes | None`；`make_sheet(tiles: Sequence[SheetTile], *, title: str | None, font_path: Path | None) -> bytes`；`convert_for_export(data: bytes, *, fmt: Literal["png", "jpeg", "webp"], max_edge: int | None) -> bytes`；`strip_metadata(data: bytes) -> bytes`，返回只含像素与解码必需数据块的 PNG。
  验证：`uv run --locked pytest -q tests/test_imaging.py` 通过：超出像素上限的图不解码；不受支持的格式被拒绝；缩小只在长边超过 2048 时发生；透明统计三项之和为 1，alpha 不低于 250 计入接近不透明；裁剪保持原始的分辨率；合成之后没有透明通道；总览图的格数与输入相符，失败的格与透明的格都能生成；导出的三种格式都能被重新解码；`strip_metadata` 的输出不含文本块与其余的附加块，带透明通道的图与不带的图像素都与输入逐一相同。
- [ ] **T3.2 生成库**：Create `src/pixelgate/library.py` 与 `tests/test_library.py`；Modify `src/pixelgate/config.py`，`init_roots` 改为引用 `library.FORMAT_VERSION`。布局、记录、生命周期、格式版本与锁照设计 §5；一批任务的各项与上限照设计 §6.1。
  Interfaces：Consumes=`PixelgateError`、`imaging.decode`。Produces=常量 `FORMAT_VERSION = 2`；pydantic 模型 `TaskSpec`、`BatchRequest`（字段照设计 §6.1 的两层各项）、`Preset`（`name`、`style`、`references`、`aspect`）、`ImageRecord`（各项照设计 §5.2，其中 `state: Literal["started", "completed", "failed", "unknown"]`，`mark: Literal["candidate", "selected", "rejected"]`）、`BatchRecord`（`id`、`request: BatchRequest`、`created_at`、`images: list[str]`、`finished_at: str | None`）；`class Library`，构造为 `Library(data_dir: Path)`，方法 `create_batch(request: BatchRequest) -> BatchRecord`、`start_image(batch_id: str, record: ImageRecord) -> None`、`finish_image(record: ImageRecord, data: bytes | None) -> None`、`store_input(data: bytes, suffix: str) -> str`、`resolve_ref(ref: str) -> tuple[bytes, str]`、`load_image(image_id: str) -> ImageRecord`、`image_bytes(image_id: str) -> bytes`、`load_batch(batch_id: str) -> BatchRecord`、`iter_images() -> Iterator[ImageRecord]`、`set_mark(image_id: str, mark: str, note: str | None) -> ImageRecord`、`add_note(image_id: str, text: str) -> ImageRecord`、`add_export(image_id: str, dest: Path, sha256: str) -> ImageRecord`、`find_by_sha(sha256: str) -> ImageRecord | None`、`write_sheet(batch_id: str, data: bytes) -> Path`、`request_cancel(batch_id: str) -> None`、`cancel_requested(batch_id: str) -> bool`、`plan_clean(*, older_than_days: int = 60, failed_older_than_days: int = 7) -> CleanPlan`、`apply_clean(plan: CleanPlan) -> None`、`disk_usage() -> dict[str, int]`、`save_preset(preset: Preset) -> None`、`load_preset(name: str) -> Preset`、`list_presets() -> list[str]`、`remove_preset(name: str) -> None`；函数 `life_state(record: ImageRecord) -> Literal["failed", "exported", "selected", "rejected", "candidate"]`。
  验证：`uv run --locked pytest -q tests/test_library.py` 通过：`started` 的记录写盘之后才能写图片；`finish_image` 只接受从 `started` 换出，重复换出被拒绝；写图片与输入图不覆盖已有的文件；相同内容的输入图只存一份；图号与文件路径两种引用都能解析，不存在时报 `not_found` 或 `input_missing`，文件不可读时报 `input_missing` 而不抛出别的异常；标记、备注与导出的去处写进记录；五种生命周期状态的推导；清理的预演不删除任何文件，执行之后选中与已导出的图、它们的父图与参考图都在，早于期限的候选被删除；格式版本不符、缺少 `format` 而目录非空时拒绝读写并报 `library_error`；预设的保存、读取、列出与删除；目录 0700、文件 0600；任务数与输入图数超过上限时报 `request_invalid`。全部检查与全部测试通过之后提交。

### 批次 4

- [ ] **T4.1 用量**：Create `src/pixelgate/quota.py` 与 `tests/test_quota.py`。读数、估算、提示与授权照设计 §7。时钟经参数注入。
  Interfaces：Consumes=`Config`、`Library`、`QuotaReading`、`PixelgateError`。Produces=`class UsageSnapshot`，字段 `used_percent: float | None`、`estimated: bool`、`reset_at: int | None`、`images_in_window: int`、`tokens_in_window: int`；`class Grant`，字段 `kind: Literal["large", "credits"]`、`images: int`、`reason: str`、`expires_at: int`；`class Quota`，构造为 `Quota(state_dir: Path, config: Config, library: Library, *, now: Callable[[], float] = time.time)`，方法 `observe(reading: QuotaReading | None) -> None`、`take_notices() -> list[str]`、`check_submission(images: int) -> None`（提交时的检查，不满足时抛 `approval_required`，说明里写明原因、估算与判断是否出自估算）、`check_request() -> bool`（每个请求发出之前的检查，返回这个请求是否在 credits 的授权之下发出；已用达到 100 而没有有效的 credits 授权时抛 `approval_required`）、`consume(kind: Literal["large", "credits"], images: int = 1) -> None`、`grant(kind: Literal["large", "credits"], images: int, reason: str) -> Grant`、`snapshot() -> UsageSnapshot`。常量 `NOTIFY_PERCENTS = (50, 80, 100)` 与 `LARGE_BATCH_FRACTION = 0.1` 定义在本模块。
  验证：`uv run --locked pytest -q tests/test_quota.py` 通过：越过 50、80、100 各提示一次，同一个窗口里不重复，窗口重置之后重新提示；两个 `Quota` 实例共用一个状态目录时不重复提示；没有读数时按最近 24 小时的记录估算并标明是估算；校准值随两次读数更新；超过十分之一的提交没有授权时被拒绝，有大额授权时通过并核销，授权过期之后被拒绝；已用 95 而这一批预计 9 时没有 credits 授权被拒绝；`check_request` 在已用达到 100 时没有授权抛出、有授权时返回真并按张核销，张数用完之后抛出；授权在窗口重置时失效；限额名变化、或者余额的响应头有值并且变小时，`take_notices` 给出 credits 正在被扣的提示。
- [ ] **T4.2 批次的执行**：Create `src/pixelgate/batch.py` 与 `tests/test_batch.py`。提示词的合成照设计 §6.2，重发照 §6.4，并行、后台与取消照 §6.5。等待与重发的间隔经参数注入。
  Interfaces：Consumes=`Gateway`、`InputImage`、`ImageResult`、`Library` 与它的模型、`Quota`、`imaging.prepare_input`、`imaging.alpha_stats`、`imaging.make_sheet`。Produces=`class PromptParts`，字段 `style: str | None`、`task: str`、`aspect: str | None`、`transparent: str | None`、`full: str`；`compose_prompt(*, style: str | None, prompt: str, aspect: str | None, transparent: bool) -> PromptParts`；`class Runner`，构造为 `Runner(config: Config, library: Library, quota: Quota, *, gateway: Gateway | None = None, sleep: Callable[[float], None] = time.sleep)`，方法 `submit(request: BatchRequest, *, wait: bool = True) -> BatchRecord`、`collect(batch_id: str, *, wait: bool = True) -> BatchRecord`、`shutdown() -> None`；`describe_batch(batch: BatchRecord, images: Sequence[ImageRecord], notices: Sequence[str]) -> str`。
  验证：`uv run --locked pytest -q tests/test_batch.py` 通过：合成的次序是风格段、任务、画幅句、透明句；画幅之比超出 1:3 到 3:1 时报 `request_invalid`，没有画幅时不加画幅句；预设给出缺省，任务的项覆盖批的项；候选数展开为独立的请求；在途的请求数不超过 `max_parallel`；连不上时运行一次拉起命令再重发，一批之内拉起至多一次；结果未知时重发一次，两次未知记 `unknown`；上游明确的错误不重发；记录在请求发出之前是 `started`；请求返回之后注入的意外异常与写盘失败都把记录换成 `unknown`，请求发出之前注入的异常换成 `failed`，没有记录停在 `started`；一张图失败不影响其余的图；不等待时立即返回，`collect` 等到完成；取消之后未发出的任务记 `cancelled`；一批出完写出总览图并运行 `open_command`，命令失败不影响结果；提交之前调用 `check_submission`，每个请求发出之前调用 `check_request`，它抛出时其余没有发出的任务记 `approval_required`；每次响应的读数交给 `observe`；结果的文本带上提示，并写明这一批有几张图在 credits 的授权之下发出；一批只构造一个 `Gateway`，client key 只取一次；假网关返回带文本块的 PNG 时，缺省的配置下库里的文件与它逐字节相同，配置的 `strip_metadata` 为真时库里的文件不含文本块而像素相同。全部检查与全部测试通过之后提交。

### 批次 5

- [ ] **T5.1 指南**：Create `src/pixelgate/guide/` 下的七个主题文件，文件名是 `prompting.md`、`aspect-and-transparency.md`、`sets-and-style.md`、`redraw.md`、`text-in-image.md`、`editing.md`、`limits.md`，主题照设计 §9。讲接口行为的句子只写订阅路线上实测成立的，依据是 `docs/surveys/subscription-image-route.md`；提示词怎样写、成套的图怎样统一风格这类经验性的做法可以收入，写明是经验。
  验证：`tests/test_server.py::test_guide_topics` 断言七个主题都能读出、每个文件以一级标题开头；人工核对一项：讲接口行为的每一句都能在调研档案里找到依据。
- [ ] **T5.2 MCP 服务**：Modify `src/pixelgate/server.py`；Create `tests/test_server.py`。工具、入参与结果照设计 §9；阻塞的调用放在工作线程里，事件循环留给协议。
  Interfaces：Consumes=`Runner`、`describe_batch`、`Library`、`Quota`、`imaging.render_view`、`imaging.make_sheet`、`BatchRequest`。Produces=`build_server(roots: Roots) -> Server`；`run(roots: Roots) -> None`；常量 `TOOL_NAMES = ("generate", "collect", "view", "mark", "authorize", "guide")`。
  验证：`uv run --locked pytest -q tests/test_server.py` 通过：工具清单恰为六个；只有 `authorize` 的定义带每次需要真人确认的声明；`generate` 的入参模式与 `BatchRequest` 同源，另有 `wait`；六个工具的入参模式顶层都是 `type` 为 `object` 的模式，其中的引用都能在模式自身里解析；结果只有文本块与至多一张图片，不带结构化的结果；`generate` 等待时结果里有总览图；`view` 的四种视图各返回一张图片；`mark` 改动记录；`authorize` 之后被拒绝的提交可以通过；未知的工具名与不合法的入参返回错误而不抛出；没有预料到的异常返回 `internal_error`，文本里没有异常的原文；服务的说明不超过 4096 个字符。全部检查与全部测试通过之后提交。

### 批次 6

- [ ] **T6.1 完整的命令行**：Modify `src/pixelgate/cli.py` 与 `tests/test_cli.py`，补齐设计 §10 的全部命令。`run` 读 TOML 或 JSON 的批次文件，总是等到这一批出完才退出；`export` 只把图片写到目标，并把导出的去处记进生成库里这张图的记录；`authorize` 在标准输入不是终端时返回 2，是终端时要求键入确认。
  Interfaces：Consumes=批次 1 至 5 产出的全部公共接口。Produces=`main(argv: list[str] | None = None) -> int` 的全部子命令。
  验证：`uv run --locked pytest -q tests/test_cli.py` 通过，每个子命令在进程之内调用：`run` 出完一批并打印批次号与每张图一行；`status`、`list`、`show`、`usage`、`source` 的 `--json` 输出能被解析；`source` 对导出的文件与原图都能反查；`export` 写出文件并记下去处，目标目录里只多出图片一个文件，目标已经存在时返回 1 且不改动它，转成 JPEG 与缩小长边生效；`mark` 与 `note` 改动记录；`preset save` 之后 `run` 能用这个预设；`clean` 不带执行的选项时不删除任何文件；`cancel` 放下取消的记号；`authorize` 在替身的终端输入确认之后写出授权，标准输入不是终端时返回 2；`guide` 打印主题；`serve` 的解析到达 `server.run`；用法错误返回 2。全部检查与全部测试通过之后提交。

### 批次 7

- [ ] **T7.1 说明现状的文档**：Modify `README.md` 与 `docs/architecture.md`。README 面向使用者，写这是什么、当前处于 0.x 不承诺兼容、安装、初始化与配置（其中写明 `model` 必须是网关里只归属订阅凭据的名字与核对的办法）、在 MCP 宿主里登记、一批任务的写法、命令一览、输出的文件、错误类别与安全边界。architecture 写项目定位、核心设计原则、技术栈、模块分工、数据根的布局与出站的约束，并写明下列实现要点的理由：网关地址不接受 80 端口；客户端不读环境里的代理与 `OPENAI_*` 变量，并行之下不改写进程的环境；图片完整解码、解压炸弹的告警按错误处理；一切写入都是排他创建；直接的运行时依赖固定版本，升级 `openai` 时要复核请求的字段没有被客户端添加。
  验证：`grep -n 'generate_image\|edit_image\|config.json\|requiresUserInteraction=true\|output_dir' README.md docs/architecture.md` 没有命中旧的接口；README 里的命令与 `pixelgate --help` 的子命令一致；人工核对一项：README 的错误类别表与 `ErrorCategory` 逐项相同。
- [ ] **T7.2 指令层**：Modify `AGENTS.md`。“开始之前先读”里加调研档案的登记表，README 的节号随新的 README 改；“只能用指定命令修改的内容”一表改为本机配置（只经 `pixelgate init` 建立，由使用者维护）、数据根（只经工具的命令写入，清理只经 `pixelgate clean`）与项目环境三行；写定向与全量两条测试命令与各自的时间预算、列出全部测试身份的命令；“怎样调用项目的命令”改为新的子命令；写“本机配置与数据在哪里”与“查引用时检索哪些目录”两项；同步对照表按新的模块改写；“哪些问题算严重”按新的接口改写；检查与格式化改为用仓库自带的 `ruff.toml`。
  验证：`AGENTS.md` 里的每条命令都在仓库根目录运行通过；登记表里的标题集合与 `docs/surveys/` 下各份档案的一级标题集合相等；`grep -n 'check-config\|output_dir\|config.json' AGENTS.md` 没有命中。全部检查与全部测试通过之后提交。

## 合并之后在主分支上做的

`docs/iteration.md` 按新的现状改写：当前状态，已知问题，路线图；路线图里有界面插件的实验与由网关一侧提供查询额度的命令两条，各写结果、完成的判据与待定的事。`docs/decisions.md` 追加一条新的决定，写明重新设计的选择与理由、它取代此前的全部设计决定，并写出 spec 与 plan 的文件名；旧条目是否删去另行决定。
