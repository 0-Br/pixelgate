# pixelgate

pixelgate is an image-generation toolbox for ChatGPT subscribers: a Python library, a command line, and a stdio MCP server for agent hosts such as Claude Code. It submits batches of image tasks in parallel, keeps every image with a full record in a local library, and provides commands to view, pick, revise, export and clean them. Requests go only to a CLIProxyAPI gateway on the loopback interface, which forwards them to GPT Image models using your own ChatGPT subscription; pixelgate itself holds no upstream credentials. It is an unofficial personal project and is not affiliated with or endorsed by OpenAI or Anthropic. Routing a subscription through a gateway may conflict with the providers' terms of service, so use it at your own risk. The rest of this document is in Chinese.

## 1. 这是什么

pixelgate 是一个出图工具箱：您一次提交一批出图任务，pixelgate 并行执行，每个任务可以出几个候选；出的图连同提示词与完整的记录存入本机的生成库，之后可以查看、挑选、修改、导出与清理。pixelgate 有两个入口：命令行 `pixelgate`，以及供 Claude Code 这类 agent 宿主使用的 MCP 服务。

pixelgate 把请求发给本机回环地址上的 CLIProxyAPI 网关，由网关使用 ChatGPT 订阅的凭据转发到 GPT Image 后端；[CLIProxyAPI](https://github.com/router-for-me/CLIProxyAPI) 是一个开源的模型 API 代理程序。pixelgate 不持有任何上游凭据，也不调用网关的管理接口。

pixelgate 适合已经在本机运行这样一个网关、并且常常成批出图的使用者，例如需要一套风格统一的配图，或者一个画面的几个候选。pixelgate 只走订阅路线：在这条路线上起作用的只有提示词、透明背景、参考图与按文字的修改，型号、尺寸与质量档都不能由您选择。您需要按量付费的 API，或者需要指定型号或尺寸时，pixelgate 不适用。

pixelgate 处于 0.x 阶段，不承诺兼容：配置的键、命令、MCP 工具与生成库的格式都可能在任何一次发布里改变。每个版本的变化与升级之后要做的事，写在对应的 [GitHub Release](https://github.com/0-Br/pixelgate/releases) 里。

## 2. 准备

- uv，以及 uv 托管的 Python 3.14（`uv python install --no-bin 3.14`）。
- 一个在本机运行的 CLIProxyAPI 网关：已经使用 ChatGPT 订阅登录，监听 `127.0.0.1` 上的某个端口，并配置了一个供客户端使用的 client key。pixelgate 要求 client key 是 64 位小写十六进制串，可以使用 `openssl rand -hex 32` 生成。
- 一个 helper，即读取 client key 的可执行文件：不带参数运行时，标准输出恰好是一行 client key。最简单的写法是把 client key 存进一个权限为 0600 的文件，helper 只打印这个文件的内容：

  ```sh
  #!/bin/sh
  exec cat "$HOME/.config/pixelgate/client.key"
  ```

- 建议在网关的配置里打开 `passthrough-headers: true`，这样 pixelgate 才读得到订阅里图像额度的已用百分比，因为打开之后网关才把上游的响应头转给客户端。没有打开时，用量只能按本机的记录估算，估算通常偏低。这个开关对经同一个网关工作的其他客户端同样生效。

## 3. 安装与初始化

```bash
uv tool install --managed-python --python 3.14 "pixelgate @ git+https://github.com/0-Br/pixelgate@v0.1.2"
pixelgate init
```

安装之后，命令 `pixelgate` 位于 `~/.local/bin` 下。升级时，换成新的 tag 重新执行第一条命令，并加上 `--reinstall`。

`pixelgate init` 建立本机配置目录与生成库，并把配置的模板写成 `~/.config/pixelgate/config.toml`；已经有配置时不覆盖。模板里每个键都带注释，其中必须填写的有两个：

| 键 | 含义 |
| --- | --- |
| `base_url` | 网关的地址，只接受 `http://127.0.0.1:<端口>/v1`；端口须显式写出，不能是 80 |
| `client_key_helper` | helper 的绝对路径 |

其余的键都有缺省值：

| 键 | 含义 |
| --- | --- |
| `model` | 发给网关的型号名，缺省为 `gpt-image-2.6-sunburst`。在订阅路线上，这个名字不选择型号，只供网关路由 |
| `gateway_start_command` | 连不上网关时运行一次的命令，运行之后 pixelgate 重发请求；写成参数表，缺省不运行 |
| `max_parallel` | 同时发出而还没有返回的请求数，缺省为 6 |
| `open_command` | 一批出完之后运行的命令，总览图的路径接在命令末尾，例如用来在编辑器里打开总览图；缺省不运行 |
| `sheet_font` | 一个字体文件的绝对路径，用来在总览图上写出任务名；缺省时只写编号 |
| `strip_metadata` | 缺省为 `false`，原样保存上游返回的文件；设为 `true` 时，存进生成库的图片只留像素与解码必需的数据块 |

填好之后运行 `pixelgate check`：配置与各个目录都合格时，命令打印 `ok`；出现未知的键或者缺少必需的键时报错，报错里只写键名。

`model` 必须是网关里只归属订阅凭据的名字，否则请求可能走付费的路线，而 pixelgate 的用量提示与授权仍然按订阅的额度计算。原因在于，同一个型号名可能同时登记在网关里别的来源之下，例如按量计费的 API key，而网关不提供按来源选路。填写之前，请经网关的管理接口 `GET /v0/management/auth-files` 与 `/v0/management/auth-files/models?name=<文件名>` 核对：这个名字只出现在订阅登录的那份凭据上时，可以直接填写；否则先在网关里给订阅凭据配一个唯一的别名（`oauth-model-alias`），再填写别名。核对时只看文件名、来源、账户类型与型号名；凭据文件的其余字段可能含有真实的 key，请不要打印。

三个目录的位置可以更改：命令行选项 `--config-dir`、`--data-dir`、`--state-dir`（写在子命令之后）优先于环境变量 `PIXELGATE_CONFIG_DIR`、`PIXELGATE_DATA_DIR`、`PIXELGATE_STATE_DIR`，环境变量优先于缺省的位置。缺省的位置是 `~/.config/pixelgate`、`~/.local/share/pixelgate` 与 `~/.local/state/pixelgate`；设置了 `XDG_CONFIG_HOME`、`XDG_DATA_HOME`、`XDG_STATE_HOME` 并且取值是绝对路径时，改在它们之下。

## 4. 出第一批图

把一批任务写成一个 TOML 文件，例如 `poster.toml`：

```toml
note = "讲座海报的配图"
style = "扁平的矢量插画，深蓝与暖黄两种主色，线条干净，画面里没有文字。"
aspect = "3:2"

[[tasks]]
name = "封面"
intent = "海报顶部的主视觉"
prompt = "一座灯塔立在夜晚的海岸，光束扫过海面。"
candidates = 2

[[tasks]]
name = "望远镜"
prompt = "一架指向星空的望远镜，居中，四周留白。"
aspect = "1:1"
transparent = true

[[tasks]]
name = "分隔带"
prompt = "起伏的海浪组成的横向装饰带。"
aspect = "3:1"
```

提交这一批，并等到全部出完：

```bash
pixelgate run poster.toml
```

四个请求并行发出，约半分钟之后全部出完，输出的形式如下：

```text
批次 20261128T203015-ab12：4 张，已出完；completed 4
01  封面 #1  completed  1536x1024  31.2 秒
02  封面 #2  completed  1536x1024  28.7 秒
03  望远镜  completed  1254x1254  24.9 秒
04  分隔带  completed  2172x724  33.5 秒
总览图：<生成库>/batches/20261128T203015-ab12/sheet.jpg
```

每张图占一行，依次是编号、任务名、状态、实际的尺寸与耗时；一个任务有几个候选时，任务名之后带候选的序号。总览图把这一批的图排成带编号的网格，编号与上面的输出相同。此后按图号（批次号加编号）操作，例如：

```bash
pixelgate mark 20261128T203015-ab12/02 selected --note "光束更亮的一张"
pixelgate export 20261128T203015-ab12/02 ./assets/cover.png
```

对一张图不满意、只想修改一处时，以这张图为父图再提交一个任务：任务里写 `parent = "20261128T203015-ab12/02"`，`prompt` 写要改什么。

## 5. 在 Claude Code 里使用

```bash
claude mcp add --scope user pixelgate -- ~/.local/bin/pixelgate serve
```

登记之后，Claude Code 里有六个工具，名字是 `mcp__pixelgate__` 加下表的工具名。

| 工具 | 作用 |
| --- | --- |
| `generate` | 提交一批任务。缺省等到出完再返回，结果是每张图一行的文本与总览图；也可以立即返回批次号，这一批在服务进程里继续运行 |
| `collect` | 按批次号查询或等待一批 |
| `view` | 查看一张图（缩小的全图、裁出的局部、合成到底色上的透明图），查看一批的总览图，或者把几张图拼成对照图 |
| `mark` | 把一张图标为选中、否决或候选，可以加一条备注 |
| `authorize` | 发放大额的授权或 credits 的授权 |
| `guide` | 阅读指南，主题有：提示词的写法，画幅与透明背景，成套的图与风格的统一，以代码画的图为底的重绘，图内的文字，修改，订阅路线的限制 |

六个工具里只有 `authorize` 声明每次调用都需要真人确认，所以 Claude Code 每次都会弹窗；其余五个是否弹窗，由您在 Claude Code 里的权限设置决定。导出与清理不在 MCP 里，经命令行进行。

## 6. 一批任务的写法

一批由共用的项与若干任务组成。批次文件可以是 TOML 或 JSON，`generate` 工具的参数是同样的结构。

| 层 | 项 | 含义 |
| --- | --- | --- |
| 批 | `note` | 这一批是什么，写在总览图的标题上 |
| 批 | `style` | 共用的风格段，拼在每个任务的提示词之前 |
| 批 | `preset` | 风格预设的名字；风格预设给出风格段、参考图与画幅的缺省 |
| 批 | `references` | 共用的参考图 |
| 批 | `aspect`、`transparent` | 画幅与透明背景的缺省 |
| 任务 | `name` | 任务名，一批之内唯一 |
| 任务 | `prompt` | 任务的提示词 |
| 任务 | `intent` | 这张图要说明什么；只写进记录，不发给上游 |
| 任务 | `candidates` | 候选数，缺省为 1，至多 8；每个候选是一次独立的请求 |
| 任务 | `aspect`、`transparent`、`references` | 覆盖或追加这一批的缺省 |
| 任务 | `parent` | 父图；给出父图，就是对这张图的修改 |

- 图片的引用（`references` 与 `parent`）写文件的绝对路径或者图号。输入图须是 PNG、JPEG 或 WebP，单个文件不超过 32 MiB，边长不超过 8192 像素；长边超过 2048 像素的输入图由 pixelgate 缩小之后再发送，原文件不改动。
- 画幅写成 `宽:高`，两数之比在 1:3 与 3:1 之间。订阅路线上只有提示词里的文字决定画幅，所以 pixelgate 把画幅换成一句话拼进提示词；出图的总像素由上游决定，在 157 万上下。
- 要求透明背景时，得到带透明通道的 PNG。
- 一批至多 64 个任务，一个任务的输入图至多 16 张，提示词合成之后至多 32000 个字符。
- 反复使用的风格可以存成风格预设：`pixelgate preset save <名字> --style "…" --reference <图号> --aspect 3:2`，之后的批次只需写 `preset = "<名字>"`。

提示词的写法、成套的图怎样统一风格、订阅路线有哪些限制，见 `pixelgate guide`。

## 7. 命令一览

| 命令 | 作用 |
| --- | --- |
| `init`、`check` | 建立本机配置目录与生成库；校验配置与各个目录 |
| `serve` | 运行 MCP 服务 |
| `run <文件>` | 提交一批任务并等到出完；有图没有出成时，退出码为 1 |
| `status [批次号]`、`cancel <批次号>` | 查看进行中的批次或某一批的状态；取消一批 |
| `list`、`show <图号或批次号>` | 按批次、状态与时间列出图；查看一张图或一批的记录 |
| `source <文件>` | 按文件的内容反查这个文件出自哪张图，对原图与导出的文件都有效 |
| `view <图号> -o <文件>`、`sheet <引用…> -o <文件>` | 把视图、总览图或对照图写成文件 |
| `mark <图号> <标记>`、`note <图号> <文本>` | 修改标记；添加备注 |
| `export <图号> <目标>` | 把图复制到目标，可以转成 JPEG 或 WebP，也可以缩小长边 |
| `preset list`、`show`、`save`、`remove` | 管理风格预设 |
| `usage` | 订阅里图像额度的读数，当前窗口里出了几张，生成库占用的空间 |
| `clean` | 清理；不带 `--apply` 时只预演 |
| `authorize <large 或 credits> <张数> <用途>` | 发放授权；只在交互的终端里运行 |
| `guide [主题]` | 打印指南 |

每条命令的选项见 `pixelgate <命令> --help`。结果写到标准输出，诊断写到错误输出；退出码 0 表示成功，1 表示运行失败，2 表示用法或配置错误。`list`、`show`、`status`、`usage` 与 `source` 带 `--json` 时输出 JSON。

要让一批在后台运行时，把整条 `pixelgate run` 命令放到后台；pixelgate 自己不分离进程。取消一批之后，还没有发出的任务不再发出，已经发出的请求照常做完。

## 8. 生成库与记录

生成库是一个目录，主要的内容如下。

```text
~/.local/share/pixelgate/
  format                     格式版本
  batches/<批次号>/
    batch.json               这一批的请求与状态
    <编号>.png               每张图
    <编号>.json              每张图的记录
    sheet.jpg                总览图
  inputs/<sha256>.<后缀>     输入图，相同的内容只存一份
  presets/<名字>.toml        风格预设
```

每张图的记录写明：发出的提示词全文与它的各个组成部分；每张输入图的摘要与来源，父图的图号；请求的状态与发了几次；图片的摘要、宽高、色彩模式与透明通道的统计；上游返回的尺寸、档位、token 用量与请求编号；标记、备注与导出的去处。缺失的值记为 null，不以请求的值代替上游返回的值。

请求的状态有四种。

| 状态 | 含义 |
| --- | --- |
| `started` | 请求发出之前写下；一批还在执行时，已经发出、还没有返回的图处于这个状态。执行它的进程中途结束之后，记录停在这个状态，查询时按中断报告，上游的结果未知 |
| `completed` | 图片已经完整解码并写盘 |
| `failed` | 请求没有发出，或者上游明确返回了错误 |
| `unknown` | 请求已经发出而结果不明，例如超时或连接中断；上游可能已经出图 |

连不上网关时，pixelgate 运行一次配置里的启动命令，再重发请求；结果未知时重发一次，重发可能使上游多出一张图；上游明确返回错误时不重发。

导出的只有图片本身：提示词与记录留在生成库里，导出的去处记进这张图的记录；`pixelgate source <文件>` 可以按一个文件反查它出自哪张图。导出不覆盖已有的文件。不带选项时，导出的文件与生成库里的原图逐字节相同；转成别的格式或者缩小之后，导出的文件只含像素，不带原图里的附加数据。

已导出与选中的图永久保留。`pixelgate clean` 可以删除 60 天之前的候选与否决的图，以及 7 天之前失败的记录；被保留的图，其父图与参考图一并保留；风格预设引用的图同样保留。清理缺省只预演，带上 `--apply` 才执行。

## 9. 用量与授权

图像请求消耗订阅里按 24 小时计的图像额度。pixelgate 从上游的响应头读取当前窗口的已用百分比（见第 2 节的网关开关）；读不到时按本机的记录估算，并在输出里写明是估算。用量的把关以网关后面只有一个订阅账户为前提；网关里登记了几个账户的订阅凭据时，读数可能在几个窗口之间交替，提示与授权的判断不再可靠。

- 已用达到 50%、80%、100% 时，结果里各带一次提示；平时的结果不写消耗。
- 一次提交预计超过窗口总量的十分之一时，pixelgate 拒绝这次提交，错误类别是 `approval_required`；您需要先取得大额的授权。
- 已用加上这一批的预计达到 100% 时，这一批可能动用账户的 credits，需要先取得 credits 的授权；执行中越过 100% 而没有授权时，其余的任务停下。

授权只能由人发放：在终端里运行 `pixelgate authorize`，或者由 agent 调用 `authorize` 工具、由您在弹窗里确认。两种授权在发放时都写明张数的上限。大额的授权只对随后的一次提交有效，一小时之内没有用掉就失效；credits 的授权有效到当前窗口重置为止，每发出一个请求用掉一张。50%、80%、100% 三个阈值与十分之一的份额都是固定的，不能配置。

## 10. 错误类别

| 类别 | 含义 |
| --- | --- |
| `config_invalid` | 配置缺失、无法解析或者键不合法 |
| `auth_helper_failed` | helper 无法运行，或者输出的形态不对 |
| `request_invalid` | 参数的形态不合法 |
| `input_missing`、`input_undecodable`、`input_too_large` | 输入图不存在；无法解码或格式不受支持；超出体积或像素上限 |
| `not_found` | 图号、批次号或预设名不存在 |
| `approval_required` | 大额或动用 credits，还没有授权 |
| `target_denied` | 请求的目标不是配置里的网关地址；正常使用时不会遇到 |
| `gateway_unreachable` | 连不上网关，请求没有发出 |
| `upstream_interrupted`、`timeout`、`response_too_large` | 请求已经发出，结果未知 |
| `upstream_error`、`upstream_no_image`、`upstream_bad_image` | 上游返回错误；响应里没有图片；图片无法解码 |
| `library_error` | 生成库的格式不符，或者写盘失败 |
| `cancelled` | 这一批被取消，任务没有发出 |
| `internal_error` | 没有预料到的异常 |

## 11. 安全边界与须知

- 请求只发往配置里的回环地址，并且只发往生成与修改两个图像端点。配置只接受回环地址；传输层在建立连接之前核对协议、主机、端口与路径；HTTP 客户端不读取环境里的代理设置，不跟随重定向，也不自动重试。
- client key 只经 helper 取得，只留在内存里，不进入日志、记录与输出。
- 目录的权限是 0700，文件是 0600；写图片、输入图与导出的文件时都不覆盖已有的文件。
- MCP 服务的标准输出只有协议帧，诊断写到错误输出。错误的说明不含提示词、上游响应的原文与配置的取值。
- 上游返回的图片里内嵌着溯源记录，写明图片由模型生成。pixelgate 缺省原样保存上游返回的文件；`strip_metadata` 设为 `true` 时不保存这类附加数据。图片的像素在任何情形下都不作处理。使用生成的图片时，标识与声明的义务由使用者按所在地区与发表场合的规定承担。
- 两条使用上的前提写在别的章节里，这里一并提醒：配置的 `model` 必须是网关里只归属订阅凭据的名字，否则请求可能走付费的路线（第 3 节）；用量的把关以网关后面只有一个订阅账户为前提（第 9 节）。
- pixelgate 是非官方的个人项目，由仓库的所有者一人维护，与 OpenAI、Anthropic 没有关联。经网关使用订阅可能与服务方的条款相抵，是否使用由您自己判断。

## 12. 开发

```bash
uv sync --locked --group dev
uv run --locked python -m pytest
ruff check .
ruff format --check .
basedpyright --pythonpath .venv/bin/python
```

测试全部离线：上游由测试目录里一个监听回环地址的假网关代替，不访问真实的网关。ruff（Python 的检查与格式化工具）与 basedpyright（Python 的类型检查器）不在项目环境里，需要另行安装；ruff 的规则集写在仓库的 `ruff.toml` 里。四条检查都以零问题为准。设计与模块的分工见 `docs/architecture.md`。

## 13. 反馈与贡献

问题与建议请在 GitHub 的 [issue](https://github.com/0-Br/pixelgate/issues) 里提出。pixelgate 不接受外部的代码贡献。

## 14. 许可证

MIT，见 [LICENSE](LICENSE)。
