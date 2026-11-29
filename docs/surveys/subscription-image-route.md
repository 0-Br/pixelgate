# 订阅路线的图像接口

本档案记载经 ChatGPT 订阅的 Codex 路线调用图像后端时，接口实际遵守哪些规则。读数都出自一个个人订阅上经本机网关的实测，以及官方的公开资料。各节回答下面的问题：

- §1“要点”：哪些参数起作用，额度怎样计，最重要的几处判断是什么。
- §2“起作用与不起作用的参数”：每个请求字段在这条路线上的实际表现。
- §3“画幅”：怎样得到想要的宽高比，实际的像素是多少。
- §4“型号”：官方怎样定位各个型号，这条路线上型号名起什么作用，官方 API 一侧哪些型号将要关停。
- §5“易变的读数”：额度的窗口、响应头与 token 的档位。
- §6“溯源记录”：图片里内嵌的 C2PA 记录写了什么，转码与裁切之后还剩什么。
- §7“到达同一个后端的几条路径”：除了经网关的图像接口，还有哪些路径到达订阅的图像后端，Codex 客户端自带的图像工具能控制什么。
- §8“现成的客户端”：几个现成的出图客户端能做什么，各有什么不足。

本档案不包含网关怎样转发图像请求，这部分见调研档案“网关对图像请求的转发”。先读 §1“要点”。

## 1. 要点

核对：2026-09-24

1. 这条路线上起作用的只有四样：提示词，透明背景，参考图，按文字的修改。型号、张数、尺寸、质量档、中间图与遮罩都被接受而不起作用；输出格式只得到 PNG（§2“起作用与不起作用的参数”）。
2. 画幅只由提示词里的文字决定，宽高比在 1:3 与 3:1 之间的九种写法都兑现，总像素固定在 157 万上下（§3“画幅”）。
3. 型号名不选择型号：新旧八个名字出的图看不出能归因于型号的差别。官方资料里各型号的定位只对按量付费的 API 成立（§4“型号”）。
4. 实测里图像请求走订阅里单独的 24 小时窗口，通用的窗口不动；官方的文档写的是图像与通用额度共用，两者不一致。窗口的读数写在上游的响应头里（§5“易变的读数”）。
5. 窗口用完之后的实际表现没有测到。官方的文档写明改扣账户里的 credits（§5“易变的读数”）。
6. 图片内嵌的 C2PA 记录写明图由 OpenAI 的服务生成；转码、裁切或另存会丢掉这份记录，像素里的水印不一定随之去掉（§6“溯源记录”）。
7. Codex 客户端自带的图像工具与经网关的路线到达同一个后端，但型号写死为 `gpt-image-2`，质量与尺寸固定为 `auto`，不能指定张数与遮罩，也没有图像专用的接口。三个现成的第三方客户端都不合用：一个直连私有后端、不接回环网关，一个经 `codex exec` 出图、张数与生成的文件不能从外部控制，能够改接网关的一个没有完整的解码核验与哈希记录（§7“到达同一个后端的几条路径”、§8“现成的客户端”）。

## 2. 起作用与不起作用的参数

核对：2026-11-08

下表的读数出自三轮实测，共 64 张图（实测，2026-11-28；来源 1）。

| 字段 | 表现 |
| --- | --- |
| 提示词 | 起作用。画幅与透明背景也可以只写在提示词里 |
| `background` | 起作用。取 `transparent`，或者只在提示词里写背景透明，都得到 RGBA 的 PNG。两种情形下 alpha 等于 255 的像素都是 0，实色的部分接近不透明而不是全不透明 |
| 参考图 | 起作用。经修改端点发 1 张与 8 张都成功，8 张都被用上。多于 8 张没有测 |
| 按文字的修改 | 起作用。以一张图为底、用一句话写改动，其余的部分保持得很好：改动范围之外的平均像素差约为 5，满值 255 |
| `model` | 不选择型号，见 §4“型号” |
| `n` | 不起作用。要 2 张只回 1 张 |
| `size` | 不起作用。画幅只由提示词的文字决定，见 §3“画幅” |
| `quality`、`complexity`、`input_fidelity` | 不起作用。每张图的档位由上游决定，同一个提示词两次请求的档位也可能不同，见 §5“易变的读数” |
| `output_format` | 要 WebP 与 SVG 都回 PNG；要 GIF 时请求被拒绝，状态码 400 |
| `stream`、`partial_images` | 流式只有保活的注释与一个完成事件，没有中间图 |
| 遮罩 | 被接受，但不约束改动的位置：要求在遮罩的范围里加一个物体，物体画在范围之外 |

