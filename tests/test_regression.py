#!/usr/bin/env python3
"""核心回归测试（对应 Issue #3 第 1 项）。

放置位置：仓库根目录下的 `tests/test_regression.py`
运行方式（在仓库根目录执行）：
    pytest -v

全部测试 PDF 均由 PyMuPDF 在 pytest 临时目录动态合成，无需向仓库提交二进制样例文件。
"""
import struct
import sys
from pathlib import Path

import pytest
import pymupdf

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS_DIR = ROOT / "scripts"
if SCRIPTS_DIR.is_dir() and str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import clean_pdf
import pdf_to_images
import rebuild_from_images
import strip_watermark_layer


def _add_rgb_image_xobject(doc: pymupdf.Document, w: int, h: int,
                           rgb: tuple[int, int, int]) -> int:
    """在 PDF 中创建一个纯色 RGB Image XObject，返回其 xref。"""
    raw = bytes(rgb) * (w * h)
    xref = doc.get_new_xref()
    doc.update_object(
        xref,
        f"<</Type /XObject /Subtype /Image /Width {w} /Height {h} "
        f"/ColorSpace /DeviceRGB /BitsPerComponent 8>>",
    )
    doc.update_stream(xref, raw, compress=True)
    return xref


def _add_1bit_mask_xobject(doc: pymupdf.Document, w: int, h: int) -> int:
    """创建一个 1-bit（bpc=1）黑色位图 XObject，模拟 MRC/导图压缩件的文字块。"""
    row_bytes = (w + 7) // 8
    raw = b"\x00" * (row_bytes * h)
    xref = doc.get_new_xref()
    doc.update_object(
        xref,
        f"<</Type /XObject /Subtype /Image /Width {w} /Height {h} "
        f"/ColorSpace /DeviceGray /BitsPerComponent 1>>",
    )
    doc.update_stream(xref, raw, compress=True)
    return xref


def _append_overlay_stream(doc: pymupdf.Document, page: pymupdf.Page,
                           img_name: str, img_xref: int,
                           stream_bytes: bytes) -> int:
    """将指定图片挂入页面 /Resources/XObject，并在 /Contents 末尾追加独立绘制流。"""
    xobj_key = doc.xref_get_key(page.xref, "Resources/XObject")
    if xobj_key[0] == "dict":
        inner = xobj_key[1].strip()[2:-2].strip()
        new_dict = f"<<{inner} /{img_name} {img_xref} 0 R>>"
        doc.xref_set_key(page.xref, "Resources/XObject", new_dict)
    elif xobj_key[0] == "xref":
        dict_xref = int(xobj_key[1].split()[0])
        inner = doc.xref_object(dict_xref, compressed=False).strip()[2:-2].strip()
        doc.update_object(dict_xref, f"<<{inner} /{img_name} {img_xref} 0 R>>")
    else:
        doc.xref_set_key(
            page.xref, "Resources/XObject", f"<</{img_name} {img_xref} 0 R>>"
        )

    old_contents = list(page.get_contents())
    cx = doc.get_new_xref()
    doc.update_object(cx, "<<>>")
    doc.update_stream(cx, stream_bytes, compress=True)
    refs = " ".join(f"{ref} 0 R" for ref in [*old_contents, cx])
    doc.xref_set_key(page.xref, "Contents", f"[{refs}]")
    return cx


def _make_jpeg_with_metadata(w: int = 32, h: int = 32) -> bytes:
    """生成带 APP1(EXIF)、COM 注释及连续 0xFF 填充字节的合法 JPEG。"""
    pix = pymupdf.Pixmap(pymupdf.csRGB, pymupdf.IRect(0, 0, w, h), False)
    pix.set_rect(pix.irect, (180, 120, 60))
    base = pix.tobytes("jpeg")
    assert base[:2] == b"\xff\xd8"
    # 故意在 APP1 前插入多余的 0xFF 填充字节，覆盖解析器边界
    app1 = b"\xff\xff\xe1" + struct.pack(">H", 10) + b"Exif\x00\x00TEST"
    com = b"\xff\xfe" + struct.pack(">H", 8) + b"KM_DEV"
    return base[:2] + app1 + com + base[2:]


# ---------------------------------------------------------------------------
# 1. 路线 D：多页重复角标水印剥离 + 单页正常插图保护 + 已清理文件复跑幂等性
# ---------------------------------------------------------------------------

