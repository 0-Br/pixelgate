"""MCP 服务：工具的清单与定义、六个工具的调用、错误的返回、服务的说明与指南。

服务经库自带的进程内客户端连接，走完整的协议；上游是回环的假网关，三个根在临时目录里。
"""

import base64
import io
from collections.abc import Awaitable, Callable, Iterator, Mapping
from importlib import resources
from pathlib import Path
from typing import Any

import anyio
import mcp.types as types
import pytest
from mcp.client.client import Client
from mcp.server.lowlevel import Server
from PIL import Image

from conftest import TomlValue
from fake_gateway import FakeGateway, FakeResponse, png_bytes
from pixelgate.config import Roots, init_roots, load_config
from pixelgate.errors import ErrorCategory, PixelgateError
from pixelgate.gateway import QuotaReading
from pixelgate.library import BatchRequest, Library
from pixelgate.quota import Quota
from pixelgate.server import (
    GUIDE_TOPICS,
    INSTRUCTIONS,
    INSTRUCTIONS_MAX_CHARS,
    REQUIRES_USER_INTERACTION,
    TOOL_NAMES,
    build_server,
    read_guide,
)

#: 高于任何实际的读数重置时刻，使测试里的读数一直有效。
FAR_RESET = 4_000_000_000
TASK = {"name": "示意", "prompt": "一张示意图"}


@pytest.fixture
def ready_roots(
    roots: Roots,
    fake_gateway: FakeGateway,
    valid_config: dict[str, TomlValue],
    write_config: Callable[[Mapping[str, TomlValue]], Path],
) -> Roots:
    """建立好配置与数据根的三个根，配置指向假网关。"""
    init_roots(roots)
    write_config(
        {**valid_config, "base_url": f"http://127.0.0.1:{fake_gateway.port}/v1"}
    )
    return roots


@pytest.fixture
def server(ready_roots: Roots) -> Server[Any]:
    return build_server(ready_roots)


def session[T](server: Server[Any], action: Callable[[Client], Awaitable[T]]) -> T:
    """连上服务，执行一段客户端的动作，返回它的结果。"""

    async def main() -> T:
        async with Client(server) as client:
            return await action(client)

    return anyio.run(main)


def call(
    server: Server[Any], name: str, arguments: dict[str, Any]
) -> types.CallToolResult:
    async def action(client: Client) -> types.CallToolResult:
        return await client.call_tool(name, arguments)

    return session(server, action)


def tools(server: Server[Any]) -> dict[str, types.Tool]:
    async def action(client: Client) -> types.ListToolsResult:
        return await client.list_tools()

    return {tool.name: tool for tool in session(server, action).tools}


def text_of(result: types.CallToolResult) -> str:
    return "\n".join(
        item.text for item in result.content if isinstance(item, types.TextContent)
    )


def images_of(result: types.CallToolResult) -> list[types.ImageContent]:
    return [item for item in result.content if isinstance(item, types.ImageContent)]


def decoded(block: types.ImageContent) -> Image.Image:
    image = Image.open(io.BytesIO(base64.b64decode(block.data)))
    image.load()
    return image


def generated_ids(server: Server[Any], count: int = 1) -> list[str]:
    """经 `generate` 出一批图，返回各图的图号。"""
    tasks = [{"name": f"t{index}", "prompt": "一张示意图"} for index in range(count)]
    result = call(server, "generate", {"tasks": tasks})
    assert not result.is_error, text_of(result)
    batch_id = text_of(result).split("：")[0].removeprefix("批次 ")
    return [f"{batch_id}/{number:02d}" for number in range(1, count + 1)]


# -----------------------------------------------------------------------------
# 工具的定义


def test_tool_list_is_exactly_six(server: Server[Any]) -> None:
    assert tuple(tools(server)) == TOOL_NAMES
    assert len(TOOL_NAMES) == 6


def test_only_authorize_requires_user_interaction(server: Server[Any]) -> None:
    flags = {
        name: (tool.meta or {}).get(REQUIRES_USER_INTERACTION) is True
        for name, tool in tools(server).items()
    }
    assert flags == {name: name == "authorize" for name in TOOL_NAMES}


def test_generate_schema_comes_from_batch_request(server: Server[Any]) -> None:
    schema = tools(server)["generate"].input_schema
    base = BatchRequest.model_json_schema()
    properties = dict(schema["properties"])
    wait = properties.pop("wait")
    assert properties == base["properties"]
    assert schema["$defs"] == base["$defs"]
    assert schema["required"] == base["required"]
    assert wait["type"] == "boolean"
    assert wait["default"] is True