并行的请求都成功：8 路同时发出，总耗时 31 秒；单独发一张约 16 至 20 秒；复杂的提示词单独发一张 29 至 47 秒（实测，2026-11-28；来源 1）。多于 8 路没有测。

官方的文档另写了下面几点，这条路线上没有逐一验证（官方文档，2026-11-08；来源 18）：

- 输入图的张数：修改端点对 GPT 图像模型最多接受 16 张输入图，原文“For GPT image models, you can provide up to 16 images.”；有多张输入图时遮罩只作用于第一张，原文“If you provide multiple input images, the mask will be applied to the first image.”。这条路线上实测到 8 张。
- 可以由使用者纠正的失败：原文“Some image generation failures are user-correctable and may return `error.type = "image_generation_user_error"`. Don't automatically retry these errors without modifying the prompt or input images. For programmatic handling, use `error.code` as the stable discriminator.”；`error.code` 为 `moderation_blocked` 时可能另带 `error.moderation_details`。这条路线上内容被拒时的响应是什么形状，没有测到。
- 耗时：指南的 Limitations 一节写“Latency: Complex prompts may take up to 2 minutes to process.”；实测里复杂的提示词单张 29 至 47 秒。
- 透明的素材：提示指南写提示词与参数两者都要，原文“Request both an isolated subject in the prompt and `background="transparent"` in the API. Use PNG or WebP, preserve the returned alpha channel, and omit `output_compression` for PNG. A drawn checkerboard is not transparency.”；验收时检查边缘、阴影、发丝与玻璃，原文“Check the decoded image's alpha channel, including hair, glass, shadows, and object edges.”。这条路线上只得到 PNG（见上表）。
- 计费：Codex 的定价页写“Image generation isn't available on the Free plan. When you use Codex with an API key, API pricing applies to image generation instead of included ChatGPT usage limits.”（官方文档，2026-11-08；来源 4）；图像生成指南写“Equal token rates don't mean equal cost per image: token consumption can differ by model and quality setting.”。这条路线上没有测 Free 一档与 API key 的情形。

响应体带 `data[0].b64_json`、`size`、`quality`、`background`、`output_format` 与 `usage`，没有型号的字段。图片内嵌一份 C2PA 溯源记录，其中的软件名是 ChatGPT，版本一栏写 `gpt-image`，不带型号（实测，2026-11-28；来源 1）。

Codex 仓库的一个议题里，用户报告了相同的表现：型号被忽略，乱写的型号名也返回图片，`complexity` 与 SVG 被忽略，GIF 被拒绝。这个议题没有维护者的回复（转述，2026-11-28；来源 5）。

## 3. 画幅

核对：2026-11-28

画幅写在提示词里才起作用。提示词里写像素数时，上游只取其中的比例。下表是九种写法得到的实际尺寸（实测，2026-11-28；来源 1）。

| 提示词里的写法 | 实际尺寸 |
| --- | --- |
| 不写 | 1536x1024 |
| 竖幅 2:3 | 1024x1536 |
| 方形构图 | 1254x1254 |
| 16:9 横幅 | 1672x941 |
| 竖幅 9:16 | 941x1672 |
| 4:3 | 1448x1086 |
| 21:9 | 1914x822 |
| 3:1 | 2172x724 |
| 1:3 | 724x2172 |

超出 1:3 与 3:1 的比例没有测。官方的 API 文档给按量付费的接口写的范围也是 1:3 到 3:1（官方文档，2026-11-28；来源 2）。

## 4. 型号

核对：2026-11-23

官方的资料对按量付费的 API 这样定位两代四个型号（官方文档，2026-11-28；来源 2、3）：

