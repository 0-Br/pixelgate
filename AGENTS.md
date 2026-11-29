# pixelgate

pixelgate 是一个出图工具箱，由 Python 库、命令行与 MCP 服务三层组成，经本机回环网关调用订阅的图像后端。pixelgate 是一个 uv 项目，开发使用 Python 3.14，语法以 3.12 为准。本文件只记录本项目特有的信息：README 写给使用者阅读，本文件写给在本仓库做开发的 agent 阅读。

## 开始之前先读

- `docs/architecture.md`：开工之前通读。其中“改动时要守住的约束”一节列出不能放松的设计前提。
- `docs/iteration.md`：只读“当前状态”一节。
- `README.md` 第 3 节到第 11 节：配置、命令、MCP 工具、批次的写法、生成库、用量与错误类别，这是 pixelgate 的对外接口，改动之前先了解现状。
- `docs/decisions.md`：不通读，按关键词检索之后阅读命中的条目。

项目的调研档案：

| 标题 | 何时查 |
| --- | --- |
| 订阅路线的图像接口 | 增减发给上游的请求字段之前；改动提示词的合成、画幅或透明背景的处理之前；改写 `guide/` 下的指南或服务的说明里讲接口行为的句子之前；改动用量的估算、校准值或额度响应头的解析之前；改动去掉元数据或导出转码的行为之前；出图的尺寸、档位或格式与预期不符时；评估改经 Codex 客户端自带的图像工具或现成的客户端出图之前 |
| 网关对图像请求的转发 | 改动 `gateway.py` 里的端点、超时、重发或响应头的读取之前；读不到额度的响应头时；网关升级之后核对转发的行为时；改动配置里 `model` 的含义或缺省值之前 |

## 怎样运行与验证

环境按锁文件同步：`uv sync --locked --group dev`。运行与测试一律带 `--locked`。

| 项 | 取值 |
| --- | --- |
| 怎样运行测试 | 定向：`uv run --locked python -m pytest tests/test_<模块>.py`（5 秒之内）；全量：`uv run --locked python -m pytest`（30 秒之内）；列出全部测试：`uv run --locked python -m pytest --collect-only -q` |
| 怎样调用项目的命令 | `uv run --locked pixelgate <子命令>`，子命令见 `uv run --locked pixelgate --help`。在仓库里试运行时，先将 `PIXELGATE_CONFIG_DIR`、`PIXELGATE_DATA_DIR`、`PIXELGATE_STATE_DIR` 三个环境变量指到临时目录，不读写真实的配置与生成库 |
| 开始之前要读的文档 | 见上方“开始之前先读”一节 |
| 改了什么要同步改什么 | 见下方“改了什么要同步改什么”一节 |
| 决策与状态记在哪里 | 决策记在 `docs/decisions.md`；当前状态、已知问题与路线图记在 `docs/iteration.md` |
| 改了哪些目录就运行哪些测试 | 全量只需几秒，任何改动都运行全量；定向的命令只在反复调试一个模块时使用。类型检查每次都对整个项目运行 |
| 怎样检查与格式化 | `ruff check .` 与 `ruff format --check .`，规则集在仓库的 `ruff.toml`；`basedpyright --pythonpath .venv/bin/python`，standard 档，配置在 `pyproject.toml`。三条都以零问题为准。ruff 与 basedpyright 不在项目环境里，使用 PATH 上的命令 |
| 查引用时检索哪些目录 | `src/pixelgate/`（包括 `guide/` 与 `templates/`）、`tests/`、`docs/`、`README.md` 与本文件；扩展名 `.py`、`.md`、`.toml` |
| 本机配置与数据在哪里 | 本机配置目录 `~/.config/pixelgate/`，其中的 `config.toml` 由使用者维护；数据根（生成库）`~/.local/share/pixelgate/`，由本机上的各个 pixelgate 进程共用；状态目录 `~/.local/state/pixelgate/`，存放用量文件。三处都先读取 `PIXELGATE_*_DIR`，再读取对应的 `XDG_*_HOME`。修改的办法见下一节 |

