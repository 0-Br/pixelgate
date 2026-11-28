"""图像处理：解码验真、参考图缩小、透明统计、视图、总览图、导出转码与去元数据。

一切入口都先完整解码。超出体积或像素上限的图片不解码：文件的字节数先比对，宽高与总
像素在读完文件头、解码像素之前比对。Pillow 的解压炸弹告警在像素数超过
`Image.MAX_IMAGE_PIXELS` 时发出，这里在同一个判据上直接报错，不依赖进程全局的告警过滤，
所以几个线程同时解码时不互相影响。

本模块写出的每一张图都不带元数据：保存之前清空 Pillow 读入的附加信息，PNG 只留像素与
解码必需的数据块。
"""

import io
import logging
import math
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from PIL import Image, ImageColor, ImageDraw, ImageFont, ImageOps

from pixelgate.errors import ErrorCategory, PixelgateError

logger = logging.getLogger(__name__)

#: 单个输入文件的字节上限。
MAX_INPUT_BYTES = 32 * 1024 * 1024
#: 边长与总像素的上限。
MAX_EDGE = 8192
MAX_PIXELS = 16_777_216
#: 输入图的长边超过它时缩小之后再发。
INPUT_LONG_EDGE = 2048
#: alpha 不低于它的像素计入接近不透明。
OPAQUE_ALPHA = 250
SUPPORTED_FORMATS = ("PNG", "JPEG", "WEBP")
MIME_TYPES = {"PNG": "image/png", "JPEG": "image/jpeg", "WEBP": "image/webp"}
SUFFIXES = {"PNG": "png", "JPEG": "jpg", "WEBP": "webp"}

#: 总览图的长边上限、每一格的边长上下限、JPEG 的质量与配色。
SHEET_MAX_EDGE = 2048
SHEET_CELL_MAX = 384
SHEET_CELL_MIN = 64
SHEET_QUALITY = 85
SHEET_BACKGROUND = (40, 40, 40)
SHEET_FAILED = (90, 30, 30)
SHEET_TEXT = (255, 255, 255)
SHEET_LABEL_BOX = (0, 0, 0)
#: 标题栏的高度，只在给了字体与标题时出现。
SHEET_TITLE_HEIGHT = 40
#: 棋盘格的格子边长与两种颜色。
CHECKER_SIZE = 8
CHECKER_LIGHT = (204, 204, 204)
CHECKER_DARK = (153, 153, 153)
CHECKER = "checker"

#: 导出时 JPEG 与 WebP 的质量；JPEG 的透明部分合成到白底上。
EXPORT_QUALITY = 92
EXPORT_BACKGROUND = (255, 255, 255)

type ExportFormat = Literal["png", "jpeg", "webp"]
type CropBox = tuple[float, float, float, float]

#: Pillow 能直接写进 PNG、并且不需要额外信息就能还原的模式。
_PNG_MODES = frozenset({"1", "L", "LA", "RGB", "RGBA", "I", "I;16"})
_ALPHA_MODES = frozenset({"LA", "RGBA", "PA", "La", "RGBa"})


@dataclass(frozen=True, slots=True)
class Decoded:
    """一张图解码之后的格式、宽、高与色彩模式。"""

    format: str
    width: int
    height: int
    mode: str


@dataclass(frozen=True, slots=True)
class AlphaStats:
    """透明通道的统计：全透明、接近不透明与半透明的像素各占的比例，三项之和为 1。"""

    transparent: float
    opaque: float
    partial: float


@dataclass(frozen=True, slots=True)
class SheetTile:
    """总览图的一格：编号、可选的说明，以及图片的字节；没有图片时这一格写明失败。"""

    label: str
    caption: str | None
    data: bytes | None


