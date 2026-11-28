"""图像处理：解码验真、参考图缩小、透明统计、视图、总览图、导出转码与去元数据。

测试用的图片都由代码构造。
"""

import io

import pytest
from PIL import Image, PngImagePlugin

from pixelgate import imaging
from pixelgate.errors import ErrorCategory, PixelgateError
from pixelgate.imaging import (
    SheetTile,
    alpha_stats,
    convert_for_export,
    decode,
    make_sheet,
    prepare_input,
    render_view,
    sheet_layout,
    strip_metadata,
)

BAD = ErrorCategory.INPUT_UNDECODABLE
BIG = ErrorCategory.INPUT_TOO_LARGE
#: 去元数据之后允许留下的 PNG 数据块：像素与解码必需的几种。
ESSENTIAL_CHUNKS = {"IHDR", "PLTE", "tRNS", "IDAT", "IEND"}


def encode(image: Image.Image, fmt: str = "PNG", **params: object) -> bytes:
    buffer = io.BytesIO()
    image.save(buffer, format=fmt, **params)
    return buffer.getvalue()


def png(width: int = 16, height: int = 12, mode: str = "RGB") -> bytes:
    return encode(Image.new(mode, (width, height)))


def open_image(data: bytes) -> Image.Image:
    image = Image.open(io.BytesIO(data))
    image.load()
    return image


def png_chunks(data: bytes) -> list[str]:
    """按顺序列出 PNG 的数据块类型。"""
    assert data[:8] == b"\x89PNG\r\n\x1a\n"
    position, types = 8, []
    while position < len(data):
        length = int.from_bytes(data[position : position + 4], "big")
        types.append(data[position + 4 : position + 8].decode("latin-1"))
        position += 12 + length
    return types


def gradient(mode: str, width: int = 20, height: int = 10) -> Image.Image:
    """每个像素都不同的图，透明通道也从 0 渐变到 255。"""
    image = Image.new("RGBA", (width, height))
    pixels = [
        (x * 12 % 256, y * 25 % 256, (x + y) * 7 % 256, (x * height + y) % 256)
        for y in range(height)
        for x in range(width)
    ]
    image.putdata(pixels)
    return image.convert(mode)


def with_metadata(image: Image.Image) -> bytes:
    """带文本块、溯源记录式的附加块、色彩配置、EXIF 与分辨率的 PNG。"""
    info = PngImagePlugin.PngInfo()
    info.add_text("Software", "generator")
    info.add_itxt("Comment", "带中文的说明", zip=True)
    info.add(b"caBX", b"provenance-manifest")
    exif = Image.Exif()
    exif[0x0131] = "tool"
    return encode(
        image,
        pnginfo=info,
        icc_profile=b"placeholder-profile",
        exif=exif.tobytes(),
        dpi=(72, 72),
    )


# -----------------------------------------------------------------------------
# 解码验真


@pytest.mark.parametrize(
    ("fmt", "expected"), [("PNG", "PNG"), ("JPEG", "JPEG"), ("WEBP", "WEBP")]
)
def test_decode_supported_formats(fmt: str, expected: str) -> None:
    decoded = decode(encode(Image.new("RGB", (9, 7)), fmt), bad=BAD, oversize=BIG)
    assert (decoded.format, decoded.width, decoded.height) == (expected, 9, 7)
    assert decoded.mode == "RGB"


@pytest.mark.parametrize("fmt", ["GIF", "BMP", "TIFF"])
def test_decode_rejects_unsupported_format(fmt: str) -> None:
    with pytest.raises(PixelgateError) as caught:
        decode(encode(Image.new("RGB", (4, 4)), fmt), bad=BAD, oversize=BIG)
    assert caught.value.category is BAD


def test_decode_rejects_garbage() -> None:
    with pytest.raises(PixelgateError) as caught:
        decode(b"not an image at all", bad=BAD, oversize=BIG)
    assert caught.value.category is BAD


