"""MCP 服务：六个工具的定义、服务的说明与指南，经 stdio 运行，入口是 `pixelgate serve`。

工具的结果只有一段文本与至多一张图片，不带结构化的结果，也不声明输出模式。六个工具里
只有 `authorize` 在定义的 `_meta` 里声明每次调用都需要真人确认，宿主因此每次都弹窗。

工具的实现是阻塞的（`generate` 等待时要等到一批出完），所以每次调用都放在工作线程里，
事件循环留给协议，几次调用可以同时进行。每次调用的入口兜住一切异常：业务异常按类别
返回；其余的异常记进日志，返回 `internal_error`，结果里没有异常的原文。

一个服务进程只有一个 `Runner`，服务停止时在 lifespan 的收尾里关闭它。
"""

import base64
import logging
from collections.abc import AsyncGenerator, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass
from importlib import resources
from importlib.resources.abc import Traversable
from typing import Any, Literal, Self

import anyio
import anyio.to_thread
import mcp.types as types
from mcp.server.context import ServerRequestContext
from mcp.server.lowlevel import Server
from mcp.server.stdio import stdio_server
from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator

from pixelgate import __version__
from pixelgate.batch import (
    Runner,
    batch_sheet,
    describe_batch,
    load_images,
    sheet_tile,
)
from pixelgate.config import Config, Roots, check_roots, load_config
from pixelgate.errors import ErrorCategory, PixelgateError
from pixelgate.imaging import alpha_text, decode, make_sheet, render_view
from pixelgate.library import (
    MAX_INPUTS,
    BatchRecord,
    BatchRequest,
    Library,
    field_locations,
    life_state,
    parse_batch_request,
)
from pixelgate.quota import Quota, local_time

logger = logging.getLogger(__name__)

SERVER_NAME = "pixelgate"
TOOL_NAMES = ("generate", "collect", "view", "mark", "authorize", "guide")
#: 宿主据以每次调用都请真人确认的 `_meta` 键。
REQUIRES_USER_INTERACTION = "anthropic/requiresUserInteraction"
#: 服务说明的字符上限。
INSTRUCTIONS_MAX_CHARS = 4096
#: 指南的主题，每个主题是 `guide/` 下的一个文件。
GUIDE_TOPICS = (
    "prompting",
    "aspect-and-transparency",
    "sets-and-style",
    "redraw",
    "text-in-image",
    "editing",
    "limits",
)
#: 单张图的全图视图没有给长边时缩小到的长边。
VIEW_DEFAULT_EDGE = 1024
#: 对照图至多拼几张。
COMPARE_MAX = MAX_INPUTS

type GuideTopic = Literal[
    "prompting",
    "aspect-and-transparency",
    "sets-and-style",
    "redraw",
    "text-in-image",
    "editing",
    "limits",
]

INSTRUCTIONS = (
    "pixelgate 是经本机网关调用订阅图像后端的出图工具箱：一次提交一批任务，"
    "并行出图，每张图都记入本机的生成库，可以查看、挑选、修改与导出。\n"
    "\n"
    "工具：\n"
    "- generate：提交一批任务。wait 缺省为真，等到出完再返回，结果是每张图一行的"
    "文本与一张带编号的总览图；wait 为假时立即返回批次号，之后使用 collect "
    "收取结果。\n"
    "- collect：按批次号查询或等待一批。\n"
    "- view：查看一张图（缩小的全图、按比例坐标裁出的局部、合成到底色上的透明图），"
    "查看一批的总览图，或者将几张图拼成对照图；文本里写明尺寸与透明通道的统计。"
    "全图缺省缩到长边 1024，max_edge 给出不小于原图长边的值时可以查看原始的分辨率。\n"
    "- mark：将一张图标为 selected（选中）、rejected（否决）或 candidate（候选），"
    "可以添加一条备注。\n"
    "- authorize：发放大额或 credits 的授权，每次调用都由真人确认。\n"
    "- guide：阅读指南；不给主题时列出主题。\n"
    "\n"
    "一批任务的写法：\n"
    "- tasks 是任务的列表，每个任务都至少写明 name（一批之内唯一）与 prompt；"
    "candidates 是候选数，缺省 1，至多 8，每个候选都是一次独立的请求。\n"
    "- 批一层的 style 是共用的风格段，拼在每个任务的提示词之前；preset 是风格预设的"
    "名字；references 是共用的参考图；aspect 写成“宽:高”，两数之比在 1:3 到 3:1 "
    "之间；transparent 要透明背景。任务一层的 aspect、transparent 覆盖批的缺省，"
    "references 追加在批的参考图之后。\n"
    "- 任务给了 parent 就是对这张图的修改。parent 与参考图都写成文件的绝对路径"
    "或者图号；图号是批次号加上编号，例如 20261128T203015-ab12/03。\n"
    "- intent 写明这张图要说明什么，只记入记录，不发给上游。\n"
    "- 一批至多 64 个任务，一个任务的输入图至多 16 张。\n"
    "\n"
    "接口不提供型号、张数、尺寸、质量档、遮罩与输出格式这几个参数，因为这几个参数"
    "在订阅路线上不起作用：型号、张数、尺寸、质量档与遮罩被上游接受而不起作用，"
    "画幅只由提示词里的文字决定（工具按 aspect 写入一句话），每张图的档位由上游"
    "自己决定；输出只得到 PNG。修改只能按文字说明，不能使用遮罩圈定区域。\n"
    "\n"
    "用量：图像请求消耗订阅里按 24 小时计的图像额度，结果里会附带用量的提示。"
    "一批预计超过这个额度的十分之一，或者可能动用账户的 credits 时，提交会被拒绝，"
    "错误类别是 approval_required，说明里写明原因与估算；这时向用户说明，"
    "由用户同意之后经 authorize 授权，再重新提交。\n"
    "\n"
    "提示词的写法、画幅与透明背景、成套的图与风格的统一、以代码画的图为底的重绘、"
    "图内的文字、修改与订阅路线的限制都在指南里，动手之前先调用 guide 查看主题。\n"
)