| 型号 | 定位 |
| --- | --- |
| `gpt-image-2.5-flare` | 小模型，速度优先，画质与上一代相当 |
| `gpt-image-2.5-sunburst` | 基础模型，画质优先，适合编辑精度最重要的工作 |
| `gpt-image-2.6-flare` | 用于快速迭代；低质量档最快 6 秒 |
| `gpt-image-2.6-sunburst` | 用于细节、版面与编辑精度要求高的图，多次编辑之间更一致 |

2.6 一代新增 `complexity`、标注引导的编辑、SVG 与 GIF 输出。四个型号的 token 单价相同。官方没有给出分型号的量化比较。

在订阅路线上，型号名不选择型号（实测，2026-11-28；来源 1）：

- 同样的三个提示词发给上面四个名字，图内的中文全部正确，画面看不出能归因于型号的差别。
- 旧名 `gpt-image-1.5`、`gpt-image-2` 与裸名 `gpt-image-2.5` 出的图是同样的画质、尺寸与 token 档位。
- 8 路并行里 Flare 与 Sunburst 各 4 张，耗时没有差别。
- 型号名是否轻微影响上游选的档位，样本不足以判断。

后端实际用的是哪个型号，官方没有公开。

官方的弃用页按关停日把型号列成两张表，下面两项取自这两张表（官方文档，2026-11-23；来源 8）：

- 即将关停：`gpt-image-1-mini`、`gpt-image-1.5`（含快照 `gpt-image-1.5-2025-12-16`）与 `chatgpt-image-latest` 的关停日都是 2026-12-01，通知日是 2026-06-02；`gpt-image-2`（含快照 `gpt-image-2-2026-04-21`）在 2026-11-10 通知，2027-02-10 关停。推荐的替代都是 `gpt-image-2.6-sunburst` 或 `gpt-image-2.6-flare`。
- 已经关停：`gpt-image-1` 在 2026-10-23 关停，替代是两款 2.5。

这是按量付费的 API 一侧的弃用。网关仍把 `gpt-image-1.5` 与 `gpt-image-2` 认作订阅图像后端的型号（调研档案“网关对图像请求的转发”§2“路由与型号名”），Codex 客户端自带的图像工具写死的也是 `gpt-image-2`（§7.2“Codex 客户端自带的图像工具”）。关停日之后订阅后端是否仍接受这两个名字，未核实：要在关停日之后经网关以这两个名字各发一次请求。

## 5. 易变的读数

核对：2026-11-28

本节的读数出自 2026-11-28 一个个人订阅上的实测（来源 1），口径是经本机网关调用、网关打开了转发上游响应头的开关。

**窗口**。图像请求的响应头写明当前生效的限额名是 `imagegen_premium`，窗口长度 1440 分钟。64 张图之后，这个窗口的已用百分比从 0 升到 8；通用的 5 小时与 7 天两个窗口始终是 0，并且重置的倒计时等于窗口的全长，即没有开始计时；credits 的余额没有变化。官方的文档写的是图像生成计入与普通用量相同的额度、消耗得更快（官方文档，2026-11-28；来源 4），与实测不一致。Codex 仓库的另一个议题里，有用户报告图像请求被拒时返回的窗口长度是 1440 分钟，而通用的额度还有余量（转述，2026-11-28；来源 6）。

**响应头**。与额度有关的响应头有：`X-Codex-Active-Limit`，`X-Codex-Primary-Used-Percent`（整数），`X-Codex-Primary-Window-Minutes`，`X-Codex-Primary-Reset-At`（秒级的时间戳，三次读数相同，即在一个窗口之内不变），`X-Codex-Primary-Reset-After-Seconds`，`X-Codex-Credits-Has-Credits`，`X-Codex-Credits-Balance`（读到的是空串）。另有 `X-Codex-Imagegen-Request-Id` 与 `X-Oai-Request-Id` 两个请求编号。查询订阅用量的接口不显示图像的窗口。