def test_decode_rejects_truncated() -> None:
    data = encode(gradient("RGB", 64, 64))
    with pytest.raises(PixelgateError) as caught:
        decode(data[: len(data) // 2], bad=BAD, oversize=BIG)
    assert caught.value.category is BAD


def test_decode_uses_caller_categories() -> None:
    with pytest.raises(PixelgateError) as caught:
        decode(
            b"junk",
            bad=ErrorCategory.UPSTREAM_BAD_IMAGE,
            oversize=ErrorCategory.UPSTREAM_BAD_IMAGE,
        )
    assert caught.value.category is ErrorCategory.UPSTREAM_BAD_IMAGE


def test_decode_rejects_long_edge() -> None:
    with pytest.raises(PixelgateError) as caught:
        decode(png(imaging.MAX_EDGE + 1, 1, "L"), bad=BAD, oversize=BIG)
    assert caught.value.category is BIG


def test_decode_accepts_edge_at_limit() -> None:
    decoded = decode(png(imaging.MAX_EDGE, 1, "L"), bad=BAD, oversize=BIG)
    assert decoded.width == imaging.MAX_EDGE


def test_decode_rejects_total_pixels() -> None:
    side = 4097  # 4097 * 4097 超过 16777216
    with pytest.raises(PixelgateError) as caught:
        decode(png(side, side, "L"), bad=BAD, oversize=BIG)
    assert caught.value.category is BIG


def test_decode_rejects_file_size() -> None:
    data = b"\x89PNG\r\n\x1a\n" + bytes(imaging.MAX_INPUT_BYTES)
    with pytest.raises(PixelgateError) as caught:
        decode(data, bad=BAD, oversize=BIG)
    assert caught.value.category is BIG


@pytest.mark.filterwarnings("ignore::PIL.Image.DecompressionBombWarning")
def test_decompression_bomb_warning_is_an_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # 12x12 = 144 像素：超过上限 100 而不到两倍，Pillow 只发告警，不抛异常。
    monkeypatch.setattr(Image, "MAX_IMAGE_PIXELS", 100)
    with pytest.raises(PixelgateError) as caught:
        decode(png(12, 12), bad=BAD, oversize=BIG)
    assert caught.value.category is BIG


def test_decompression_bomb_error_is_oversize(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(Image, "MAX_IMAGE_PIXELS", 100)
    with pytest.raises(PixelgateError) as caught:
        decode(png(30, 30), bad=BAD, oversize=BIG)
    assert caught.value.category is BIG


# -----------------------------------------------------------------------------
# 参考图的缩小


def test_prepare_input_keeps_small_image_bytes() -> None:
    data = encode(Image.new("RGB", (imaging.INPUT_LONG_EDGE, 100)), "JPEG")
    sent, decoded = prepare_input(data)
    assert sent == data
    assert decoded.format == "JPEG"


def test_prepare_input_shrinks_long_edge() -> None:
    data = png(imaging.INPUT_LONG_EDGE + 400, 1000)
    sent, decoded = prepare_input(data)
    assert decoded.format == "PNG"
    assert max(decoded.width, decoded.height) == imaging.INPUT_LONG_EDGE
    reopened = open_image(sent)
    assert reopened.size == (decoded.width, decoded.height)
    assert reopened.format == "PNG"


def test_prepare_input_shrinks_portrait() -> None:
    _sent, decoded = prepare_input(png(500, 3000))
    assert decoded.height == imaging.INPUT_LONG_EDGE
    assert decoded.width < decoded.height


def test_prepare_input_rejects_with_input_categories() -> None:
    with pytest.raises(PixelgateError) as caught:
        prepare_input(b"junk")
    assert caught.value.category is ErrorCategory.INPUT_UNDECODABLE


# -----------------------------------------------------------------------------
# 透明统计


def test_alpha_stats_none_without_alpha() -> None:
    assert alpha_stats(png(mode="RGB")) is None


def test_alpha_stats_counts_three_kinds() -> None:
    image = Image.new("RGBA", (10, 1))
    alphas = [0, 0, 0, 0, 100, 249, 250, 251, 255, 255]
    image.putdata([(1, 2, 3, alpha) for alpha in alphas])
    stats = alpha_stats(encode(image))
    assert stats is not None
    assert stats.transparent == pytest.approx(0.4)
    assert stats.partial == pytest.approx(0.2)
    assert stats.opaque == pytest.approx(0.4)


def test_alpha_stats_sum_to_one() -> None:
    stats = alpha_stats(encode(gradient("RGBA")))
    assert stats is not None
    assert stats.transparent + stats.opaque + stats.partial == pytest.approx(1.0)


def test_alpha_stats_palette_with_transparency() -> None:
    image = Image.new("P", (4, 1))
    image.putpalette([0, 0, 0, 255, 255, 255])
    image.putdata([0, 1, 1, 1])
    stats = alpha_stats(encode(image, transparency=0))
    assert stats is not None
    assert stats.transparent == pytest.approx(0.25)
    assert stats.opaque == pytest.approx(0.75)


def test_alpha_text_without_alpha() -> None:
    assert imaging.alpha_text(png(mode="RGB")) == "没有透明通道"


def test_alpha_text_lists_three_kinds() -> None:
    image = Image.new("RGBA", (10, 1))
    alphas = [0, 0, 0, 0, 100, 249, 250, 251, 255, 255]
    image.putdata([(1, 2, 3, alpha) for alpha in alphas])
    assert imaging.alpha_text(encode(image)) == (
        "透明通道：全透明 40.0%，接近不透明 40.0%，半透明 20.0%"
    )


# -----------------------------------------------------------------------------
# 视图


def test_view_shrinks_to_max_edge() -> None:
    view = open_image(render_view(png(400, 200), max_edge=100))
    assert view.size == (100, 50)


def test_view_without_options_keeps_size() -> None:
    assert open_image(render_view(png(40, 30))).size == (40, 30)


def test_crop_keeps_original_resolution() -> None:
    source = gradient("RGB", 200, 100)
    view = open_image(render_view(encode(source), crop=(0.25, 0.5, 0.75, 1.0)))
    assert view.size == (100, 50)
    assert view.tobytes() == source.crop((50, 50, 150, 100)).tobytes()


@pytest.mark.parametrize(
    "crop",
    [(0.5, 0.0, 0.5, 1.0), (-0.1, 0.0, 0.5, 1.0), (0.0, 0.0, 1.2, 1.0)],
)
def test_crop_rejects_bad_box(crop: tuple[float, float, float, float]) -> None:
    with pytest.raises(PixelgateError) as caught:
        render_view(png(), crop=crop)
    assert caught.value.category is ErrorCategory.REQUEST_INVALID


def test_composite_has_no_alpha() -> None:
    image = Image.new("RGBA", (4, 4), (255, 0, 0, 0))
    view = open_image(render_view(encode(image), background="#00ff00"))
    assert view.mode == "RGB"
    assert view.getpixel((0, 0)) == (0, 255, 0)


def test_composite_on_checker_has_no_alpha() -> None:
    view = open_image(render_view(encode(gradient("RGBA")), background="checker"))
    assert view.mode == "RGB"


def test_composite_rejects_unknown_colour() -> None:
    with pytest.raises(PixelgateError) as caught:
        render_view(png(), background="not-a-colour")
    assert caught.value.category is ErrorCategory.REQUEST_INVALID


def test_view_rejects_nonpositive_edge() -> None:
    with pytest.raises(PixelgateError) as caught:
        render_view(png(), max_edge=0)
    assert caught.value.category is ErrorCategory.REQUEST_INVALID


# -----------------------------------------------------------------------------
# 总览图


@pytest.mark.parametrize("count", [1, 2, 5, 9, 10])
def test_sheet_grid_matches_tiles(count: int) -> None:
    tiles = [
        SheetTile(label=f"{i:02d}", caption=None, data=png()) for i in range(count)
    ]
    sheet = open_image(make_sheet(tiles, title=None, font_path=None))
    columns, rows, cell = sheet_layout(count)
    assert columns * rows >= count > columns * (rows - 1)
    assert sheet.size == (columns * cell, rows * cell)
    assert sheet.format == "JPEG"


def test_sheet_with_failed_and_transparent_tiles() -> None:
    tiles = [
        SheetTile(label="01", caption="失败的任务", data=None),
        SheetTile(label="02", caption=None, data=encode(gradient("RGBA"))),
        SheetTile(label="03", caption=None, data=b"not an image"),
    ]
    sheet = open_image(make_sheet(tiles, title="一批", font_path=None))
    columns, rows, cell = sheet_layout(3)
    assert sheet.size == (columns * cell, rows * cell)
    assert sheet.mode == "RGB"


def test_sheet_long_edge_within_limit() -> None:
    tiles = [SheetTile(label=str(i), caption=None, data=None) for i in range(512)]
    sheet = open_image(make_sheet(tiles, title=None, font_path=None))
    assert max(sheet.size) <= imaging.SHEET_MAX_EDGE


def test_sheet_rejects_empty() -> None:
    with pytest.raises(PixelgateError) as caught:
        make_sheet([], title=None, font_path=None)
    assert caught.value.category is ErrorCategory.REQUEST_INVALID


# -----------------------------------------------------------------------------
# 导出转码


@pytest.mark.parametrize(
    ("fmt", "expected"), [("png", "PNG"), ("jpeg", "JPEG"), ("webp", "WEBP")]
)
def test_export_formats_decode(fmt: imaging.ExportFormat, expected: str) -> None:
    data = convert_for_export(encode(gradient("RGBA")), fmt=fmt, max_edge=None)
    decoded = decode(data, bad=BAD, oversize=BIG)
    assert decoded.format == expected
    assert (decoded.width, decoded.height) == (20, 10)


def test_export_jpeg_drops_alpha() -> None:
    data = convert_for_export(encode(gradient("RGBA")), fmt="jpeg", max_edge=None)
    assert open_image(data).mode == "RGB"


def test_export_shrinks_long_edge() -> None:
    data = convert_for_export(png(300, 150), fmt="png", max_edge=60)
    assert open_image(data).size == (60, 30)


def test_export_does_not_carry_metadata() -> None:
    data = convert_for_export(with_metadata(gradient("RGB")), fmt="png", max_edge=None)
    assert set(png_chunks(data)) <= ESSENTIAL_CHUNKS


# -----------------------------------------------------------------------------
# 去元数据


@pytest.mark.parametrize("mode", ["RGB", "RGBA", "L", "LA"])
def test_strip_metadata_keeps_pixels_and_drops_chunks(mode: str) -> None:
    source = gradient(mode)
    data = with_metadata(source)
    assert {"tEXt", "iTXt", "caBX", "iCCP", "eXIf", "pHYs"} <= set(png_chunks(data))
    stripped = strip_metadata(data)
    assert set(png_chunks(stripped)) <= ESSENTIAL_CHUNKS
    result = open_image(stripped)
    assert result.mode == open_image(data).mode
    assert result.tobytes() == open_image(data).tobytes()


def test_strip_metadata_keeps_palette_transparency() -> None:
    image = Image.new("P", (3, 1))
    image.putpalette([0, 0, 0, 10, 20, 30, 200, 100, 50])
    image.putdata([0, 1, 2])
    info = PngImagePlugin.PngInfo()
    info.add_text("Software", "generator")
    data = encode(image, transparency=1, pnginfo=info)
    stripped = strip_metadata(data)
    assert set(png_chunks(stripped)) <= ESSENTIAL_CHUNKS
    assert "tRNS" in png_chunks(stripped)
    assert (
        open_image(stripped).convert("RGBA").tobytes()
        == open_image(data).convert("RGBA").tobytes()
    )


def test_strip_metadata_rejects_garbage() -> None:
    with pytest.raises(PixelgateError) as caught:
        strip_metadata(b"junk")
    assert caught.value.category is ErrorCategory.UPSTREAM_BAD_IMAGE