type _Handler = Callable[[dict[str, Any]], _Reply]


class _Arguments(BaseModel):
    """各工具入参的基类：不认识的字段报错。"""

    model_config = ConfigDict(extra="forbid", frozen=True)


class CollectArguments(_Arguments):
    """`collect` 的入参。"""

    batch_id: str = Field(description="批次号，例如 20261128T203015-ab12")
    wait: bool = Field(default=True, description="为真时等到这一批出完再返回")


class ViewArguments(_Arguments):
    """`view` 的入参：`ref` 与 `compare` 恰给一项。"""

    ref: str | None = Field(
        default=None, description="图号或批次号；批次号给出这一批的总览图"
    )
    compare: list[str] | None = Field(
        default=None,
        min_length=2,
        max_length=COMPARE_MAX,
        description="几个图号，拼成一张对照图，例如父图与改后的图",
    )
    crop: tuple[float, float, float, float] | None = Field(
        default=None,
        description="按比例坐标（左、上、右、下，0 到 1）裁出的局部，保持原始的分辨率",
    )
    background: str | None = Field(
        default=None,
        description="将透明图合成到这个底色上：颜色名、#rrggbb，或者 checker（棋盘格）",
    )
    max_edge: int | None = Field(
        default=None,
        ge=1,
        description=f"长边超过这个值时缩小；全图视图缺省 {VIEW_DEFAULT_EDGE}",
    )

    @model_validator(mode="after")
    def _one_target(self) -> Self:
        """`ref` 与 `compare` 恰给一项；对照图不接受裁剪与底色。"""
        if (self.ref is None) == (self.compare is None):
            raise ValueError("ref 与 compare 恰给一项")
        if self.compare is not None and (
            self.crop is not None or self.background is not None
        ):
            raise ValueError("对照图不接受 crop 与 background")
        return self


class MarkArguments(_Arguments):
    """`mark` 的入参。"""

    id: str = Field(description="图号，例如 20261128T203015-ab12/03")
    mark: Literal["selected", "rejected", "candidate"] = Field(
        description="selected 选中，rejected 否决，candidate 候选"
    )
    note: str | None = Field(default=None, description="一条备注，带时刻记下")


class AuthorizeArguments(_Arguments):
    """`authorize` 的入参。"""

    kind: Literal["large", "credits"] = Field(
        description="large：随后的一次大额提交，一小时之内有效；"
        "credits：到本窗口重置为止，可以动用账户的 credits"
    )
    images: int = Field(ge=1, description="张数的上限")
    reason: str = Field(min_length=1, description="一句用途")


class GuideArguments(_Arguments):
    """`guide` 的入参。"""

    topic: GuideTopic | None = Field(
        default=None, description="主题；不给时列出全部主题"
    )


