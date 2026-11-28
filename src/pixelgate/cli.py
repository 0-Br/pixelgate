"""命令行入口 `pixelgate`。

每个子命令都认 `--config-dir`、`--data-dir`、`--state-dir` 三个根的选项，选项写在子命令
之后；`preset` 的选项写在它的二级命令之后。正式的输出写到标准输出，诊断写到错误输出。
退出码 0 表示成功，1 表示运行失败，2 表示用法或配置错误。`list`、`show`、`status`、
`usage` 与 `source` 带 `--json` 时输出 JSON。

`serve` 不向标准输出写任何东西，因为 stdio 服务的标准输出是协议本身。
"""

import argparse
import hashlib
import json
import logging
import sys
import tomllib
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path

from pydantic import ValidationError

from pixelgate.batch import (
    Runner,
    batch_sheet,
    describe_batch,
    is_interrupted,
    load_images,
    sheet_tile,
)
from pixelgate.config import (
    Config,
    Roots,
    check_roots,
    init_roots,
    load_config,
    resolve_roots,
)
from pixelgate.errors import ErrorCategory, PixelgateError
from pixelgate.imaging import (
    SUFFIXES,
    CropBox,
    alpha_text,
    convert_for_export,
    decode,
    make_sheet,
    render_view,
)
from pixelgate.library import (
    CLEAN_AFTER_DAYS,
    CLEAN_FAILED_AFTER_DAYS,
    LIFE_STATES,
    MAX_INPUTS,
    BatchRecord,
    ExportRecord,
    ImageRecord,
    Library,
    Preset,
    field_locations,
    life_state,
    parse_batch_request,
    write_new,
)
from pixelgate.quota import Quota, local_time

logger = logging.getLogger(__name__)

EXIT_OK = 0
EXIT_FAILURE = 1
EXIT_USAGE = 2

#: 按用法或配置错误（退出码 2）报告的错误类别，其余的类别按运行失败报告。
_USAGE_CATEGORIES = frozenset(
    {ErrorCategory.CONFIG_INVALID, ErrorCategory.REQUEST_INVALID}
)
#: `authorize` 要求键入的确认词。
CONFIRM_WORD = "yes"
#: 导出格式到文件后缀的对照。
_EXPORT_SUFFIXES = {"png": "png", "jpeg": "jpg", "webp": "webp"}
_MARK_CHOICES = ("selected", "rejected", "candidate")
#: 对照图至多拼几张，与 MCP 的 `view` 相同，都取一个任务的输入图上限。
_COMPARE_MAX = MAX_INPUTS
_KIB = 1024
#: 日志写到错误输出时的级别与格式。
_LOG_LEVEL = logging.WARNING
_LOG_FORMAT = "%(asctime)s %(levelname)s %(name)s: %(message)s"

type Handler = Callable[[argparse.Namespace, Roots], int]
type Configure = Callable[[argparse.ArgumentParser], None]

#: 占用一节里各项的中文名，次序即输出的次序。
_DISK_LABELS = {
    "failed": "失败",
    "exported": "已导出",
    "selected": "选中",
    "rejected": "否决",
    "candidate": "候选",
    "inputs": "输入图",
    "sheets": "总览图",
}


@dataclass(frozen=True, slots=True)
class _Command:
    """一个子命令：说明、处理函数、加位置参数与选项的函数，以及二级命令。"""

    summary: str
    handler: Handler | None = None
    configure: Configure | None = None
    children: dict[str, "_Command"] = field(default_factory=dict)


# -----------------------------------------------------------------------------
# 共用的办法


def _write_text(text: str) -> None:
    """把一段文本写到标准输出，末尾恰有一个换行。"""
    sys.stdout.write(text.rstrip("\n") + "\n")


def _write_json(data: object) -> None:
    sys.stdout.write(json.dumps(data, ensure_ascii=False, indent=2) + "\n")


def _record_json(record: ImageRecord) -> dict[str, object]:
    """一张图的记录写成 JSON 的对象，另加对使用者呈现的状态 `life_state` 与是否中断。"""
    return {
        "life_state": life_state(record),
        "interrupted": is_interrupted(record),
        **record.model_dump(mode="json"),
    }


def _batch_json(library: Library, batch: BatchRecord) -> dict[str, object]:
    return {
        "batch": batch.model_dump(mode="json"),
        "images": [_record_json(item) for item in load_images(library, batch)],
    }


def _runtime(roots: Roots) -> tuple[Config, Library, Quota]:
    """读配置，打开生成库与用量。"""
    config = load_config(roots)
    library = Library(roots.data_dir)
    return config, library, Quota(roots.state_dir, config, library)