**档位与 token**。3:2 的画幅下，一张图的输出 token 是三档之一，约 340、600 与 1370；简单的提示词多得到前两档，复杂的提示词多得到后两档。token 数随画幅变化：3:1 约 170，21:9 约 215，16:9 约 300，4:3 约 390。参考图计入输入 token：768 像素的一张约 720 个，1024×1536 的一张约 1570 个；输入 token 是否计入图像的窗口没有测到。

**窗口的大小**。三轮合计约 3.8 万个输出 token 对应 8%，即 1% 约合 4800 个 token，一个窗口约 48 万个。这是实测所用的那一档订阅的读数，档位不同时窗口的大小不同；各档的窗口有多大，官方没有写，官方只写了 100 美元一档在 Codex 里的用量是 Plus 一档的 5 倍（官方文档，2026-11-28；来源 7）。

**credits**。官方的文档写明，用完内含的额度之后图像生成改扣 credits；费率表里与图像有关的只有 GPT-Image-2 一行，图像输出每百万 token 扣 750 个 credits，没有 2.5 与 2.6 的行（官方文档，2026-11-28；来源 4）。窗口用完之后上游实际返回什么没有测到，未核实；要核实，需要在一个窗口用完的订阅上发一次请求并记下响应头。

## 6. 溯源记录

核对：2026-09-24

图片内嵌一份 C2PA 溯源记录（§2“起作用与不起作用的参数”）。官方的内容溯源指南把 C2PA Content Credentials（用于图像）与 SynthID（用于图像与音频）列为溯源信号，原文是“C2PA metadata provides more context about a file's origin. Editing, converting, or sharing a file can remove its metadata. A SynthID watermark is part of the image or audio itself and may survive some transformations.”，另写“Visible watermarks and labels are separate from the provenance signals checked by the API.”（官方文档，2026-11-08；来源 9）。官方列出的溯源信号都不可见，所以图里如果出现可见的签名状图案，它属于模型画出来的伪影，不是溯源信号（推断，依据是上面的原文）。

2026-09 至 2026-11 经这条路线生成的 59 张 PNG，块序列都是 IHDR、caBX、IDAT、IEND，caBX 块 21,844 到 23,654 字节；每一张的 caBX 里都有 `OpenAI Media Service API`、`trainedAlgorithmicMedia`、`c2pa.watermarked.unbound` 与 `gpt-image` 这几个字样（实测，2026-11-08；来源 10）。2026-09-24 只抽取 caBX 里关键词附近的可打印片段，读到的是（实测，2026-09-24；来源 10）：

- `claim_generator_info.name` 为 OpenAI Media Service API。
- 动作含 `c2pa.created`、`c2pa.converted`、`c2pa.watermarked.unbound`。
- `digitalSourceType` 为 IPTC 的 `trainedAlgorithmicMedia`。
- 证书链的字样是 `c2pa.ssl.com`。
- `softwareAgent` 在 2026-09-13 与 2026-09-18 的图里是 name=gpt-image、version=2.0，在 2026-09-22 的图里是 name=ChatGPT、version=gpt-image；2026-11-08 读的 59 张里有 56 张含 `ChatGPT` 字样，与此相符。`softwareAgent` 里的“2.0”很可能是签发服务的版本号，不能当作实际型号是 `gpt-image-2` 的证据（推断）。

由此，原样复制出去的图都带着“由 OpenAI 生成”的声明；转码、裁切或另存会丢掉这份元数据，但不一定去掉像素里不可见的水印。

## 7. 到达同一个后端的几条路径

核对：2026-09-24

### 7.1 四条路径

| 路径 | 调用与认证 | 说明 |
| --- | --- | --- |
| 官方公开的 Images API | OpenAI 的 API key，按量计费 | 不经订阅，不在本档案的范围之内 |
| Codex 客户端自带的图像工具 | 客户端当前的 provider；ChatGPT 登录、没有自定义 `base_url` 时走 `https://chatgpt.com/backend-api/codex/images/*` | 交互式出图可用，从外部能控制的很少（§7.2“Codex 客户端自带的图像工具”） |
| 回环网关的 Images API | 客户端持网关的 client key，网关以订阅的登录凭据访问同一个后端 | 本档案 §2 至 §5 的实测都走这条路线；网关的处理见调研档案“网关对图像请求的转发” |
| 网关注入的托管 `image_generation` 工具 | 网关的 `disable-image-generation` 为 false 时，随每个落到 Codex 后端的对话请求注入，由上游模型自行调用 | 取 `chat` 时对话请求里没有这个工具，图像的两个端点照常可用 |