@dataclass(frozen=True, slots=True)
class _Reply:
    """一个工具的结果：一段文本与可选的一张图片。"""

    text: str
    image: bytes | None = None
    mime: str = "image/png"


@dataclass(frozen=True, slots=True)
class _Context:
    """一个服务进程共用的配置、生成库、用量与执行器。"""

    config: Config
    library: Library
    quota: Quota
    runner: Runner

    # -------------------------------------------------------------------------
    # generate 与 collect

    def _sheet_bytes(self, batch_id: str) -> bytes | None:
        """一批已经写出的总览图；还没有写出时为 None。批次本身须已核对存在。"""
        try:
            return self.library.sheet_bytes(batch_id)
        except PixelgateError as err:
            if err.category is ErrorCategory.NOT_FOUND:
                return None
            raise

    def _batch_reply(self, batch: BatchRecord, *, waited: bool) -> _Reply:
        """一批的结果文本；等待过时附上已经写出的总览图。"""
        images = load_images(self.library, batch)
        text = describe_batch(batch, images, self.quota.take_notices())
        sheet = self._sheet_bytes(batch.id) if waited else None
        return _Reply(text=text, image=sheet, mime="image/jpeg")

    def generate(self, arguments: dict[str, Any]) -> _Reply:
        """`generate`：取出 `wait`，其余校验成一批任务交给执行器。"""
        fields = dict(arguments)
        wait = fields.pop("wait", True)
        if not isinstance(wait, bool):
            raise PixelgateError(ErrorCategory.REQUEST_INVALID, detail="字段 wait")
        request = parse_batch_request(fields)
        batch = self.runner.submit(request, wait=wait)
        return self._batch_reply(batch, waited=wait)

    def collect(self, arguments: dict[str, Any]) -> _Reply:
        """`collect`：查询一批，`wait` 为真时等到它出完。"""
        parsed = _parse(CollectArguments, arguments)
        batch = self.runner.collect(parsed.batch_id, wait=parsed.wait)
        return self._batch_reply(batch, waited=parsed.wait)

    # -------------------------------------------------------------------------
    # view

    @staticmethod
    def _describe_image(image_id: str, data: bytes) -> str:
        """一行写图号、原图的宽高与色彩模式，以及透明通道的统计。"""
        info = decode(
            data,
            bad=ErrorCategory.LIBRARY_ERROR,
            oversize=ErrorCategory.LIBRARY_ERROR,
        )
        return (
            f"{image_id}：{info.width}x{info.height}，{info.mode}；{alpha_text(data)}"
        )

    def view(self, arguments: dict[str, Any]) -> _Reply:
        """`view`：对照图、一批的总览图，或者一张图的视图与它的统计。"""
        parsed = _parse(ViewArguments, arguments)
        if parsed.compare is not None:
            records = [self.library.load_image(item) for item in parsed.compare]
            tiles = [
                sheet_tile(self.library, f"{index:02d}", record)
                for index, record in enumerate(records, 1)
            ]
            sheet = make_sheet(tiles, title=None, font_path=self.config.sheet_font)
            lines = ["对照图，从左到右、从上到下依次是："]
            lines += [
                f"{index:02d}  {record.id}  {record.task_name}"
                for index, record in enumerate(records, 1)
            ]
            return _Reply(text="\n".join(lines), image=sheet, mime="image/jpeg")
        assert parsed.ref is not None  # 由模型的校验保证
        if "/" not in parsed.ref:
            if parsed.crop is not None or parsed.background is not None:
                raise PixelgateError(
                    ErrorCategory.REQUEST_INVALID,
                    detail="批次的总览图不接受 crop 与 background",
                )
            sheet = batch_sheet(
                self.library, parsed.ref, font_path=self.config.sheet_font
            )
            return _Reply(
                text=f"批次 {parsed.ref} 的总览图", image=sheet, mime="image/jpeg"
            )
        data = self.library.image_bytes(parsed.ref)
        max_edge = parsed.max_edge
        if max_edge is None and parsed.crop is None:
            max_edge = VIEW_DEFAULT_EDGE
        view = render_view(
            data, max_edge=max_edge, crop=parsed.crop, background=parsed.background
        )
        shown = decode(
            view,
            bad=ErrorCategory.INTERNAL_ERROR,
            oversize=ErrorCategory.INTERNAL_ERROR,
        )
        text = (
            f"{self._describe_image(parsed.ref, data)}\n"
            f"这张视图：{shown.width}x{shown.height}"
        )
        return _Reply(text=text, image=view)

    # -------------------------------------------------------------------------
    # mark、authorize 与 guide

    def mark(self, arguments: dict[str, Any]) -> _Reply:
        """`mark`：改一张图的标记，可以同时加一条备注。"""
        parsed = _parse(MarkArguments, arguments)
        record = self.library.set_mark(parsed.id, parsed.mark, parsed.note)
        text = (
            f"{record.id}：标记 {record.mark}，状态 {life_state(record)}，"
            f"备注 {len(record.notes)} 条"
        )
        return _Reply(text=text)

    def authorize(self, arguments: dict[str, Any]) -> _Reply:
        """`authorize`：发放一份授权，文本里写失效的时刻。"""
        parsed = _parse(AuthorizeArguments, arguments)
        grant = self.quota.grant(parsed.kind, parsed.images, parsed.reason)
        expires = local_time(grant.expires_at)
        text = (
            f"已发放 {grant.kind} 授权：至多 {grant.images} 张，"
            f"用途“{grant.reason}”，{expires} 失效"
        )
        return _Reply(text=text)

    @staticmethod
    def guide(arguments: dict[str, Any]) -> _Reply:
        """`guide`：一个主题的指南；不给主题时列出主题。"""
        parsed = _parse(GuideArguments, arguments)
        if parsed.topic is None:
            return _Reply(text=guide_index())
        return _Reply(text=read_guide(parsed.topic))