def test_route_d_strips_repeated_badge_and_keeps_single_page_figure(tmp_path):
    """多页重复角标应被剥离；仅在单页出现的短流插图不应被误删。"""
    src = tmp_path / "book_with_badge.pdf"
    dst = tmp_path / "book_clean.pdf"

    doc = pymupdf.open()
    wm_xref = _add_rgb_image_xobject(doc, 60, 20, (255, 0, 0))
    fig_xref = _add_rgb_image_xobject(doc, 100, 80, (0, 128, 255))

    for idx in range(5):
        page = doc.new_page(width=595, height=842)
        page.insert_text((72, 100), f"Page {idx + 1} main body text.")
        # 5/5 页都追加相同右下角角标（故意混用 80 与 80.0 测试浮点归一化）
        w_str = b"80.0" if idx % 2 == 0 else b"80"
        wm_stream = b"q " + w_str + b" 0 0 24 480 20 cm /ImWM Do Q"
        _append_overlay_stream(doc, page, "ImWM", wm_xref, wm_stream)
        # 仅第 1 页追加一张正常插图（1/5 = 20% < 默认 min_pages=0.5）
        if idx == 0:
            fig_stream = b"q 120 0 0 90 100 300 cm /ImFig Do Q"
            _append_overlay_stream(doc, page, "ImFig", fig_xref, fig_stream)

    doc.save(src)
    doc.close()

    # 剥离执行应成功
    assert strip_watermark_layer.strip(str(src), str(dst), min_pages=0.5) is True
    assert dst.exists()

    # 检查输出：所有页正文文字仍在，水印不再出现，第 1 页正常插图仍在
    cleaned = pymupdf.open(dst)
    assert cleaned.page_count == 5
    for idx, page in enumerate(cleaned):
        assert f"Page {idx + 1} main body text." in page.get_text("text")
    layers_after = strip_watermark_layer.find_layers(cleaned)
    # 仅剩第 1 页的零星插图（出现 1 页），水印图层彻底消失
    assert len(layers_after) == 1
    only_pages = next(iter(layers_after.values()))
    assert len(only_pages) == 1 and only_pages[0][0] == 1
    cleaned.close()

    # 对已清理文件复跑 strip：应识别无候选并放弃改动（返回 False）
    dst2 = tmp_path / "book_clean_twice.pdf"
    assert strip_watermark_layer.strip(str(dst), str(dst2), min_pages=0.5) is False
    assert not dst2.exists()

    # 对已清理文件复跑 inspect：不应报错
    strip_watermark_layer.inspect(str(dst), min_pages=0.5)


def test_route_d_regex_and_ops_edge_cases():
    """验证无空格粘连、含 * 对象名、块内 gs 与非法操作符拦截。"""
    s_ok1 = b"Q q /gs0 gs q 100.0 0 0 50 400 20 cm/Im-1.a Do Q Q"
    m1 = list(strip_watermark_layer.DRAW_BLOCK.finditer(s_ok1))
    assert len(m1) == 1 and m1[0].group(3) == b"Im-1.a"
    assert strip_watermark_layer._extract_ops(s_ok1) <= strip_watermark_layer.ALLOWED_OPS

    s_ok2 = b"q /gs1 gs +80 0 0 .5 10 20 cm /Img* Do Q"
    m2 = list(strip_watermark_layer.DRAW_BLOCK.finditer(s_ok2))
    assert len(m2) == 1 and m2[0].group(3) == b"Img*"
    assert strip_watermark_layer._extract_ops(s_ok2) <= strip_watermark_layer.ALLOWED_OPS

    # 含正文文字绘制操作符 BT/Tf（即便粘连 /F1）必须被拦截
    s_bad = b"q 100 0 0 50 400 20 cm/Im1 Do BT/F1 12 Tf Q"
    assert not (
        strip_watermark_layer._extract_ops(s_bad) <= strip_watermark_layer.ALLOWED_OPS
    )


# ---------------------------------------------------------------------------
# 2. 路线 A：「白纸底图 + 1-bit 位图文字块」保命保护 + /Rotate 90 非等比底图
# ---------------------------------------------------------------------------