Codex 客户端自带的工具与经网关的路线到达同一个后端，即 `chatgpt.com/backend-api/codex/images` 下的生成与修改两个端点（源码，2026-11-08，`rust-v0.166.0`；来源 11；源码，2026-09-24，CLIProxyAPI v7.3.16；来源 17）。网关的图像接口使用的是 OpenAI Images 的协议形状，这不等于另付 API 费：client key 不是 OpenAI 的 API key，也不是 Codex 的 access token；订阅凭据的持有与刷新留在网关，调用方不接触凭据（源码，2026-09-24，CLIProxyAPI v7.3.16；来源 17）。v8.1.8 怎样换上订阅凭据的令牌，见调研档案“网关对图像请求的转发”§3“请求体”。托管工具的注入与 `chat` 的语义取自 v7.3.16 的源码，v8.1.8 里 `chat` 的作用相同（源码，2026-09-24 与 2026-11-28；来源 17）。

### 7.2 Codex 客户端自带的图像工具

本小节的参数与请求取自 `rust-v0.166.0` 的源码，0.167.0 的 `tool.rs` 没有重读（源码，2026-11-08，`rust-v0.166.0`；来源 11）：

- 型号：`IMAGE_MODEL` 写死为 `gpt-image-2`。官方的 Codex 图像页同样写“Built-in image generation uses `gpt-image-2` and counts toward your general Codex usage limits.”（官方文档，2026-11-08；来源 15）。把“请用 2.5”写进提示词只是提示文本，请求字段仍是 `gpt-image-2`；远端实际用哪套权重，未取得，订阅路线上型号名不选择型号（§4“型号”）。
- 参数：schema 带 `deny_unknown_fields`，字段有 `transparent_background`（布尔值，默认 false）、`referenced_image_paths`（至多 5 张本地参考图）与 `num_last_images_to_include`（1 到 5），后两者只能提供其一。`transparent_background` 为真时请求的 background 是 transparent，否则是 opaque；quality 与 size 固定为 `auto`，`n` 不暴露，没有遮罩。`num_last_images_to_include` 在 `rust-v0.160.0` 的源码注释里标为 best-effort，取最近几张图的函数对历史里的图片引用不分类型一并收取，可能混入无关的图（源码，2026-10-06，`rust-v0.160.0`；来源 12）。
- 返回：只取响应 `data` 的第一张；单张生成图的上限 `MAX_EXECUTOR_GENERATED_IMAGE_BYTES` 为 32 MiB；从 `data` 读取 `generation_id` 并保留；生成图可以作为文件引用保存（`GeneratedImageRef::File { file_id }`），`rust-v0.160.0` 的 `tool.rs` 里还没有这一形态（源码，2026-10-06；来源 12）。
- 端点与重试：`codex-api` 的 `images/generations` 与 `images/edits`。单次工具调用的 HTTP 层默认 `request_max_retries` 为 4，上限 100，即默认最多 5 次尝试；agent 层没有“每回合只调一次”的计数器，所以调用方在调用 Codex 之前作的一次确认，不能硬性保证只出一次图。

与图像有关的版本变化（官方文档，0.158.0 于 2026-10-06 读取，其余于 2026-11-08 读取；来源 13）：

- 0.158.0：可以显式请求透明背景，修改可以接受以文件存放的对话图片（#47484、#47956）。
- 0.164.0：把轮次的元数据带进图像请求（#54058），生成的图存成附件引用（#54398），在完成的条目里记录本地的输入图（#54420），在支持 Kitty 或 Sixel 的终端里预览生成的图。
- 0.165.0：跨请求快照匹配图像内容（#56342）。
- 0.166.0：在 premium 用量的上限下保留图像生成失败的元数据（#57275），公开并持久化图像生成的编号（#57552），替换模型请求里不可用的图片引用（#57585），在 code mode 里声明图像生成的结果类型（#57836）。
- 0.167.0：只有本地图像附件的预览与可点击的路径（#58261、#58446）。
- 其余几版只有图像的粘贴，与生成无关。