def _guide_dir() -> Traversable:
    return resources.files("pixelgate") / "guide"


def _parse[M: BaseModel](model: type[M], arguments: dict[str, Any]) -> M:
    """按入参模型校验一次调用的参数；失败时报 `request_invalid`，只写字段的位置。"""
    try:
        return model.model_validate(arguments)
    except ValidationError as err:
        raise PixelgateError(
            ErrorCategory.REQUEST_INVALID, detail=field_locations(err)
        ) from None


def _generate_schema() -> dict[str, Any]:
    """`generate` 的入参模式：`BatchRequest` 的模式另加 `wait`。"""
    schema = BatchRequest.model_json_schema()
    schema["properties"]["wait"] = {
        "type": "boolean",
        "default": True,
        "title": "Wait",
        "description": "为真时等到这一批出完再返回，并附总览图；为假时立即返回批次号",
    }
    return schema


def _handlers(context: _Context) -> dict[str, _Handler]:
    return {
        "generate": context.generate,
        "collect": context.collect,
        "view": context.view,
        "mark": context.mark,
        "authorize": context.authorize,
        "guide": context.guide,
    }


def _error_result(text: str) -> types.CallToolResult:
    return types.CallToolResult(content=[types.TextContent(text=text)], is_error=True)


def _dispatch(
    handlers: dict[str, _Handler], name: str, arguments: dict[str, Any]
) -> types.CallToolResult:
    """在工作线程里执行一次调用，兜住一切异常。"""
    handler = handlers.get(name)
    if handler is None:
        return _error_result(
            f"{ErrorCategory.REQUEST_INVALID.value}：没有名为 {name} 的工具，"
            f"工具有 {'、'.join(TOOL_NAMES)}"
        )
    try:
        reply = handler(arguments)
    except PixelgateError as err:
        return _error_result(f"{err.category.value}：{err.message_safe}")
    except Exception:
        # 入口兜底：异常的原文只进日志，结果里只有类别与它的固定说明。
        logger.exception("工具 %s 出现没有预料到的异常", name)
        err = PixelgateError(ErrorCategory.INTERNAL_ERROR)
        return _error_result(f"{err.category.value}：{err.message_safe}")
    content: list[types.ContentBlock] = [types.TextContent(text=reply.text)]
    if reply.image is not None:
        content.append(
            types.ImageContent(
                data=base64.b64encode(reply.image).decode("ascii"),
                mime_type=reply.mime,
            )
        )
    return types.CallToolResult(content=content, is_error=False)


async def _serve(roots: Roots) -> None:
    """建立服务，经 stdio 运行到宿主关闭连接。"""
    server = build_server(roots)
    async with stdio_server() as (read_stream, write_stream):
        await server.run(
            read_stream, write_stream, server.create_initialization_options()
        )


def read_guide(topic: str) -> str:
    """读出一个主题的指南全文。

    参数
    ----------
    topic : str
        主题名，见 `GUIDE_TOPICS`。

    返回
    ----------
    str
        指南的 Markdown 文本。

    异常
    ----------
    PixelgateError
        `request_invalid`：主题不在清单里。
    """
    if topic not in GUIDE_TOPICS:
        raise PixelgateError(
            ErrorCategory.REQUEST_INVALID,
            detail=f"主题只能是 {'、'.join(GUIDE_TOPICS)}",
        )
    return (_guide_dir() / f"{topic}.md").read_text(encoding="utf-8")