def test_route_a_preserves_white_bg_plus_1bit_text_mask(tmp_path):
    """主图铺满但伴生 1-bit 位图文字块时，必须判定 complex 并原样保留，不能洗成白页。"""
    src = tmp_path / "mrc_1bit.pdf"
    dst = tmp_path / "mrc_1bit_out.pdf"

    doc = pymupdf.open()
    page = doc.new_page(width=595, height=842)
    bg_xref = _add_rgb_image_xobject(doc, 100, 140, (255, 255, 255))
    mask_xref = _add_1bit_mask_xobject(doc, 200, 60)

    # 先铺满白纸底图，再叠加 1-bit 黑色文字块
    _append_overlay_stream(doc, page, "ImBG", bg_xref, b"q 595 0 0 842 0 0 cm /ImBG Do Q")
    _append_overlay_stream(doc, page, "ImTxt", mask_xref, b"q 400 0 0 120 80 500 cm /ImTxt Do Q")
    doc.save(src)
    doc.close()

    check = pymupdf.open(src)
    plan = rebuild_from_images.plan_page(check[0], dominant_min=0.9)
    check.close()
    assert plan["mode"] == "complex"
    assert "1-bit" in plan.get("reason", "")

    stats = rebuild_from_images.build(str(src), str(dst), dominant_min=0.9, verbose=False)
    assert stats["rebuilt"] == 0 and stats["copied"] == 1

    # 验证输出页仍有黑色像素（文字块未被丢弃成纯白页）
    out = pymupdf.open(dst)
    pix = out[0].get_pixmap(dpi=72, alpha=False, colorspace=pymupdf.csGRAY)
    dark_ratio = sum(1 for v in pix.samples if v < 50) / len(pix.samples)
    out.close()
    assert dark_ratio > 0.05


def test_route_a_preserves_rotation_and_non_uniform_aspect(tmp_path):
    """/Rotate=90 页面及非等比拉伸底图重建后应保留旋转与完整铺满尺寸。"""
    src = tmp_path / "rotated_stretched.pdf"
    dst = tmp_path / "rotated_stretched_out.pdf"

    # 正方形图片拉伸铺满 400x600 页面，并设置页面旋转 90°
    pix = pymupdf.Pixmap(pymupdf.csRGB, pymupdf.IRect(0, 0, 100, 100), False)
    pix.set_rect(pix.irect, (40, 90, 160))
    img_bytes = pix.tobytes("jpeg")

    doc = pymupdf.open()
    page = doc.new_page(width=400, height=600)
    page.insert_image(pymupdf.Rect(0, 0, 400, 600), stream=img_bytes, keep_proportion=False)
    page.set_rotation(90)
    doc.save(src)
    doc.close()

    stats = rebuild_from_images.build(str(src), str(dst), dominant_min=0.9, verbose=False)
    assert stats["rebuilt"] == 1

    out = pymupdf.open(dst)
    p = out[0]
    assert p.rotation == 90
    assert (round(p.rect.width), round(p.rect.height)) == (600, 400)
    # 确认没有被 letterbox 留出白边：渲染后像素应基本全为深蓝色
    rendered = p.get_pixmap(dpi=72, alpha=False, colorspace=pymupdf.csGRAY)
    white_ratio = sum(1 for v in rendered.samples if v > 240) / len(rendered.samples)
    out.close()
    assert white_ratio < 0.01


# ---------------------------------------------------------------------------
# 3. 路线 B & 工具函数：JPEG 填充字节解析、ImageXMP 清理、页码解析
# ---------------------------------------------------------------------------

def test_clean_pdf_strips_jpeg_exif_com_with_ff_padding(tmp_path):
    """验证 strip_jpeg_bytes 及 clean_pdf 能彻底剥除带 0xFF 填充字节的 EXIF/COM 与外壳元数据。"""
    src = tmp_path / "dirty_meta.pdf"
    dst = tmp_path / "clean_meta.pdf"

    dirty_jpeg = _make_jpeg_with_metadata()
    cleaned_bytes, removed = clean_pdf.strip_jpeg_bytes(dirty_jpeg)
    assert removed == ["APP1", "COM"]
    assert clean_pdf.strip_jpeg_bytes(cleaned_bytes)[1] == []

    doc = pymupdf.open()
    page = doc.new_page(width=300, height=300)
    page.insert_image(pymupdf.Rect(0, 0, 300, 300), stream=dirty_jpeg)
    doc.set_metadata({"author": "SecretUser", "creator": "TestTool"})
    doc.save(src)
    doc.close()

    assert clean_pdf.clean_pdf(str(src), str(dst)) is True
    assert clean_pdf.verify_with_pymupdf(str(dst)) is True


def test_parse_pages_dedupe_and_reversed_range():
    """验证 pdf_to_images.parse_pages 的反向区间、去重保序与越界过滤。"""
    assert pdf_to_images.parse_pages("3-1,2,5,5,99", 10) == [1, 2, 3, 5]
    assert pdf_to_images.parse_pages(None, 3) == [1, 2, 3]