def _open(data: bytes, *, bad: ErrorCategory, oversize: ErrorCategory) -> Image.Image:
    """完整解码一张图，返回已经载入像素的图像对象。"""
    if len(data) > MAX_INPUT_BYTES:
        raise PixelgateError(oversize, detail=f"超过 {MAX_INPUT_BYTES} 字节")
    try:
        image = Image.open(io.BytesIO(data), formats=SUPPORTED_FORMATS)
    except Image.DecompressionBombError:
        raise PixelgateError(oversize, detail="像素数触发了解压炸弹的保护") from None
    except (OSError, ValueError, SyntaxError, EOFError):
        raise PixelgateError(bad) from None
    width, height = image.size
    bomb_limit = Image.MAX_IMAGE_PIXELS
    if width > MAX_EDGE or height > MAX_EDGE:
        raise PixelgateError(oversize, detail=f"边长超过 {MAX_EDGE} 像素")
    if width * height > MAX_PIXELS:
        raise PixelgateError(oversize, detail=f"总像素超过 {MAX_PIXELS}")
    if bomb_limit is not None and width * height > bomb_limit:
        raise PixelgateError(oversize, detail="像素数触发了解压炸弹的保护")
    try:
        image.load()
    except Image.DecompressionBombError:
        raise PixelgateError(oversize, detail="像素数触发了解压炸弹的保护") from None
    except (OSError, ValueError, SyntaxError, EOFError):
        raise PixelgateError(bad) from None
    return image


def _decoded(image: Image.Image, fmt: str) -> Decoded:
    return Decoded(format=fmt, width=image.width, height=image.height, mode=image.mode)


def _has_alpha(image: Image.Image) -> bool:
    return image.mode in _ALPHA_MODES or "transparency" in image.info


def _for_saving(image: Image.Image) -> Image.Image:
    """换成可以无附加信息地写出的模式，并清空读入的附加信息。"""
    if image.mode not in _PNG_MODES:
        image = image.convert("RGBA" if _has_alpha(image) else "RGB")
    else:
        image = image.copy()
    image.info = {}
    return image


def _png_bytes(image: Image.Image) -> bytes:
    """把图写成不带元数据的 PNG 字节。"""
    buffer = io.BytesIO()
    _for_saving(image).save(buffer, format="PNG")
    return buffer.getvalue()


def _shrink(image: Image.Image, max_edge: int) -> Image.Image:
    """长边超过 `max_edge` 时按比例缩小，否则原样返回。"""
    if max(image.size) <= max_edge:
        return image
    resized = image.copy()
    resized.thumbnail((max_edge, max_edge), Image.Resampling.LANCZOS)
    return resized