## 只能用指定的办法修改的内容

下表是完整的清单，新增时在这里添加一行。

| 内容 | 唯一的修改办法 |
| --- | --- |
| 项目环境 `.venv/` 与锁文件 `uv.lock` | uv 命令；增减依赖与改写锁文件（`uv add`、`uv remove`、`uv lock`）由维护者执行 |
| 本机配置 `config.toml` | 只由 `pixelgate init` 建立，此后由使用者维护；代码只读 `config.toml`，测试不得读写真实的配置 |
| 数据根（生成库）与状态目录 | 只经 pixelgate 的命令写入；清理只经 `pixelgate clean`。不手工增删其中的文件，测试不得读写真实的数据根 |

## 改了什么要同步改什么

下表是完整的清单。

| 改动 | 必须同步 |
| --- | --- |
| 批次请求的字段 | `library.py` 的 `TaskSpec` 与 `BatchRequest`，`server.py` 的服务说明，README 第 4 节与第 6 节，`guide/` 里讲到这个字段的主题，`tests/test_library.py` 与 `tests/test_server.py` |
| MCP 工具的入参或结果 | `server.py` 的入参模型与服务说明，README 第 5 节，`tests/test_server.py` |
| 命令行的子命令或选项 | `cli.py`，README 第 7 节，`tests/test_cli.py` |
| 错误类别的增删 | `errors.py` 的 `ErrorCategory` 与固定说明，README 第 10 节，走到这个类别的测试 |
| 配置的键 | `config.py` 的 `Config`，`templates/config.toml`，README 第 3 节，`tests/test_config.py`；键的含义改变时更改键的名字 |
| 数据根的布局或记录的字段 | `library.py`；已有的数据无法读取时提升 `FORMAT_VERSION`，并提供缺省只预演的迁移命令；README 第 8 节，`docs/architecture.md` |
| 用量的规则与授权 | `quota.py`，README 第 9 节，`guide/limits.md`，`docs/architecture.md` |
| 凭据的读取、传输的守卫或请求的状态 | README 第 8 节与第 11 节，`docs/architecture.md`，`tests/test_gateway.py` 与 `tests/test_batch.py` 里对应的用例 |
| 上游或网关的行为有新的读数 | `docs/surveys/` 下对应的档案，`guide/` 里讲接口行为的句子，`server.py` 的服务说明 |
| 运行依赖的版本 | `pyproject.toml` 里固定的版本；由维护者改写锁文件之后重新运行全部验证；升级 `openai` 时确认断言请求体字段的测试仍然通过 |
| 发布新版本 | `src/pixelgate/__init__.py` 的 `__version__`，git tag，README 第 3 节安装命令里的 tag |
| 模块的职责或设计原则 | `docs/architecture.md` |

## 本项目特有的约定

- 注释、docstring、面向使用者的字符串与提交信息使用中文。
- 测试里的上游由 `tests/fake_gateway.py` 里监听回环地址的假网关代替；凭据 helper 与网关的启动命令由夹具在临时目录里写出的替身代替；本机配置目录、数据根与状态目录在 `tests/conftest.py` 的顶部、导入被测的包之前指到临时目录。测试不得访问真实的网关。
- `guide/` 下的指南与 `server.py` 的服务说明里，讲接口行为的句子只写调研档案里有读数的；经验性的做法可以写，并写明是经验。
- 下面几种问题必须立即修复：请求能发往配置里的回环网关之外；client key 进入日志、记录或输出；已有的文件被覆盖；`completed` 的记录对应的图片没有写全；执行的一方将记录留在 `started`；调用方不经人的确认就能取得授权。
- 下面几种问题应在合并之前修复：错误类别与 README 第 10 节不一致；记录里缺失的值被填成请求的值；文档里的命令与 `pixelgate --help` 不一致。
- 版本处于 0.x，不承诺兼容；不兼容的改动应提升次版本号，升级之后要做的事应写入附注 tag 的消息。
