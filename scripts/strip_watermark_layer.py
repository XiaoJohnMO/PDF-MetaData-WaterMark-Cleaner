#!/usr/bin/env python3
"""追加图层水印剥离（路线 D）：只删"额外叠上去的那一层"，不动正文。

适用形态：正文是正常文字/位图内容，水印由制作者**在页面末尾追加一段独立内容流**
画上去，形如

    Q q /gsN gs q <a> 0 0 <d> <e> <f> cm /ImNN Do Q Q

特征很好认：流本身极短、只含一个图像 XObject 的绘制、同一组尺寸与坐标在多数页
重复出现（逐页右下角的平台角标即是）。

这类文件不能走路线 A —— 重建以"覆盖率最高的那张图即正文"为前提，遇到
"白纸底图 + 1-bit 位图文字"的压缩件会把正文整层丢掉，整册页面全变白页。

用法：
    python strip_watermark_layer.py --inspect in.pdf
    python strip_watermark_layer.py in.pdf out.pdf
    python strip_watermark_layer.py in.pdf out.pdf --min-pages 0.9
"""
import argparse
import collections
import os
import re

import pymupdf

from clean_pdf import strip_embedded_images_metadata

# 只含 q / cm / gs / Do 的一条绘制指令块（q 到 Q 内部，自身平衡）
DRAW_BLOCK = re.compile(
    rb"q\s+(?:-?[\d.]+\s+){6}cm\s*/([^\s/<>\[\]()]+)\s+Do\s+Q"
)
# 允许出现在待剥离流里的操作符白名单（去掉注释与数字/名字后剩下的 token）
ALLOWED_OPS = {b"q", b"Q", b"cm", b"gs", b"Do", b"n", b"W", b"W*", b"re"}


def _tokens(stream: bytes):
    stream = re.sub(rb"%[^\r\n]*", b" ", stream)
    return stream.split()


def _xobject_map(doc, page):
    """/ImNN -> xref 的映射（Resources/XObject 可能是间接引用）。"""
    key = doc.xref_get_key(page.xref, "Resources/XObject")
    if key[0] == "xref":
        xref = int(key[1].split()[0])
        text = doc.xref_object(xref, compressed=False)
    elif key[0] == "dict":
        text = key[1]
    else:
        return {}
    return {n: int(x) for n, x in
            re.findall(r"/([^\s/<>\[\]()]+)\s+(\d+)\s+0\s+R", text)}


def find_layers(doc):
    """扫描全部页面，返回 {签名: [(页码, 内容流 xref, 图片 xref), ...]}。

    签名 = (图片 xref, cm 六个数, 图片尺寸/位深/格式)，用于区分同页的不同图层，
    并统计同一图层在多少页重复出现。
    """
    hits = collections.defaultdict(list)
    for page in doc:
        xmap = _xobject_map(doc, page)
        for cx in page.get_contents():
            try:
                s = doc.xref_stream(cx)
            except Exception:
                continue
            if not s or len(s) > 600:
                continue
            if not DRAW_BLOCK.search(s):
                continue
            ops = {t for t in _tokens(s) if t.isalpha() or t.endswith(b"*")}
            if not ops <= ALLOWED_OPS:
                continue
            names = {m.group(1).decode() for m in DRAW_BLOCK.finditer(s)}
            if len(names) != 1:
                continue
            name = names.pop()
            img = xmap.get(name)
            if img is None:
                continue
            geo = DRAW_BLOCK.search(s).group(0).split()
            nums = tuple(geo[1:7])
            sig = (img, nums, _img_size(doc, img))
            hits[sig].append((page.number + 1, cx, img))
    return hits


def _img_size(doc, xref):
    try:
        info = doc.extract_image(xref)
        return (info["width"], info["height"], info["bpc"], info["ext"])
    except Exception:
        return (0, 0, 0, "?")