外部入口（源码，2026-11-08，`rust-v0.166.0`；来源 11；实测，2026-11-08，0.166.0；来源 14）：

- 交互式的 `codex` 可以生成与修改；官方页另写，在提示词里写 `$imagegen` 即显式调用图像生成的 skill（官方文档，2026-11-08；来源 15）。Codex 自带的系统 skill 里有 `imagegen`。
- `codex exec` 是通用的 agent 回合，`--model` 控制主推理模型而不是图像型号；`--json` 的事件处理器里没有图像事件（`event_processor_with_jsonl_output.rs` 对 `imageGeneration` 与 `image_generation` 零命中）。
- 没有 `codex mcp-server` 子命令：`codex --help` 的子命令清单里没有它，管理外部服务的 `codex mcp` 仍在；`codex mcp-server` 是 PR #42993 删去的（源码，2026-09-24；来源 12）。
- app-server 的 `ThreadItem` 里有 `"type": "imageGeneration"`，条目的字段是 `id`、`status`、`revisedPrompt`、`transparentBackground`、`failure`、`savedPath`、`inputImages`、`generationId`，另带 `fileId` 或 `result` 之一；`failure` 只定义了 `usageLimitExceeded`（带 `limitId` 与 `resetsAt`）。
- 下面几点取自 `rust-v0.156.1`，现行版本上没有重读：app-server 有 `thread/start`、`turn/start` 与带 `type: imageGeneration` 的 `item/completed`，但没有图像专用的 RPC，仍要运行完整的 agent 回合，入口标为 experimental；`savedPath` 保存失败不使工具失败；`revisedPrompt` 写回的是调用的输入，不是服务端的改写；逐图的 usage 不向外保留（源码，2026-09-24；来源 12）。

认证：`rust-v0.156.1` 里，`codex exec` 以 `enable_codex_api_key_env=true` 启动，登录策略允许时 `CODEX_API_KEY` 优先，TUI 与 app-server 为 false；`OPENAI_API_KEY` 不是所核对的各入口在运行时自动覆盖的条件（源码，2026-09-24；来源 12）。0.166.0 的 `login/src/auth/manager.rs` 里，`enable_codex_api_key_env` 仍有传 `false` 与传 `true` 的两类调用点，各调用点对应哪个入口没有展开（源码，2026-11-08；来源 11）。官方页的原文“For larger batches, set `OPENAI_API_KEY` in your environment and ask ChatGPT to generate images through the API so API pricing applies.”说的是让模型改经 API 生成，并不是设置了环境变量就自动切换到 API 计费（官方文档，2026-11-08；来源 15）。第三方包装项目关于 `OPENAI_API_KEY` 自动切换计费的说法是包装层自己的行为，不能外推到官方客户端。

由此，Codex 客户端适合交互式出图，不适合作为由别的程序成批调用、逐张记录结果的执行器：它没有图像专用的接口，一次调用要运行完整的 agent 回合，型号、质量与尺寸都不能指定，一个回合里出了几张图从外部也看不出来。

## 8. 现成的客户端

核对：2026-09-24

2026-09-24 读过三个现成客户端的代码，看它们能否直接拿来出图。当时的标准是四条：走订阅的来源（经回环网关，客户端不接触订阅的凭据），显式指定 2.5 一代的型号，每次出图之前由人确认，核验生成的文件。其中第二条与第三条后来不再是要求：这条路线上型号名不选择型号（§4“型号”），pixelgate 的设计也改为按用量把关、不逐张确认。三个都是 GitHub 上的公开仓库。下面每个候选的“可复用之处”与“不足”是那一天阅读代码的结论（转述，2026-09-24；来源 16），“维护状态”是各仓库在 2026-11-08 的状态（转述，2026-11-08；来源 16）。