def _refs(node: object) -> Iterator[str]:
    if isinstance(node, dict):
        for key, value in node.items():
            if key == "$ref" and isinstance(value, str):
                yield value
            else:
                yield from _refs(value)
    elif isinstance(node, list):
        for item in node:
            yield from _refs(item)


def _resolve(schema: dict[str, Any], ref: str) -> object:
    assert ref.startswith("#/"), ref
    node: object = schema
    for part in ref[2:].split("/"):
        assert isinstance(node, dict), ref
        node = node[part]
    return node


@pytest.mark.parametrize("name", TOOL_NAMES)
def test_input_schema_is_self_contained_object(server: Server[Any], name: str) -> None:
    schema = tools(server)[name].input_schema
    assert schema["type"] == "object"
    for ref in _refs(schema):
        assert isinstance(_resolve(schema, ref), dict)


def test_tools_declare_no_output_schema(server: Server[Any]) -> None:
    assert all(tool.output_schema is None for tool in tools(server).values())


# -----------------------------------------------------------------------------
# generate 与 collect


def test_generate_waits_and_returns_text_and_sheet(server: Server[Any]) -> None:
    result = call(server, "generate", {"note": "一批", "tasks": [TASK]})
    assert not result.is_error
    assert result.structured_content is None
    assert [type(item) for item in result.content] == [
        types.TextContent,
        types.ImageContent,
    ]
    [sheet] = images_of(result)
    assert sheet.mime_type == "image/jpeg"
    assert decoded(sheet).format == "JPEG"
    assert "completed" in text_of(result)


def test_generate_without_wait_then_collect(server: Server[Any]) -> None:
    async def action(
        client: Client,
    ) -> tuple[types.CallToolResult, types.CallToolResult]:
        first = await client.call_tool("generate", {"tasks": [TASK], "wait": False})
        batch_id = text_of(first).split("：")[0].removeprefix("批次 ")
        second = await client.call_tool("collect", {"batch_id": batch_id})
        return first, second

    first, second = session(server, action)
    assert not first.is_error
    assert len(images_of(first)) <= 1
    assert not second.is_error
    assert "已出完" in text_of(second)
    assert len(images_of(second)) == 1


def test_collect_unknown_batch_is_not_found(server: Server[Any]) -> None:
    result = call(server, "collect", {"batch_id": "20261128T000000-0000"})
    assert result.is_error
    assert ErrorCategory.NOT_FOUND.value in text_of(result)


def test_blocking_call_leaves_protocol_responsive(
    server: Server[Any], fake_gateway: FakeGateway
) -> None:
    fake_gateway.queue(FakeResponse(hold=True))
    order: list[str] = []

    async def action(client: Client) -> None:
        async def generate() -> None:
            await client.call_tool("generate", {"tasks": [TASK]})
            order.append("generate")

        async with anyio.create_task_group() as group:
            group.start_soon(generate)
            await anyio.sleep(0.2)
            await client.call_tool("guide", {})
            order.append("guide")
            fake_gateway.release()

    session(server, action)
    assert order == ["guide", "generate"]


def test_credits_rejection_passes_after_authorize(
    server: Server[Any], ready_roots: Roots
) -> None:
    quota = Quota(
        ready_roots.state_dir,
        load_config(ready_roots),
        Library(ready_roots.data_dir),
    )
    quota.observe(
        QuotaReading(
            used_percent=100,
            window_minutes=1440,
            reset_at=FAR_RESET,
            active_limit="imagegen_premium",
            has_credits=None,
            credits_balance=None,
            observed_at="2026-11-28T00:00:00Z",
        )
    )

    async def action(
        client: Client,
    ) -> tuple[types.CallToolResult, types.CallToolResult, types.CallToolResult]:
        refused = await client.call_tool("generate", {"tasks": [TASK]})
        granted = await client.call_tool(
            "authorize", {"kind": "credits", "images": 1, "reason": "补一张图"}
        )
        passed = await client.call_tool("generate", {"tasks": [TASK]})
        return refused, granted, passed

    refused, granted, passed = session(server, action)
    assert refused.is_error
    assert ErrorCategory.APPROVAL_REQUIRED.value in text_of(refused)
    assert not granted.is_error
    assert "credits" in text_of(granted)
    assert not passed.is_error
    assert "completed" in text_of(passed)


# -----------------------------------------------------------------------------
# view 与 mark


@pytest.mark.parametrize(
    "extra",
    [
        {"max_edge": 16},
        {"crop": [0.0, 0.0, 0.5, 0.5]},
        {"background": "#ffffff"},
        {"compare": True},
    ],
    ids=["full", "crop", "background", "compare"],
)
def test_view_returns_one_image(server: Server[Any], extra: dict[str, Any]) -> None:
    ids = generated_ids(server, 2)
    if extra.get("compare"):
        arguments: dict[str, Any] = {"compare": ids}
    else:
        arguments = {"ref": ids[0], **extra}
    result = call(server, "view", arguments)
    assert not result.is_error, text_of(result)
    assert len(images_of(result)) == 1
    assert len(result.content) == 2