def inspect(src, min_pages):
    doc = pymupdf.open(src)
    n = doc.page_count
    print(f"文件: {os.path.basename(src)}  页数: {n}  "
          f"大小: {os.path.getsize(src) / 1048576:.1f}MB")
    layers = find_layers(doc)
    if not layers:
        print("未发现追加图层水印")
        doc.close()
        return
    for (img, nums, size), pages in sorted(
            layers.items(), key=lambda kv: -len(kv[1])):
        cover = len(pages) / n
        flag = "候选" if cover >= min_pages else "零星（不动）"
        print(f"\n  图片 xref{img}  {size[0]}x{size[1]}px {size[3]}  "
              f"出现 {len(pages)}/{n} 页 ({cover * 100:.0f}%)  [{flag}]")
        print(f"  几何 cm={b' '.join(nums).decode()}  "
              f"→ 位于({float(nums[4]):.0f},{float(nums[5]):.0f}) "
              f"尺寸 {float(nums[0]):.0f}x{float(nums[3]):.0f}pt")
        print(f"  内容流 xref 样例: {[p[1] for p in pages[:5]]}")
    doc.close()


def strip(src, dst, min_pages):
    doc = pymupdf.open(src)
    if doc.is_encrypted:
        doc.authenticate("")
    n = doc.page_count
    layers = find_layers(doc)

    targets = {sig: pages for sig, pages in layers.items()
               if len(pages) / n >= min_pages}
    if not targets:
        print("未发现重复出现的追加图层水印，放弃处理（不改动文件）")
        doc.close()
        return False

    removed = 0
    for sig, pages in targets.items():
        for _pno, cx, _img in pages:
            s = doc.xref_stream(cx)
            # 只删 q..Do..Q 这条自身平衡的绘制块，其余状态指令与 q/Q 配对保持不变
            new = DRAW_BLOCK.sub(b"", s)
            doc.update_stream(cx, new, compress=True)
            removed += 1
        print(f"  剥离 xref{sig[0]} 水印绘制指令: {len(pages)} 页")

    img_cnt, img_tags = strip_embedded_images_metadata(doc)
    toc = doc.get_toc()
    doc.set_metadata({})
    doc.del_xml_metadata()
    tmp = dst + ".tmp"
    doc.save(tmp, garbage=4, deflate=True)
    doc.close()
    os.replace(tmp, dst)

    print(f"\n✅ {os.path.basename(dst)}  {os.path.getsize(dst) / 1048576:.1f}MB  "
          f"{n} 页  剥离绘制指令 {removed} 处")
    if toc:
        print(f"   保留书签 {len(toc)} 条")
    if img_cnt:
        print(f"   剥离内嵌图片元数据 {img_cnt} 张 ({', '.join(img_tags)})")
    return True


def verify(src, dst, dpi=80):
    a, b = pymupdf.open(src), pymupdf.open(dst)
    print(f"\n差异核查 ({dpi}dpi 灰度):")
    if a.page_count != b.page_count:
        print(f"  ❌ 页数不一致 {a.page_count} -> {b.page_count}")
    worst, worst_p, blank = 0.0, 0, []
    for i in range(min(a.page_count, b.page_count)):
        pa = a[i].get_pixmap(dpi=dpi, alpha=False, colorspace=pymupdf.csGRAY)
        pb = b[i].get_pixmap(dpi=dpi, alpha=False, colorspace=pymupdf.csGRAY)
        if (pa.width, pa.height) != (pb.width, pb.height):
            print(f"  ❌ p{i + 1} 尺寸不一致")
            continue
        diff = sum(1 for x, y in zip(pa.samples, pb.samples)
                   if abs(x - y) > 25) / len(pa.samples)
        if diff > worst:
            worst, worst_p = diff, i + 1
        if sum(1 for v in pb.samples if v < 200) / len(pb.samples) < 0.01:
            blank.append(i + 1)
    print(f"  最大差异 {worst * 100:.2f}% (p{worst_p})")
    if blank:
        print(f"  ⚠️ 疑似空白页 {blank[:10]} 共 {len(blank)} 页 —— 必须回原件对照")
    else:
        print("  无空白页")
    a.close()
    b.close()


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("src")
    ap.add_argument("dst", nargs="?")
    ap.add_argument("--inspect", action="store_true")
    ap.add_argument("--min-pages", type=float, default=0.5,
                    help="同一水印图层需出现在多少比例的页面上才动手，默认 0.5")
    ap.add_argument("--no-verify", action="store_true")
    args = ap.parse_args()

    if args.inspect:
        inspect(args.src, args.min_pages)
        return
    if not args.dst:
        ap.error("需要输出路径")
    if strip(args.src, args.dst, args.min_pages) and not args.no_verify:
        verify(args.src, args.dst)


if __name__ == "__main__":
    main()