- wuyoscar/GPT-Image2-Skill
  - 维护状态：阅读代码时是 main `05cb113`；2026-11-08 的 HEAD 是 `9f8aa1a`（2026-09-30），tag 仍只有 v0.1.0 与 v0.2.0，最新的 release 是 v0.2.0。
  - 可复用之处：CLI 核心是 `OpenAI(max_retries=0)`，`OPENAI_BASE_URL` 经 SDK 生效；显式的 `--model`；没有参考图时调用 generations，有参考图时调用 edits，可以带遮罩；写入文件并打印实际路径。
  - 不足：2.5 的支持只在 main 的提交里，没有进入正式的 tag；依次读取进程环境、当前目录与 home 的 `.env` 取得 `OPENAI_API_KEY`，base URL 没有固定时会发往官方地址；默认型号仍是 `gpt-image-2`；型号正则只认 `gpt-image-2` 与 `gpt-image-2.5-(flare|sunburst)` 两族（可以带日期），不认裸 2.5；`n` 允许 1 到 10；没有完整的解码验真、哈希记录与父版本；skill 的 launcher 找不到本地模块时，会自行用 `uvx` 下载并安装依赖包；最低依赖仍写 `openai>=2.32.0`。
  - 结论：请求的核心可以借鉴，整套工具不适用；`05cb113` 之后的提交内容没有读取。
- AlekseiUL/gpt-image-2-5-agent-kit
  - 维护状态：阅读代码时是 v0.3.1（main `cc52564`）；2026-11-08 的 HEAD 是 `42ab59b`（2026-10-29），最新的 tag 与 release 是 v0.3.2。
  - 可复用之处：型号只接受 Sunburst 与 Flare，默认 Sunburst；dry-run；参考图的角色；完整解码、原子写入、含尺寸、格式、字节数与 SHA-256 的记录。
  - 不足：`CODEX_BASE_URL` 硬编码 ChatGPT 的私有后端；认证只取现成的 access token，没有 OAuth 续期，不接回环网关；多个 tool call 只能事后拒收。
  - 结论：认证直连私有后端、不经网关，不适用；v0.3.1 到 v0.3.2 的内容没有读取。
- Sateezg/codex-bridge
  - 维护状态：v1.1.2（main `ce89dd4`），2026-11-08 没有变化。
  - 可复用之处：现成的 Claude 插件形态与专用的生成、修改包装，复用 `codex login`。
  - 不足：只声明 `gpt-image-2`，`--model` 只控制 Codex 的主推理模型；一次 `codex exec` 之内生成几次图看不到；skill 允许视觉检查之后最多再生成 2 次；目标路径只检查 PNG 头部的 4 个字节，预先存在的 PNG 可能被误报为成功；它的 skill 将透明背景引到 `gpt-image-1.5` 加 `OPENAI_API_KEY` 的分支，离开了订阅路线。
  - 结论：经 `codex exec` 出图，张数与生成的文件都不能从外部控制，不适用。

另有两类做法都不作首选：一类是操作网页端对话的 MCP 服务，受页面、参考图上传与型号确认的限制；另一类是另行部署 Sub2API（GitHub 上的开源项目 Wei-Shaw/sub2api，把几家订阅统一转成 API 的自托管中转服务），要额外的应用、PostgreSQL 与 Redis。2026-09-24 没有找到一款开箱即用、同时满足上面四条标准的成品（转述，2026-09-24；来源 16）。

## 来源