def test_view_crop_keeps_resolution(server: Server[Any]) -> None:
    [image_id] = generated_ids(server)
    result = call(server, "view", {"ref": image_id, "crop": [0.0, 0.0, 0.5, 0.5]})
    [block] = images_of(result)
    assert decoded(block).size == (16, 12)


def test_view_batch_returns_sheet(server: Server[Any]) -> None:
    [image_id] = generated_ids(server)
    result = call(server, "view", {"ref": image_id.split("/")[0]})
    [block] = images_of(result)
    assert block.mime_type == "image/jpeg"


def test_view_reports_alpha_stats(
    server: Server[Any], fake_gateway: FakeGateway
) -> None:
    fake_gateway.queue(FakeResponse(image=png_bytes(8, 8, "RGBA")))
    [image_id] = generated_ids(server)
    result = call(server, "view", {"ref": image_id})
    assert "全透明" in text_of(result)


def test_mark_updates_record(server: Server[Any], ready_roots: Roots) -> None:
    [image_id] = generated_ids(server)
    result = call(server, "mark", {"id": image_id, "mark": "selected", "note": "就它"})
    assert not result.is_error
    record = Library(ready_roots.data_dir).load_image(image_id)
    assert record.mark == "selected"
    assert [note.text for note in record.notes] == ["就它"]


# -----------------------------------------------------------------------------
# 错误的返回


def test_unknown_tool_returns_error(server: Server[Any]) -> None:
    result = call(server, "generate_image", {})
    assert result.is_error
    assert "generate_image" in text_of(result)


@pytest.mark.parametrize(
    ("name", "arguments"),
    [
        ("generate", {}),
        ("generate", {"tasks": [TASK], "wait": "yes"}),
        ("generate", {"tasks": [TASK], "size": "1024x1024"}),
        ("collect", {}),
        ("view", {}),
        ("view", {"ref": "a", "compare": ["b"]}),
        ("mark", {"id": "20261128T000000-0000/01", "mark": "bogus"}),
        ("authorize", {"kind": "huge", "images": 1, "reason": "x"}),
        ("guide", {"topic": "nope"}),
    ],
)
def test_invalid_arguments_return_request_invalid(
    server: Server[Any], name: str, arguments: dict[str, Any]
) -> None:
    result = call(server, name, arguments)
    assert result.is_error
    assert ErrorCategory.REQUEST_INVALID.value in text_of(result)


def test_unexpected_exception_returns_internal_error(
    server: Server[Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    secret = "不应外露的原文-7f3a"

    def explode(*_args: object, **_kwargs: object) -> None:
        raise RuntimeError(secret)

    monkeypatch.setattr(Library, "set_mark", explode)
    result = call(server, "mark", {"id": "20261128T000000-0000/01", "mark": "selected"})
    assert result.is_error
    assert ErrorCategory.INTERNAL_ERROR.value in text_of(result)
    assert secret not in text_of(result)


def test_build_server_needs_initialized_roots(roots: Roots) -> None:
    with pytest.raises(PixelgateError) as caught:
        build_server(roots)
    assert caught.value.category is ErrorCategory.CONFIG_INVALID


# -----------------------------------------------------------------------------
# 服务的说明与指南


def test_instructions_within_limit(server: Server[Any]) -> None:
    async def action(client: Client) -> str | None:
        return client.instructions

    instructions = session(server, action)
    assert instructions == INSTRUCTIONS
    assert 0 < len(INSTRUCTIONS) <= INSTRUCTIONS_MAX_CHARS == 4096
    assert "guide" in INSTRUCTIONS


def test_guide_topics() -> None:
    files = {
        item.name.removesuffix(".md")
        for item in (resources.files("pixelgate") / "guide").iterdir()
        if item.name.endswith(".md")
    }
    assert set(GUIDE_TOPICS) == files
    assert len(GUIDE_TOPICS) == 7
    for topic in GUIDE_TOPICS:
        assert read_guide(topic).startswith("# ")


def test_guide_tool_lists_topics(server: Server[Any]) -> None:
    result = call(server, "guide", {})
    assert not result.is_error
    assert all(topic in text_of(result) for topic in GUIDE_TOPICS)


def test_guide_tool_returns_topic(server: Server[Any]) -> None:
    result = call(server, "guide", {"topic": "limits"})
    assert text_of(result) == read_guide("limits")