def guide_index() -> str:
    """列出全部主题，每行写主题名与指南的一级标题。"""
    lines = ["指南的主题（调用 guide 时写 topic）："]
    for topic in GUIDE_TOPICS:
        title = read_guide(topic).splitlines()[0].removeprefix("# ").strip()
        lines.append(f"- {topic}：{title}")
    return "\n".join(lines)


def build_tools() -> list[types.Tool]:
    """六个工具的 tools/list 定义，次序与 `TOOL_NAMES` 相同。

    入参模式取自校验入参的 pydantic 模型，与运行时的校验同源。
    """
    return [
        types.Tool(
            name="generate",
            title="提交一批出图任务",
            description="提交一批任务并行出图。wait 为真时等到出完，"
            "返回每张图一行的文本与带编号的总览图；为假时立即返回批次号。",
            input_schema=_generate_schema(),
        ),
        types.Tool(
            name="collect",
            title="查询一批",
            description="按批次号查询一批的结果；wait 为真时等到出完，"
            "结果与 generate 相同。",
            input_schema=CollectArguments.model_json_schema(),
        ),
        types.Tool(
            name="view",
            title="看图",
            description="查看一张图的全图、局部或合成到底色上的样子，一批的总览图，"
            "或者几张图的对照图；文本里写明尺寸与透明通道的统计。",
            input_schema=ViewArguments.model_json_schema(),
        ),
        types.Tool(
            name="mark",
            title="标记一张图",
            description="将一张图标为选中、否决或候选，可以添加一条备注。",
            input_schema=MarkArguments.model_json_schema(),
        ),
        types.Tool(
            name="authorize",
            title="发放用量的授权",
            description="发放大额或 credits 的授权。只在用户明确同意之后调用，"
            "每次调用都由真人确认。",
            input_schema=AuthorizeArguments.model_json_schema(),
            _meta={REQUIRES_USER_INTERACTION: True},
        ),
        types.Tool(
            name="guide",
            title="阅读指南",
            description="阅读出图的指南；不给主题时列出主题。",
            input_schema=GuideArguments.model_json_schema(),
        ),
    ]


def build_server(roots: Roots) -> Server[dict[str, Any]]:
    """装好六个工具与服务说明的 MCP 服务。

    参数
    ----------
    roots : Roots
        三个根。

    返回
    ----------
    Server
        低层的 MCP 服务；它运行结束时关闭这个服务的执行器。

    异常
    ----------
    PixelgateError
        `config_invalid`：配置或数据根缺失、配置不合法；`library_error`：数据根的格式不符。
    """
    config = load_config(roots)
    check_roots(roots)
    library = Library(roots.data_dir)
    quota = Quota(roots.state_dir, config, library)
    runner = Runner(config, library, quota)
    handlers = _handlers(
        _Context(config=config, library=library, quota=quota, runner=runner)
    )

    @asynccontextmanager
    async def lifespan(
        _server: Server[dict[str, Any]],
    ) -> AsyncGenerator[dict[str, Any]]:
        try:
            yield {}
        finally:
            with anyio.CancelScope(shield=True):
                await anyio.to_thread.run_sync(runner.shutdown)

    async def on_list_tools(
        _ctx: ServerRequestContext[dict[str, Any]],
        _params: types.PaginatedRequestParams | None,
    ) -> types.ListToolsResult:
        return types.ListToolsResult(tools=build_tools())

    async def on_call_tool(
        _ctx: ServerRequestContext[dict[str, Any]],
        params: types.CallToolRequestParams,
    ) -> types.CallToolResult:
        return await anyio.to_thread.run_sync(
            _dispatch, handlers, params.name, dict(params.arguments or {})
        )

    return Server(
        SERVER_NAME,
        version=__version__,
        instructions=INSTRUCTIONS,
        lifespan=lifespan,
        on_list_tools=on_list_tools,
        on_call_tool=on_call_tool,
    )


def run(roots: Roots) -> None:
    """经 stdio 运行 MCP 服务，直到宿主关闭连接。

    异常
    ----------
    PixelgateError
        建立服务时的失败，见 `build_server`。
    """
    anyio.run(_serve, roots)