def _checker(size: tuple[int, int]) -> Image.Image:
    """一张棋盘格的 RGBA 底图。"""
    board = Image.new("RGBA", size, CHECKER_LIGHT)
    draw = ImageDraw.Draw(board)
    width, height = size
    for top in range(0, height, CHECKER_SIZE):
        for left in range(
            (top // CHECKER_SIZE % 2) * CHECKER_SIZE, width, 2 * CHECKER_SIZE
        ):
            draw.rectangle(
                (left, top, left + CHECKER_SIZE - 1, top + CHECKER_SIZE - 1),
                fill=CHECKER_DARK,
            )
    return board


def _composite(image: Image.Image, background: str) -> Image.Image:
    """把图合成到底色或棋盘格上，结果没有透明通道。"""
    rgba = image.convert("RGBA")
    if background == CHECKER:
        base = _checker(rgba.size)
    else:
        try:
            colour = ImageColor.getrgb(background)
        except ValueError:
            raise PixelgateError(
                ErrorCategory.REQUEST_INVALID, detail="底色不是可以识别的颜色"
            ) from None
        base = Image.new("RGBA", rgba.size, colour)
    base.alpha_composite(rgba)
    return base.convert("RGB")


def _crop(image: Image.Image, crop: CropBox) -> Image.Image:
    """按比例坐标（左、上、右、下）裁出局部，不缩放。"""
    left, top, right, bottom = crop
    if not (0.0 <= left < right <= 1.0 and 0.0 <= top < bottom <= 1.0):
        raise PixelgateError(
            ErrorCategory.REQUEST_INVALID,
            detail="裁剪范围须满足 0 <= 左 < 右 <= 1、0 <= 上 < 下 <= 1",
        )
    width, height = image.size
    box = (
        math.floor(left * width),
        math.floor(top * height),
        max(math.ceil(right * width), math.floor(left * width) + 1),
        max(math.ceil(bottom * height), math.floor(top * height) + 1),
    )
    return image.crop(box)


def _check_edge(max_edge: int | None) -> None:
    """给出的长边须为正整数，否则抛 `request_invalid`；None 表示不缩小。"""
    if max_edge is not None and max_edge < 1:
        raise PixelgateError(ErrorCategory.REQUEST_INVALID, detail="长边须为正整数")


def _load_font(
    font_path: Path | None, size: int
) -> ImageFont.FreeTypeFont | ImageFont.ImageFont | None:
    """载入配置里的字体；没有配置或载入失败时为 None，后者记日志。"""
    if font_path is None:
        return None
    try:
        return ImageFont.truetype(str(font_path), size)
    except OSError:
        logger.warning("总览图的字体无法载入：%s，只写编号", font_path, exc_info=True)
        return None


def _tile_image(tile: SheetTile, cell: int) -> Image.Image | None:
    """一格里的图：缩到格子之内并衬在棋盘格上；无法解码时为 None。"""
    if tile.data is None:
        return None
    try:
        image = _open(
            tile.data,
            bad=ErrorCategory.INPUT_UNDECODABLE,
            oversize=ErrorCategory.INPUT_TOO_LARGE,
        )
    except PixelgateError:
        logger.warning(
            "总览图的第 %s 格无法解码，按失败显示", tile.label, exc_info=True
        )
        return None
    thumb = _shrink(image.convert("RGBA"), cell)
    return _composite(thumb, CHECKER)


def decode(data: bytes, *, bad: ErrorCategory, oversize: ErrorCategory) -> Decoded:
    """完整解码一张图并验真。

    参数
    ----------
    data : bytes
        图片的字节。
    bad : ErrorCategory
        无法解码或格式不受支持时报的类别。
    oversize : ErrorCategory
        超出体积或像素上限时报的类别。

    返回
    ----------
    Decoded
        格式（`PNG`、`JPEG` 或 `WEBP`）、宽、高与色彩模式。
    """
    image = _open(data, bad=bad, oversize=oversize)
    return _decoded(image, str(image.format))


def prepare_input(data: bytes) -> tuple[bytes, Decoded]:
    """检验一张输入图，长边超过 2048 时缩小。

    参数
    ----------
    data : bytes
        输入图的字节。

    返回
    ----------
    tuple[bytes, Decoded]
        要发出的字节与它的解码信息。没有缩小时是原来的字节；缩小时是按 EXIF 方向转正、
        不带元数据的 PNG。

    异常
    ----------
    PixelgateError
        `input_undecodable` 或 `input_too_large`。
    """
    image = _open(
        data,
        bad=ErrorCategory.INPUT_UNDECODABLE,
        oversize=ErrorCategory.INPUT_TOO_LARGE,
    )
    if max(image.size) <= INPUT_LONG_EDGE:
        return data, _decoded(image, str(image.format))
    upright = ImageOps.exif_transpose(image)
    shrunk = _shrink(upright, INPUT_LONG_EDGE)
    output = _png_bytes(shrunk)
    return output, _decoded(shrunk, "PNG")


def alpha_stats(data: bytes) -> AlphaStats | None:
    """统计透明通道。

    参数
    ----------
    data : bytes
        图片的字节。

    返回
    ----------
    AlphaStats | None
        没有透明通道时为 None。
    """
    image = _open(
        data,
        bad=ErrorCategory.INPUT_UNDECODABLE,
        oversize=ErrorCategory.INPUT_TOO_LARGE,
    )
    if not _has_alpha(image):
        return None
    histogram = image.convert("RGBA").getchannel("A").histogram()
    total = image.width * image.height
    transparent = histogram[0]
    opaque = sum(histogram[OPAQUE_ALPHA:])
    return AlphaStats(
        transparent=transparent / total,
        opaque=opaque / total,
        partial=(total - transparent - opaque) / total,
    )


def alpha_text(data: bytes) -> str:
    """透明通道的统计写成一句给人与模型读的话。

    参数
    ----------
    data : bytes
        图片的字节。

    返回
    ----------
    str
        “没有透明通道”，或者“透明通道：全透明 x%，接近不透明 y%，半透明 z%”，百分比
        保留一位小数。
    """
    stats = alpha_stats(data)
    if stats is None:
        return "没有透明通道"
    return (
        f"透明通道：全透明 {stats.transparent:.1%}，"
        f"接近不透明 {stats.opaque:.1%}，半透明 {stats.partial:.1%}"
    )


def render_view(
    data: bytes,
    *,
    max_edge: int | None = None,
    crop: CropBox | None = None,
    background: str | None = None,
) -> bytes:
    """生成一张图的视图，写成不带元数据的 PNG。

    参数
    ----------
    data : bytes
        图片的字节。
    max_edge : int | None
        长边超过它时缩小。
    crop : tuple[float, float, float, float] | None
        按比例坐标（左、上、右、下）裁出的局部，保持原始的分辨率。
    background : str | None
        合成用的底色，写颜色名或 `#rrggbb`，或者 `checker` 表示棋盘格；给出时结果没有
        透明通道。

    说明
    ----------
    几项同时给出时依次裁剪、合成、缩小。

    异常
    ----------
    PixelgateError
        `request_invalid`：裁剪范围、底色或长边不合法。
    """
    _check_edge(max_edge)
    image = _open(
        data,
        bad=ErrorCategory.INPUT_UNDECODABLE,
        oversize=ErrorCategory.INPUT_TOO_LARGE,
    )
    if crop is not None:
        image = _crop(image, crop)
    if background is not None:
        image = _composite(image, background)
    if max_edge is not None:
        image = _shrink(image, max_edge)
    return _png_bytes(image)


def sheet_layout(count: int) -> tuple[int, int, int]:
    """总览图的列数、行数与每一格的边长。

    参数
    ----------
    count : int
        格数，至少为 1。

    返回
    ----------
    tuple[int, int, int]
        列数、行数与格子的边长；列数与行数之积不小于格数，长边不超过 `SHEET_MAX_EDGE`
        （不含标题栏）。
    """
    columns = math.ceil(math.sqrt(count))
    rows = math.ceil(count / columns)
    cell = max(SHEET_CELL_MIN, min(SHEET_CELL_MAX, SHEET_MAX_EDGE // columns))
    return columns, rows, cell


def make_sheet(
    tiles: Sequence[SheetTile], *, title: str | None, font_path: Path | None
) -> bytes:
    """把一批图排成带编号的网格，写成 JPEG。

    参数
    ----------
    tiles : Sequence[SheetTile]
        各格，按编号的先后排列。
    title : str | None
        标题，只在给了字体时写出。
    font_path : Path | None
        字体文件；给出时另写任务名与标题，没有时只写编号。

    返回
    ----------
    bytes
        JPEG 的字节。没有标题栏时宽高恰为 `sheet_layout` 给出的列数、行数乘以格子边长。

    说明
    ----------
    透明的图衬在棋盘格上；没有图片或者图片无法解码的格子填成暗红色并写明失败。

    异常
    ----------
    PixelgateError
        `request_invalid`：没有任何格子。
    """
    if not tiles:
        raise PixelgateError(ErrorCategory.REQUEST_INVALID, detail="总览图至少要有一格")
    columns, rows, cell = sheet_layout(len(tiles))
    label_size = max(10, cell // 10)
    font = _load_font(font_path, label_size)
    title_height = SHEET_TITLE_HEIGHT if (font is not None and title) else 0
    sheet = Image.new(
        "RGB", (columns * cell, rows * cell + title_height), SHEET_BACKGROUND
    )
    draw = ImageDraw.Draw(sheet)
    label_font = font if font is not None else ImageFont.load_default(label_size)
    if title_height and font is not None and title:
        draw.text(
            (8, 8), title, fill=SHEET_TEXT, font=_load_font(font_path, 22) or font
        )
    for index, tile in enumerate(tiles):
        left = index % columns * cell
        top = index // columns * cell + title_height
        image = _tile_image(tile, cell)
        if image is None:
            draw.rectangle(
                (left, top, left + cell - 1, top + cell - 1), fill=SHEET_FAILED
            )
            failed = "失败" if font is not None else "failed"
            draw.text(
                (left + 6, top + cell // 2), failed, fill=SHEET_TEXT, font=label_font
            )
        else:
            sheet.paste(
                image,
                (left + (cell - image.width) // 2, top + (cell - image.height) // 2),
            )
        box = draw.textbbox((left + 4, top + 4), tile.label, font=label_font)
        draw.rectangle(box, fill=SHEET_LABEL_BOX)
        draw.text((left + 4, top + 4), tile.label, fill=SHEET_TEXT, font=label_font)
        if font is not None and tile.caption:
            draw.text(
                (left + 4, top + cell - label_size - 6),
                tile.caption,
                fill=SHEET_TEXT,
                font=font,
            )
    buffer = io.BytesIO()
    sheet.save(buffer, format="JPEG", quality=SHEET_QUALITY)
    return buffer.getvalue()


def convert_for_export(
    data: bytes, *, fmt: ExportFormat, max_edge: int | None
) -> bytes:
    """把一张图转成导出的格式，不带元数据。

    参数
    ----------
    data : bytes
        图片的字节。
    fmt : {"png", "jpeg", "webp"}
        导出的格式。JPEG 没有透明通道，透明的部分合成到白底上。
    max_edge : int | None
        长边超过它时缩小。

    返回
    ----------
    bytes
        导出文件的字节。

    异常
    ----------
    PixelgateError
        `request_invalid`：长边不合法。
    """
    _check_edge(max_edge)
    image = _open(
        data,
        bad=ErrorCategory.INPUT_UNDECODABLE,
        oversize=ErrorCategory.INPUT_TOO_LARGE,
    )
    if max_edge is not None:
        image = _shrink(image, max_edge)
    if fmt == "png":
        return _png_bytes(image)
    buffer = io.BytesIO()
    if fmt == "jpeg":
        flat = (
            _composite(image, "#{:02x}{:02x}{:02x}".format(*EXPORT_BACKGROUND))
            if _has_alpha(image)
            else _for_saving(image).convert("RGB")
        )
        flat.info = {}
        flat.save(buffer, format="JPEG", quality=EXPORT_QUALITY)
    else:
        clean = _for_saving(image)
        if clean.mode not in ("RGB", "RGBA"):
            clean = clean.convert("RGBA" if _has_alpha(image) else "RGB")
        clean.save(buffer, format="WEBP", quality=EXPORT_QUALITY)
    return buffer.getvalue()


def strip_metadata(data: bytes) -> bytes:
    """去掉全部元数据，返回只含像素与解码必需数据块的 PNG。

    参数
    ----------
    data : bytes
        上游返回的图片。

    返回
    ----------
    bytes
        PNG 的字节，只有 IHDR、PLTE、tRNS、IDAT 与 IEND 几种数据块；像素与输入逐一
        相同，色彩模式不变，调色板图的透明色保留。

    异常
    ----------
    PixelgateError
        `upstream_bad_image`：无法解码或超出上限。
    """
    image = _open(
        data,
        bad=ErrorCategory.UPSTREAM_BAD_IMAGE,
        oversize=ErrorCategory.UPSTREAM_BAD_IMAGE,
    )
    transparency = image.info.get("transparency")
    clean = image.copy()
    clean.info = {}
    buffer = io.BytesIO()
    if transparency is None:
        clean.save(buffer, format="PNG")
    else:
        clean.save(buffer, format="PNG", transparency=transparency)
    return buffer.getvalue()