1. 实测：经本机网关向 `/v1/images/generations` 与 `/v1/images/edits` 发请求，三轮共 64 张图，记录状态码、耗时、响应体的字段、响应头与图片的尺寸；另用 `exiftool -a -G1 -s <文件>` 读图片内嵌的溯源记录。2026-11-28。
2. 官方文档：`https://developers.openai.com/api/docs/guides/image-generation`，`https://developers.openai.com/api/docs/guides/image-prompting`。2026-11-28。
3. 官方文档：`https://openai.com/index/introducing-chatgpt-images-2-5/`，`https://openai.com/index/introducing-images-2-6/`。2026-11-28。
4. 官方文档：`https://developers.openai.com/codex/pricing`（重定向到 `https://learn.chatgpt.com/docs/pricing.md`）。2026-11-28；2026-11-08 以 `curl -sS -L` 读过同一页。
5. 转述：`gh api --method GET repos/openai/codex/issues/59890`。2026-11-28。
6. 转述：`gh api --method GET repos/openai/codex/issues/49214`。2026-11-28。
7. 官方文档：`https://community.openai.com/t/introducing-new-100-month-pro-tier/1378752`。2026-11-28。
8. 官方文档：`https://developers.openai.com/api/docs/deprecations.md` 的“Upcoming deprecations”与“Past deprecations”两张表里 GPT Image 与 `chatgpt-image-latest` 各行，以 `curl -sSL` 读取。2026-11-23。
9. 官方文档：`curl -sS -L https://developers.openai.com/api/docs/guides/content-provenance.md`，以 `grep -nF` 核对原句。2026-11-08。
10. 实测：按 PNG 的块结构读取 59 张图的块序列、caBX 块的大小与其中的关键词，2026-11-08；抽取 5 张图 caBX 里关键词附近的可打印片段，2026-09-24。
11. 源码：openai/codex `rust-v0.166.0`（`gh api repos/openai/codex/git/ref/tags/rust-v0.166.0`，提交 `5933897`）的 `codex-rs/ext/image-generation/src/tool.rs`、`backend.rs`、`codex-rs/codex-api/src/endpoint/images.rs`、app-server 协议的 `schema/typescript/ImageGenerationItem.ts` 与 `ImageGenerationFailure.ts`、`codex-rs/exec/src/event_processor_with_jsonl_output.rs`、`codex-rs/login/src/auth/manager.rs`、`codex-rs/model-provider-info/src/lib.rs`。2026-11-08。
12. 源码：openai/codex `rust-v0.154.0`、`rust-v0.155.1`、`rust-v0.156.1` 的 `ext/image-generation`（`tool.rs`、`backend.rs`、`imagegen_description.md`）、`codex-api/src/endpoint/images.rs`、app-server 的图像类型、`exec/src/event_processor_with_jsonl_output.rs`、`login/src/auth/manager.rs`，与删去 `codex mcp-server` 的 PR #42993，2026-09-24；`https://raw.githubusercontent.com/openai/codex/rust-v0.160.0/codex-rs/ext/image-generation/src/tool.rs`，2026-10-06。
13. 官方文档：`gh api 'repos/openai/codex/releases?per_page=60'` 与 `gh api repos/openai/codex/releases/tags/rust-v0.161.0` 的发布说明正文（0.161.0 至 0.167.0），2026-11-08；0.158.0 的发布说明，2026-10-06。
14. 实测：Codex 0.166.0 的 `codex --help` 子命令清单与系统 skill 目录的列表。2026-11-08。
15. 官方文档：`curl -sS -L https://learn.chatgpt.com/docs/image-generation.md`。2026-11-08。
16. 转述：wuyoscar/GPT-Image2-Skill、AlekseiUL/gpt-image-2-5-agent-kit、Sateezg/codex-bridge 三个仓库，`gh api repos/<仓库>/commits/HEAD`、`tags` 与 `releases/latest`，2026-11-08；代码的阅读与 HEAD、tag 的读数，2026-09-24。Sub2API 的仓库是 `https://github.com/Wei-Shaw/sub2api`，`gh repo view` 读到它是公开的仓库，2026-11-29。
17. 源码：`https://github.com/router-for-me/CLIProxyAPI` 的 tag v7.3.16 里 `internal/runtime/executor/codex_openai_images.go`（直达的图像路线与上游地址）、`codex_executor_request.go` 里的 `ensureImageGenerationTool` 与 `internal/config/disable_image_generation_mode.go`，2026-09-24；tag v8.1.8 里同一开关的处理，2026-11-28。
18. 官方文档：`curl -sS -L https://developers.openai.com/api/docs/guides/image-generation.md`、`https://developers.openai.com/api/docs/guides/image-prompting.md` 与 `https://developers.openai.com/api/reference/resources/images.md`，以 `grep -nF` 核对原句。2026-11-08。