def _write_output(path: Path, data: bytes) -> None:
    """排他写出一个文件；已经存在时报 `library_error`，不改动它。"""
    if not write_new(path, data):
        raise PixelgateError(
            ErrorCategory.LIBRARY_ERROR, detail=f"{path} 已存在，不覆盖"
        )


def _size_text(size: int) -> str:
    """字节数写成便于阅读的单位。"""
    if size < _KIB:
        return f"{size} 字节"
    value = size / _KIB
    for unit in ("KiB", "MiB"):
        if value < _KIB:
            return f"{value:.1f} {unit}"
        value /= _KIB
    return f"{value:.1f} GiB"


def _positive_int(text: str) -> int:
    """argparse 的类型：正整数；不是整数或者小于 1 时是用法错误。"""
    value = int(text)
    if value < 1:
        raise argparse.ArgumentTypeError("须为正整数")
    return value


def _days(text: str) -> int:
    """argparse 的类型：不为负的天数；不是整数或者为负时是用法错误。"""
    value = int(text)
    if value < 0:
        raise argparse.ArgumentTypeError("天数不能为负")
    return value


def _since(text: str) -> datetime:
    """`--since` 的取值：ISO 8601 的日期或时刻，没有时区时按 UTC。"""
    try:
        moment = datetime.fromisoformat(text)
    except ValueError:
        raise argparse.ArgumentTypeError("须为 ISO 8601 的日期或时刻") from None
    return moment if moment.tzinfo is not None else moment.replace(tzinfo=UTC)


def _add_json_option(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--json", action="store_true", help="输出 JSON")


# -----------------------------------------------------------------------------
# init、check 与 serve


def _cmd_init(args: argparse.Namespace, roots: Roots) -> int:
    """建立本机配置目录与数据根，逐行打印新建的路径。"""
    del args
    created = init_roots(roots)
    if not created:
        sys.stdout.write("已经初始化过，没有新建任何文件\n")
    for path in created:
        sys.stdout.write(f"{path}\n")
    return EXIT_OK


def _cmd_check(args: argparse.Namespace, roots: Roots) -> int:
    """校验配置与各个根，通过时打印 ok。"""
    del args
    load_config(roots)
    check_roots(roots)
    sys.stdout.write("ok\n")
    return EXIT_OK


def _cmd_serve(args: argparse.Namespace, roots: Roots) -> int:
    """运行 MCP 服务，直到宿主关闭连接；不向标准输出写任何东西。"""
    from pixelgate import server  # noqa: PLC0415  只有 serve 与 guide 用到，导入 mcp 要 0.4 秒

    del args
    server.run(roots)
    return EXIT_OK


# -----------------------------------------------------------------------------
# run、status、cancel


def _read_batch_file(path: Path) -> object:
    """读批次文件，按后缀以 TOML 或 JSON 解析；说明里不带文件的内容。"""
    suffix = path.suffix.lower()
    if suffix not in (".toml", ".json"):
        raise PixelgateError(
            ErrorCategory.REQUEST_INVALID, detail="批次文件的后缀须为 .toml 或 .json"
        )
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        raise PixelgateError(
            ErrorCategory.REQUEST_INVALID, detail=f"批次文件 {path} 无法读取"
        ) from None
    try:
        return tomllib.loads(text) if suffix == ".toml" else json.loads(text)
    except (tomllib.TOMLDecodeError, json.JSONDecodeError):
        raise PixelgateError(
            ErrorCategory.REQUEST_INVALID, detail=f"批次文件 {path} 无法解析"
        ) from None


def _configure_run(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("file", type=Path, help="批次文件，.toml 或 .json")


def _cmd_run(args: argparse.Namespace, roots: Roots) -> int:
    """提交一批任务并等到出完；有图没有出成时退出码为 1。

    总览图已经写出时，输出的末尾另有一行“总览图：<绝对路径>”。
    """
    request = parse_batch_request(_read_batch_file(args.file))
    config, library, quota = _runtime(roots)
    runner = Runner(config, library, quota)
    try:
        batch = runner.submit(request, wait=True)
    finally:
        runner.shutdown()
    images = load_images(library, batch)
    text = describe_batch(batch, images, quota.take_notices())
    try:
        sheet = library.sheet_path(batch.id)
    except PixelgateError as err:
        if err.category is not ErrorCategory.NOT_FOUND:
            raise
    else:
        text += f"\n总览图：{sheet.absolute()}"
    _write_text(text)
    completed = all(record.state == "completed" for record in images)
    return EXIT_OK if completed else EXIT_FAILURE


def _configure_status(parser: argparse.ArgumentParser) -> None:
    """`status` 的参数：可选的批次号与 `--json`。"""
    parser.add_argument(
        "batch_id", nargs="?", help="批次号；不给时列出还没有出完的批次"
    )
    _add_json_option(parser)


def _cmd_status(args: argparse.Namespace, roots: Roots) -> int:
    """查看一批，或者全部还没有出完的批次。"""
    library = Library(roots.data_dir)
    if args.batch_id is not None:
        batch = library.load_batch(args.batch_id)
        if args.json:
            _write_json(_batch_json(library, batch))
        else:
            _write_text(describe_batch(batch, load_images(library, batch), []))
        return EXIT_OK
    batches = [library.load_batch(name) for name in library.list_batches()]
    pending = [item for item in batches if item.finished_at is None]
    if args.json:
        _write_json([_batch_json(library, item) for item in pending])
    elif not pending:
        sys.stdout.write("没有进行中的批次\n")
    else:
        texts = [
            describe_batch(item, load_images(library, item), []) for item in pending
        ]
        _write_text("\n\n".join(texts))
    return EXIT_OK


def _configure_cancel(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("batch_id", help="批次号")


def _cmd_cancel(args: argparse.Namespace, roots: Roots) -> int:
    """在批次目录里放下取消的记号。"""
    Library(roots.data_dir).request_cancel(args.batch_id)
    sys.stdout.write(
        f"已放下取消的记号：{args.batch_id}；在途的请求照常做完，其余的任务不再发出\n"
    )
    return EXIT_OK


# -----------------------------------------------------------------------------
# list、show、source


def _configure_list(parser: argparse.ArgumentParser) -> None:
    """`list` 的参数：按批次、状态与开始时刻筛选，以及 `--json`。"""
    parser.add_argument("--batch", help="只列这一批")
    parser.add_argument("--state", choices=LIFE_STATES, help="只列这种状态的图")
    parser.add_argument(
        "--since", type=_since, help="只列开始时刻不早于它的图，ISO 8601"
    )
    _add_json_option(parser)


def _image_size(record: ImageRecord) -> str:
    """一张图的宽高写成“宽x高”；没有图片时写“-”。"""
    if record.image is None:
        return "-"
    return f"{record.image.width}x{record.image.height}"


def _cmd_list(args: argparse.Namespace, roots: Roots) -> int:
    """按批次号与编号的先后列出图，可以按批次、状态与时刻筛选。"""
    library = Library(roots.data_dir)
    records = [
        record
        for record in library.iter_images()
        if (args.batch is None or record.batch_id == args.batch)
        and (args.state is None or life_state(record) == args.state)
        and (
            args.since is None
            or datetime.fromisoformat(record.started_at) >= args.since
        )
    ]
    if args.json:
        _write_json([_record_json(record) for record in records])
        return EXIT_OK
    for record in records:
        sys.stdout.write(
            f"{record.id}  {life_state(record)}  {record.task_name}  "
            f"{_image_size(record)}  {record.started_at}\n"
        )
    return EXIT_OK


def _describe_record(record: ImageRecord) -> str:
    """一张图的记录写成给人读的文本。"""
    state = f"{record.state}，{life_state(record)}"
    if record.error is not None:
        state += f"；{record.error.category.value}：{record.error.message}"
    if record.image is None:
        image = "-"
    else:
        image = (
            f"{record.image.width}x{record.image.height}，{record.image.mode}，"
            f"{_size_text(record.image.bytes)}"
        )
    lines = [
        f"图号：{record.id}",
        f"任务：{record.task_name}（候选 {record.candidate}）",
        f"说明：{record.intent or '-'}",
        f"状态：{state}",
        f"图片：{image}",
        (
            f"操作：{record.operation}，画幅 {record.aspect or '-'}，"
            f"透明 {'是' if record.transparent else '否'}，发了 {record.attempts} 次"
        ),
        f"父图：{record.parent or '-'}",
    ]
    lines += [f"输入：{item.source}（{item.sha256[:12]}）" for item in record.inputs]
    lines += [f"预设：{record.prompt.preset or '-'}", "提示词：", record.prompt.full]
    lines.append(f"标记：{record.mark}")
    lines += [f"备注：{note.at}  {note.text}" for note in record.notes]
    lines += [f"导出：{item.at}  {item.path}" for item in record.exports]
    lines.append(f"开始：{record.started_at}；结束：{record.finished_at or '-'}")
    return "\n".join(lines)


def _configure_show(parser: argparse.ArgumentParser) -> None:
    """`show` 的参数：图号或批次号，以及 `--json`。"""
    parser.add_argument("ref", help="图号或批次号")
    _add_json_option(parser)


def _cmd_show(args: argparse.Namespace, roots: Roots) -> int:
    """查看一张图或一批的记录。"""
    library = Library(roots.data_dir)
    if "/" in args.ref:
        record = library.load_image(args.ref)
        if args.json:
            _write_json(_record_json(record))
        else:
            _write_text(_describe_record(record))
        return EXIT_OK
    batch = library.load_batch(args.ref)
    if args.json:
        _write_json(_batch_json(library, batch))
    else:
        _write_text(describe_batch(batch, load_images(library, batch), []))
    return EXIT_OK


def _configure_source(parser: argparse.ArgumentParser) -> None:
    """`source` 的参数：要反查的文件，以及 `--json`。"""
    parser.add_argument("file", type=Path, help="要反查的文件")
    _add_json_option(parser)


def _cmd_source(args: argparse.Namespace, roots: Roots) -> int:
    """按文件的内容摘要反查它出自哪张图：图本身或者某次导出的文件。"""
    path: Path = args.file
    try:
        data = path.read_bytes()
    except OSError:
        raise PixelgateError(ErrorCategory.INPUT_MISSING, detail=str(path)) from None
    sha256 = hashlib.sha256(data).hexdigest()
    library = Library(roots.data_dir)
    record = library.find_by_sha(sha256)
    if record is None:
        raise PixelgateError(
            ErrorCategory.NOT_FOUND, detail=f"生成库里没有与 {path} 内容相同的图"
        )
    export: ExportRecord | None = None
    if record.image is None or record.image.sha256 != sha256:
        export = [item for item in record.exports if item.sha256 == sha256][-1]
    if args.json:
        _write_json(
            {
                "id": record.id,
                "match": "image" if export is None else "export",
                "export": None if export is None else export.model_dump(mode="json"),
                "record": _record_json(record),
            }
        )
        return EXIT_OK
    lines = [f"{record.id}  {'原图' if export is None else '导出的文件'}"]
    if export is not None:
        lines.append(f"导出：{export.at}  {export.path}")
    lines += [f"任务：{record.task_name}", "提示词：", record.prompt.full]
    _write_text("\n".join(lines))
    return EXIT_OK


# -----------------------------------------------------------------------------
# view、sheet、export


def _configure_view(parser: argparse.ArgumentParser) -> None:
    """`view` 的参数：图号、输出文件，以及裁剪、底色与长边三个可选项。"""
    parser.add_argument("image_id", help="图号")
    parser.add_argument(
        "-o", "--output", type=Path, required=True, help="写出的 PNG 文件，不覆盖"
    )
    parser.add_argument(
        "--crop",
        type=float,
        nargs=4,
        metavar=("左", "上", "右", "下"),
        help="按比例坐标（0 到 1）裁出的局部，保持原始的分辨率",
    )
    parser.add_argument(
        "--background", help="合成到这个底色上：颜色名、#rrggbb 或 checker"
    )
    parser.add_argument("--max-edge", type=_positive_int, help="长边超过它时缩小")


def _cmd_view(args: argparse.Namespace, roots: Roots) -> int:
    """把一张图的视图写成 PNG 文件，并打印尺寸与透明通道的统计。"""
    library = Library(roots.data_dir)
    data = library.image_bytes(args.image_id)
    crop: CropBox | None = None
    if args.crop is not None:
        left, top, right, bottom = args.crop
        crop = (left, top, right, bottom)
    view = render_view(
        data, max_edge=args.max_edge, crop=crop, background=args.background
    )
    _write_output(args.output, view)
    original = decode(
        data, bad=ErrorCategory.LIBRARY_ERROR, oversize=ErrorCategory.LIBRARY_ERROR
    )
    shown = decode(
        view, bad=ErrorCategory.INTERNAL_ERROR, oversize=ErrorCategory.INTERNAL_ERROR
    )
    _write_text(
        f"{args.output}：{shown.width}x{shown.height}\n"
        f"{args.image_id}：{original.width}x{original.height}，{original.mode}；"
        f"{alpha_text(data)}"
    )
    return EXIT_OK


def _configure_sheet(parser: argparse.ArgumentParser) -> None:
    """`sheet` 的参数：一个批次号或者几个图号，以及输出文件。"""
    parser.add_argument(
        "refs",
        nargs="+",
        help="一个批次号给出这一批的总览图；一个或几个图号拼成对照图",
    )
    parser.add_argument(
        "-o", "--output", type=Path, required=True, help="写出的 JPEG 文件，不覆盖"
    )


def _cmd_sheet(args: argparse.Namespace, roots: Roots) -> int:
    """把一批的总览图或者几张图的对照图写成 JPEG 文件。"""
    config, library, _quota = _runtime(roots)
    refs: Sequence[str] = args.refs
    if len(refs) == 1 and "/" not in refs[0]:
        sheet = batch_sheet(library, refs[0], font_path=config.sheet_font)
        _write_output(args.output, sheet)
        _write_text(f"{args.output}：批次 {refs[0]} 的总览图")
        return EXIT_OK
    if len(refs) > _COMPARE_MAX:
        raise PixelgateError(
            ErrorCategory.REQUEST_INVALID,
            detail=f"对照图至多 {_COMPARE_MAX} 张",
        )
    records = [library.load_image(item) for item in refs]
    tiles = [
        sheet_tile(library, f"{index:02d}", record)
        for index, record in enumerate(records, 1)
    ]
    _write_output(
        args.output, make_sheet(tiles, title=None, font_path=config.sheet_font)
    )
    lines = [f"{args.output}：对照图，从左到右、从上到下依次是："]
    lines += [
        f"{index:02d}  {record.id}  {record.task_name}"
        for index, record in enumerate(records, 1)
    ]
    _write_text("\n".join(lines))
    return EXIT_OK


def _configure_export(parser: argparse.ArgumentParser) -> None:
    """`export` 的参数：图号、目标，以及格式与长边两个可选项。"""
    parser.add_argument("image_id", help="图号")
    parser.add_argument(
        "target",
        type=Path,
        help="目标文件；是已有的目录时写成其中的 <批次号>-<编号>.<后缀>",
    )
    parser.add_argument(
        "--format",
        choices=tuple(_EXPORT_SUFFIXES),
        help="转成这种格式；不给时保持原样，给了 --max-edge 时写成 PNG",
    )
    parser.add_argument("--max-edge", type=_positive_int, help="长边超过它时缩小")


def _cmd_export(args: argparse.Namespace, roots: Roots) -> int:
    """把一张图写到目标，并把导出的去处与摘要记进这张图的记录。

    目标只多出图片一个文件；目标已经存在时报 `library_error`，不改动它。
    """
    library = Library(roots.data_dir)
    data = library.image_bytes(args.image_id)
    if args.format is None and args.max_edge is None:
        out = data
        decoded = decode(
            data, bad=ErrorCategory.LIBRARY_ERROR, oversize=ErrorCategory.LIBRARY_ERROR
        )
        suffix = SUFFIXES[decoded.format]
    else:
        fmt = args.format if args.format is not None else "png"
        out = convert_for_export(data, fmt=fmt, max_edge=args.max_edge)
        suffix = _EXPORT_SUFFIXES[fmt]
    target: Path = args.target
    if target.is_dir():
        target = target / f"{args.image_id.replace('/', '-')}.{suffix}"
    target = target.absolute()
    _write_output(target, out)
    library.add_export(args.image_id, target, hashlib.sha256(out).hexdigest())
    sys.stdout.write(f"{target}\n")
    return EXIT_OK


# -----------------------------------------------------------------------------
# mark、note


def _configure_mark(parser: argparse.ArgumentParser) -> None:
    """`mark` 的参数：图号、三种标记之一与可选的备注。"""
    parser.add_argument("image_id", help="图号")
    parser.add_argument(
        "mark",
        choices=_MARK_CHOICES,
        help="selected 选中，rejected 否决，candidate 候选",
    )
    parser.add_argument("--note", help="同时加一条备注")


def _cmd_mark(args: argparse.Namespace, roots: Roots) -> int:
    """改一张图的标记，可以同时加一条备注。"""
    record = Library(roots.data_dir).set_mark(args.image_id, args.mark, args.note)
    sys.stdout.write(
        f"{record.id}：标记 {record.mark}，状态 {life_state(record)}，"
        f"备注 {len(record.notes)} 条\n"
    )
    return EXIT_OK


def _configure_note(parser: argparse.ArgumentParser) -> None:
    """`note` 的参数：图号与备注的文本。"""
    parser.add_argument("image_id", help="图号")
    parser.add_argument("text", help="备注的文本")


def _cmd_note(args: argparse.Namespace, roots: Roots) -> int:
    """给一张图加一条带时刻的备注。"""
    record = Library(roots.data_dir).add_note(args.image_id, args.text)
    sys.stdout.write(f"{record.id}：备注 {len(record.notes)} 条\n")
    return EXIT_OK


# -----------------------------------------------------------------------------
# preset


def _configure_preset_name(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("name", help="预设名")


def _configure_preset_save(parser: argparse.ArgumentParser) -> None:
    """`preset save` 的参数：预设名，以及风格段、参考图与画幅三个可选项。"""
    parser.add_argument("name", help="预设名：文字、数字、下划线与连字符，至多 64 个")
    parser.add_argument("--style", help="风格段")
    parser.add_argument(
        "--reference",
        action="append",
        default=[],
        help="参考图：文件的绝对路径或者图号，可以写多次",
    )
    parser.add_argument("--aspect", help="画幅的缺省，写成 宽:高")


def _cmd_preset_list(args: argparse.Namespace, roots: Roots) -> int:
    """逐行列出预设名。"""
    del args
    for name in Library(roots.data_dir).list_presets():
        sys.stdout.write(f"{name}\n")
    return EXIT_OK


def _cmd_preset_show(args: argparse.Namespace, roots: Roots) -> int:
    """打印一个预设的各项。"""
    preset = Library(roots.data_dir).load_preset(args.name)
    lines = [f"名字：{preset.name}", f"风格段：{preset.style or '-'}"]
    lines += [f"参考图：{item}" for item in preset.references]
    lines.append(f"画幅：{preset.aspect or '-'}")
    _write_text("\n".join(lines))
    return EXIT_OK


def _cmd_preset_save(args: argparse.Namespace, roots: Roots) -> int:
    """保存一个预设；同名的预设被替换。"""
    try:
        preset = Preset(
            name=args.name,
            style=args.style,
            references=args.reference,
            aspect=args.aspect,
        )
    except ValidationError as err:
        raise PixelgateError(
            ErrorCategory.REQUEST_INVALID, detail=field_locations(err)
        ) from None
    Library(roots.data_dir).save_preset(preset)
    sys.stdout.write(f"已保存预设 {preset.name}\n")
    return EXIT_OK


def _cmd_preset_remove(args: argparse.Namespace, roots: Roots) -> int:
    """删除一个预设。"""
    Library(roots.data_dir).remove_preset(args.name)
    sys.stdout.write(f"已删除预设 {args.name}\n")
    return EXIT_OK


# -----------------------------------------------------------------------------
# usage、clean


def _configure_usage(parser: argparse.ArgumentParser) -> None:
    _add_json_option(parser)


def _cmd_usage(args: argparse.Namespace, roots: Roots) -> int:
    """窗口读数，本窗口出了几张，生成库按状态占用的空间。"""
    _config, library, quota = _runtime(roots)
    snapshot = quota.snapshot()
    disk = library.disk_usage()
    if args.json:
        _write_json(
            {
                "used_percent": snapshot.used_percent,
                "estimated": snapshot.estimated,
                "reset_at": snapshot.reset_at,
                "images_in_window": snapshot.images_in_window,
                "tokens_in_window": snapshot.tokens_in_window,
                "tokens_per_percent": quota.tokens_per_percent(),
                "disk": disk,
            }
        )
        return EXIT_OK
    percent = snapshot.used_percent or 0.0
    counted = f"{snapshot.images_in_window} 张，输出 token {snapshot.tokens_in_window}"
    if snapshot.estimated or snapshot.reset_at is None:
        lines = [
            f"已用：约 {percent:.1f}%（估算，只计本工具发出的请求，通常偏低）",
            f"最近 24 小时（窗口重置过时从重置算起）：{counted}",
        ]
    else:
        lines = [
            f"已用：{percent:.0f}%，{local_time(snapshot.reset_at)} 重置",
            f"本窗口：{counted}",
        ]
    occupied = "，".join(
        f"{label} {_size_text(disk.get(key, 0))}" for key, label in _DISK_LABELS.items()
    )
    lines.append(f"生成库占用：{occupied}")
    _write_text("\n".join(lines))
    return EXIT_OK


def _configure_clean(parser: argparse.ArgumentParser) -> None:
    """`clean` 的参数：两个期限与 `--apply`。"""
    parser.add_argument(
        "--older-than",
        type=_days,
        default=CLEAN_AFTER_DAYS,
        help=f"候选与否决的图早于这么多天时删除，缺省 {CLEAN_AFTER_DAYS}",
    )
    parser.add_argument(
        "--failed-older-than",
        type=_days,
        default=CLEAN_FAILED_AFTER_DAYS,
        help=f"失败的图早于这么多天时删除，缺省 {CLEAN_FAILED_AFTER_DAYS}",
    )
    parser.add_argument(
        "--apply", action="store_true", help="真的删除；不给时只预演，不删除任何文件"
    )


def _cmd_clean(args: argparse.Namespace, roots: Roots) -> int:
    """预演或执行一次清理，列出要删除的图与输入图。"""
    library = Library(roots.data_dir)
    plan = library.plan_clean(
        older_than_days=args.older_than,
        failed_older_than_days=args.failed_older_than,
    )
    head = "已删除" if args.apply else "预演，将删除"
    if args.apply:
        library.apply_clean(plan)
    counts = f"{len(plan.images)} 张图、{len(plan.inputs)} 张输入图"
    lines = [
        f"{head} {counts}，共 {_size_text(plan.bytes)}",
        f"{plan.preset_kept} 张图因为被风格预设引用而保留（父图与参考图一并保留）",
    ]
    lines += plan.images
    lines += plan.inputs
    if not args.apply and (plan.images or plan.inputs):
        lines.append("带 --apply 才真的删除")
    _write_text("\n".join(lines))
    return EXIT_OK


# -----------------------------------------------------------------------------
# authorize、guide


def _configure_authorize(parser: argparse.ArgumentParser) -> None:
    """`authorize` 的参数：授权的种类、张数的上限与一句用途。"""
    parser.add_argument(
        "kind",
        choices=("large", "credits"),
        help="large：随后的一次大额提交，一小时之内有效；credits：到本窗口重置为止",
    )
    parser.add_argument("images", type=_positive_int, help="张数的上限")
    parser.add_argument("reason", help="一句用途")


def _cmd_authorize(args: argparse.Namespace, roots: Roots) -> int:
    """在交互的终端里键入确认之后发放授权。

    用途为空、标准输入不是终端时报 `request_invalid`（退出码 2），都在键入确认之前；
    键入的不是确认词时不发放，退出码 1。
    """
    if not args.reason.strip():
        raise PixelgateError(ErrorCategory.REQUEST_INVALID, detail="用途不能为空")
    if not sys.stdin.isatty():
        raise PixelgateError(
            ErrorCategory.REQUEST_INVALID,
            detail="authorize 只在交互的终端里运行，需要键入确认",
        )
    _config, _library, quota = _runtime(roots)
    sys.stderr.write(
        f"将发放 {args.kind} 授权：至多 {args.images} 张，用途“{args.reason}”。"
        f"确认请键入 {CONFIRM_WORD}："
    )
    sys.stderr.flush()
    if sys.stdin.readline().strip() != CONFIRM_WORD:
        sys.stderr.write("没有确认，没有发放授权\n")
        return EXIT_FAILURE
    grant = quota.grant(args.kind, args.images, args.reason)
    sys.stdout.write(
        f"已发放 {grant.kind} 授权：至多 {grant.images} 张，"
        f"用途“{grant.reason}”，{local_time(grant.expires_at)} 失效\n"
    )
    return EXIT_OK


def _configure_guide(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("topic", nargs="?", help="主题；不给时列出全部主题")


def _cmd_guide(args: argparse.Namespace, roots: Roots) -> int:
    """打印一个主题的指南；不给主题时列出主题。"""
    from pixelgate import server  # noqa: PLC0415  只有 serve 与 guide 用到，导入 mcp 要 0.4 秒

    del roots
    if args.topic is None:
        _write_text(server.guide_index())
    else:
        _write_text(server.read_guide(args.topic))
    return EXIT_OK


# -----------------------------------------------------------------------------
# 解析与入口


# 由 _Command 与各个处理函数、参数函数组成，所以排在它们之后。
#: 子命令的名字、说明、处理函数与参数；`preset` 带二级命令。
_COMMANDS: dict[str, _Command] = {
    "init": _Command(
        "建立本机配置目录与数据根，写出配置模板；已有的配置不覆盖", _cmd_init
    ),
    "check": _Command("校验配置与各个根，通过时打印 ok", _cmd_check),
    "serve": _Command("经 stdio 运行 MCP 服务", _cmd_serve),
    "run": _Command(
        "提交一批任务并等到出完，文件是 TOML 或 JSON", _cmd_run, _configure_run
    ),
    "status": _Command(
        "查看一批，或者全部还没有出完的批次", _cmd_status, _configure_status
    ),
    "cancel": _Command("取消一批", _cmd_cancel, _configure_cancel),
    "list": _Command("按时间、状态、批次列出图", _cmd_list, _configure_list),
    "show": _Command("查看一张图或一批的记录", _cmd_show, _configure_show),
    "source": _Command("按文件的内容反查它出自哪张图", _cmd_source, _configure_source),
    "view": _Command("把一张图的视图写成 PNG 文件", _cmd_view, _configure_view),
    "sheet": _Command(
        "把一批的总览图或几张图的对照图写成 JPEG 文件", _cmd_sheet, _configure_sheet
    ),
    "mark": _Command("改一张图的标记", _cmd_mark, _configure_mark),
    "note": _Command("给一张图加备注", _cmd_note, _configure_note),
    "export": _Command(
        "把一张图导出到目标，不覆盖已有的文件", _cmd_export, _configure_export
    ),
    "preset": _Command(
        "管理风格预设",
        children={
            "list": _Command("列出预设", _cmd_preset_list),
            "show": _Command("查看一个预设", _cmd_preset_show, _configure_preset_name),
            "save": _Command(
                "保存一个预设，同名的被替换", _cmd_preset_save, _configure_preset_save
            ),
            "remove": _Command(
                "删除一个预设", _cmd_preset_remove, _configure_preset_name
            ),
        },
    ),
    "usage": _Command(
        "窗口读数、本窗口出了几张、生成库占用的空间", _cmd_usage, _configure_usage
    ),
    "clean": _Command("清理生成库，缺省只预演", _cmd_clean, _configure_clean),
    "authorize": _Command(
        "发放大额或 credits 的授权，只在交互的终端里运行",
        _cmd_authorize,
        _configure_authorize,
    ),
    "guide": _Command("打印指南", _cmd_guide, _configure_guide),
}


def _add_root_options(parser: argparse.ArgumentParser) -> None:
    """给一个子命令加上三个根的选项。"""
    group = parser.add_argument_group("根的位置")
    group.add_argument("--config-dir", type=Path, help="本机配置目录")
    group.add_argument("--data-dir", type=Path, help="数据根（生成库）")
    group.add_argument("--state-dir", type=Path, help="状态目录")


def _add_commands(
    parent: argparse.ArgumentParser, commands: dict[str, _Command], dest: str
) -> None:
    """把一张子命令表加到解析器上；叶子命令带三个根的选项并登记处理函数。"""
    subparsers = parent.add_subparsers(dest=dest, required=True, metavar="命令")
    for name, command in commands.items():
        sub = subparsers.add_parser(
            name, help=command.summary, description=command.summary
        )
        if command.children:
            _add_commands(sub, command.children, f"{dest}_{name}")
            continue
        if command.configure is not None:
            command.configure(sub)
        _add_root_options(sub)
        sub.set_defaults(handler=command.handler)


def _exit_code(exc: SystemExit) -> int:
    """把 argparse 退出时的代码换成本工具的退出码。"""
    if exc.code is None:
        return EXIT_OK
    if isinstance(exc.code, int):
        return exc.code
    return EXIT_USAGE


def build_parser() -> argparse.ArgumentParser:
    """构造命令行的解析器。"""
    parser = argparse.ArgumentParser(
        prog="pixelgate",
        description="经本机回环网关调用订阅图像后端的出图工具箱",
    )
    _add_commands(parser, _COMMANDS, "command")
    return parser


def main(argv: list[str] | None = None) -> int:
    """命令行的主函数。

    参数
    ----------
    argv : list[str] | None
        参数表，不含程序名；None 时取 `sys.argv[1:]`。

    返回
    ----------
    int
        退出码：0 成功，1 运行失败，2 用法或配置错误。

    说明
    ----------
    业务异常写成错误输出的一行 `<类别>: <说明>`；其余的异常按 `internal_error` 报告，
    错误输出只写异常的类名，回溯写进日志。

    解析参数之后配置一次日志：WARNING 以上写到错误输出，带时刻、级别与模块名。根日志器
    已经有处理器时不改动它。
    """
    parser = build_parser()
    try:
        args = parser.parse_args(argv)
    except SystemExit as exc:
        return _exit_code(exc)
    logging.basicConfig(stream=sys.stderr, level=_LOG_LEVEL, format=_LOG_FORMAT)
    roots = resolve_roots(
        config_dir=args.config_dir, data_dir=args.data_dir, state_dir=args.state_dir
    )
    handler: Handler = args.handler
    try:
        return handler(args, roots)
    except PixelgateError as err:
        sys.stderr.write(f"{err.category.value}: {err.message_safe}\n")
        return EXIT_USAGE if err.category in _USAGE_CATEGORIES else EXIT_FAILURE
    except Exception as err:
        # 入口兜底：异常的原文可能带着提示词或路径之外的内容，只进日志；错误输出里
        # 给使用者的一行只有类别与异常的类名。
        logger.exception("命令 %s 出现没有预料到的异常", args.command)
        internal = PixelgateError(ErrorCategory.INTERNAL_ERROR)
        sys.stderr.write(
            f"{internal.category.value}: {internal.message_safe}"
            f"（{type(err).__name__}）\n"
        )
        return EXIT_FAILURE
