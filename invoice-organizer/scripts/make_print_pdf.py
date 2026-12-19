#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
make_print_pdf.py — 为发票归档目录生成 A4 打印版 PDF

规则（与 invoice-organizer skill 第 4.5 步一致）：
  1. 每条发票记录（= 一个 `NN-xxx` 文件夹）生成一份合并 PDF：
     ★票据本体 在前，☆附件 按文件名顺序在后；
  2. 所有打印版统一放进与发票记录文件夹同级的 `00-打印版/` 目录：
       00-归档清单.pdf          ← 归档清单.md 的结构化打印稿（编号 0）
       01-xxx.pdf … NN-xxx.pdf  ← 与记录文件夹同名
  3. A4 竖版；每页含页眉（记录名 / 本体或附件徽标 / 当前文件名）与页脚（页码）。
  4. 文件类型支持：PDF（逐页栅格化）、PNG/JPG、CSV（表格）、TXT（补助逐日台账→
     固定列宽表格；普通说明→段落）、MD（归档清单→结构化标题/表格/列表/引用卡片）。

用法：
  python3 make_print_pdf.py <发票目录> [--out 打印版目录] [--dpi 200]
                            [--only 00 01 06] [--pages-dir /tmp/preview]
"""
import os
import re
import sys
import csv
import argparse
import datetime
import unicodedata

from PIL import Image, ImageDraw, ImageFont
import pypdfium2 as pdfium

# ---------- 版面常量（按 DPI 缩放） ----------
FONT_CJK = "/System/Library/Fonts/Hiragino Sans GB.ttc"
FONT_MONO = "/System/Library/Fonts/Menlo.ttc"

INK = (23, 33, 43)
MUTED = (95, 110, 126)
PRIMARY = (31, 59, 87)
ACCENT = (176, 84, 32)
LIGHT = (244, 247, 250)
BORDER = (203, 213, 225)
STRIPE = (246, 248, 251)
TOTAL_BG = (233, 240, 247)
CODE_BG = (235, 241, 247)

# 全局字体缓存
_FONT_CACHE = {}


def get_font(size, bold=False, mono=False):
    size = max(8, int(round(size)))
    key = (size, bold, mono)
    if key not in _FONT_CACHE:
        if mono:
            _FONT_CACHE[key] = ImageFont.truetype(FONT_MONO, size, index=1 if bold else 0)
        else:
            # Hiragino Sans GB.ttc：index 0 = W3，index 2 = W6
            _FONT_CACHE[key] = ImageFont.truetype(FONT_CJK, size, index=2 if bold else 0)
    return _FONT_CACHE[key]


class Layout:
    """按 DPI 缩放的版面尺寸。"""

    def __init__(self, dpi=200):
        self.dpi = dpi
        self.W = int(round(210 / 25.4 * dpi))
        self.H = int(round(297 / 25.4 * dpi))
        s = dpi / 200.0
        self.MX = int(94 * s)
        self.CW = self.W - 2 * self.MX
        self.top = int(188 * s)
        self.bottom = self.H - int(132 * s)
        self.s = s


# ---------- 文本工具 ----------
def display_width(s):
    return sum(2 if unicodedata.east_asian_width(c) in ("W", "F") else 1 for c in s)


def clean_text(s):
    """清理 emoji / 特殊标记，替换为中文字体可打印的字符（避免豆腐块）。"""
    s = s.replace("\ufe0f", "")
    s = s.replace("✅", "通过").replace("☑", "通过").replace("✓", "通过").replace("✔", "通过")
    s = s.replace("⚠", "注意 ")
    s = s.replace("\u2212", "-").replace("\u2013", "-").replace("\u2014", "—")
    s = s.replace("\u3000", " ")
    return s


TOKEN_RE = re.compile(r"(\*\*.+?\*\*|`[^`]+`)")


def fit_one_line(text, max_w, base_size, s, min_size=13):
    """单行文本自适应：先缩字号，仍超宽则截断加省略号。返回 (font, shown_text)。"""
    size = base_size
    while size > min_size:
        f = get_font(size * s)
        if f.getlength(text) <= max_w:
            return f, text
        size -= 1
    f = get_font(min_size * s)
    if f.getlength(text) <= max_w:
        return f, text
    avail = max_w - f.getlength("…")
    shown = ""
    for ch in text:
        if f.getlength(shown + ch) > avail:
            break
        shown += ch
    return f, shown + "…"


def fit_prefix_line(prefix, text, max_w, base_size, s, min_size=13):
    """带前缀的单行文本自适应（前缀加粗）。返回 (font_label, font_text, shown_text)。"""
    size = base_size
    while size > min_size:
        f_l = get_font(size * s, bold=True)
        f_t = get_font(size * s)
        if f_l.getlength(prefix) + f_t.getlength(text) <= max_w:
            return f_l, f_t, text
        size -= 1
    f_l = get_font(min_size * s, bold=True)
    f_t = get_font(min_size * s)
    if f_l.getlength(prefix) + f_t.getlength(text) <= max_w:
        return f_l, f_t, text
    avail = max_w - f_l.getlength(prefix) - f_t.getlength("…")
    shown = ""
    for ch in text:
        if f_t.getlength(shown + ch) > avail:
            break
        shown += ch
    return f_l, f_t, shown + "…"


def load_record_notes(md_path):
    """从 归档清单.md 的「二、逐行明细」里按编号提取「- 备注：…」文本。返回 {编号: 备注}。"""
    notes = {}
    if not os.path.exists(md_path):
        return notes
    cur = None
    in_detail = False
    for raw in open(md_path, encoding="utf-8-sig"):
        line = raw.rstrip("\n").strip()
        if line.startswith("## "):
            in_detail = "逐行明细" in line
            cur = None
            continue
        if not in_detail:
            continue
        m = re.match(r"^###\s+(\d{2})\b", line)
        if m:
            cur = m.group(1)
            continue
        if cur and re.match(r"^-+\s*备注\s*[:：]", line):
            body = re.sub(r"^-+\s*备注\s*[:：]\s*", "", line)
            is_bold = body.startswith("**")
            body = body.replace("`", "")
            body = re.sub(r"\*\*(.+?)\*\*", r"\1", body)
            body = clean_text(body).strip()
            if body:
                notes[cur] = body
    return notes


def load_record_dates(md_path):
    """从 归档清单.md 逐行明细提取每条记录的「发生日期（平台录入值）」。

    优先读新模板「发生日期（平台录入值）YYYY-MM-DD」，兼容旧模板「发生日期 YYYY-MM-DD」；
    范围型只取行内第一个日期（与平台单值字段一致）。返回 {编号: 'YYYY-MM-DD'}。
    """
    dates = {}
    if not os.path.exists(md_path):
        return dates
    cur = None
    in_detail = False
    for raw in open(md_path, encoding="utf-8-sig"):
        line = raw.rstrip("\n").strip()
        if line.startswith("## "):
            in_detail = "逐行明细" in line
            cur = None
            continue
        if not in_detail:
            continue
        m = re.match(r"^###\s+(\d{2})\b", line)
        if m:
            cur = m.group(1)
            continue
        if cur and cur not in dates and "发生日期" in line:
            m = re.search(r"发生日期(?:（平台录入值）|\(平台录入值\))?[^\d]{0,8}(\d{4}-\d{2}-\d{2})", line)
            if m:
                dates[cur] = m.group(1)
    return dates


def record_type_rank(dname):
    """同一天内的业务次序（2026-12-19 规则）：飞机(含改签)→住宿→用车→滴滴→Grab→补助。"""
    s = re.sub(r"^\d{2}-", "", dname)
    if any(word in s for word in ("飞机", "机票", "航班", "航空", "改签")):
        return 0
    if "住宿" in s or "酒店" in s:
        return 1
    if "滴滴" in s:
        return 3
    if "grab" in s.lower():
        return 4
    if "补助" in s:
        return 5
    if any(word in s for word in ("用车", "专车", "接机", "送机", "网约车", "打车")):
        return 2
    return 6


def check_numbering_order(records, dates):
    """校验 NN- 编号是否按「发生日期（平台录入值）」升序、同日按业务次序。

    只打印提示、不阻断、不改文件；旧归档没有平台日期字段时跳过。
    """
    if not dates:
        print("编号校验：归档清单缺少「发生日期」字段，跳过（旧归档按原编号原样输出）")
        return
    problems = []
    nums = [num for num, _, _ in records]
    expected = [f"{i:02d}" for i in range(1, len(records) + 1)]
    if nums != expected:
        problems.append(f"编号不连续/不从 01 起：{nums}")
    missing = [n for n, _, _ in records if n not in dates]
    if missing:
        problems.append(f"缺少「发生日期（平台录入值）」：{', '.join(missing)}")
    keys = []
    for num, dname, _ in records:
        if num in dates:
            keys.append((num, dates[num], record_type_rank(dname), dname))
    for a, b in zip(keys, keys[1:]):
        if (b[1], b[2]) < (a[1], a[2]):
            problems.append(
                f"第 {a[0]} 条({a[3]}, {a[1]}) 应排在第 {b[0]} 条({b[3]}, {b[1]}) 之后（发生日期/同日业务次序不符）"
            )
    if problems:
        print("⚠️ 编号校验：发现与「发生日期升序」规则不符（原样输出，未改动文件）：")
        for p in problems:
            print(f"   - {p}")
    else:
        print("✅ 编号校验：编号连续，且与发生日期升序/同日业务次序一致")


def parse_inline(text, base_bold=False):
    """把 markdown 行内语法解析为 [(text, {'bold':…, 'code':…})]。"""
    text = clean_text(text)
    runs = []
    for part in TOKEN_RE.split(text):
        if not part:
            continue
        if part.startswith("**") and part.endswith("**") and len(part) > 4:
            inner = part[2:-2]
            for sub in re.split(r"(`[^`]+`)", inner):
                if not sub:
                    continue
                if sub.startswith("`") and sub.endswith("`") and len(sub) >= 2:
                    runs.append((sub[1:-1], {"bold": True, "code": True}))
                else:
                    runs.append((sub, {"bold": True, "code": False}))
        elif part.startswith("`") and part.endswith("`") and len(part) >= 2:
            runs.append((part[1:-1], {"bold": base_bold, "code": True}))
        else:
            runs.append((part, {"bold": base_bold, "code": False}))
    return runs


def runs_font(style, size, scale=1.0):
    if style.get("code"):
        return get_font(size * 0.93 * scale, bold=style.get("bold", False), mono=True)
    return get_font(size * scale, bold=style.get("bold", False), mono=False)


def is_wide(ch):
    return unicodedata.east_asian_width(ch) in ("W", "F")


def char_font(ch, st, size, scale=1.0):
    """按字符选择字体：code 段里的 ASCII 用 Menlo，中文回退到冬青黑体。"""
    bold = st.get("bold", False)
    if st.get("code") and not is_wide(ch):
        return get_font(size * 0.925 * scale, bold=bold, mono=True)
    return get_font(size * (0.97 if st.get("code") else 1.0) * scale, bold=bold, mono=False)


def runs_width(runs, size, scale=1.0):
    w = 0.0
    for text, st in runs:
        for ch in text:
            w += char_font(ch, st, size, scale).getlength(ch)
    return w


def tokenize_text(text):
    """切成不可拆单元：CJK 逐字、ASCII 连续串成词、空格单独成段。"""
    tokens = []
    i = 0
    n = len(text)
    while i < n:
        ch = text[i]
        if ch == " ":
            j = i + 1
            while j < n and text[j] == " ":
                j += 1
            tokens.append(text[i:j])
            i = j
        elif is_wide(ch):
            tokens.append(ch)
            i += 1
        else:
            j = i + 1
            while j < n and text[j] != " " and not is_wide(text[j]):
                j += 1
            tokens.append(text[i:j])
            i = j
    return tokens


def wrap_runs(runs, size, max_w, scale=1.0):
    """按像素宽度折行（英文单词尽量不拆开），返回 [[(char, style, width), …], …]。"""
    lines = []
    cur = []
    curw = 0.0
    for text, st in runs:
        for tok in tokenize_text(text):
            tok_chars = [(ch, st, char_font(ch, st, size, scale).getlength(ch)) for ch in tok]
            tok_w = sum(c[2] for c in tok_chars)
            if cur and curw + tok_w > max_w:
                if tok.isspace():
                    lines.append(cur)
                    cur = []
                    curw = 0.0
                    continue
                lines.append(cur)
                cur = []
                curw = 0.0
            if tok_w > max_w:
                # 单个超长词（长文件名 / 长 URL）退化为逐字折行
                for ch, cst, w in tok_chars:
                    if cur and curw + w > max_w:
                        lines.append(cur)
                        cur = []
                        curw = 0.0
                    cur.append((ch, cst, w))
                    curw += w
            else:
                if not cur and tok.isspace():
                    continue
                cur.extend(tok_chars)
                curw += tok_w
    if cur or not lines:
        lines.append(cur)
    return lines


def group_line_chunks(line_chars):
    """把 [(char, style, width)] 合并为 [(text, style, width)]。"""
    chunks = []
    for ch, st, w in line_chars:
        key = (st.get("bold", False), st.get("code", False))
        if chunks and chunks[-1][1] == key:
            chunks[-1] = (chunks[-1][0] + ch, key, chunks[-1][2] + w)
        else:
            chunks.append((ch, key, w))
    return chunks


class A4Doc:
    """一份多页 A4 PDF：内容先画到白纸，最后统一画页眉页脚。"""

    def __init__(self, L, batch_line, footer_left=None):
        self.L = L
        self.pages = []
        self.metas = []
        self.batch_line = batch_line
        self.footer_left = footer_left or f"发票归档打印版 · {batch_line}"
        self.today = datetime.date.today().strftime("%Y-%m-%d")
        self.title = ""
        self.badge = ""
        self.subline = ""
        self.note = ""
        self.y = L.top

    # -- 页面管理 --
    def new_page(self, title=None, badge=None, subline=None, note=None):
        L = self.L
        img = Image.new("RGB", (L.W, L.H), "white")
        self.pages.append(img)
        if title is not None:
            self.title = title
        if badge is not None:
            self.badge = badge
        if subline is not None:
            self.subline = subline
        if note is not None:
            self.note = note
        self.metas.append((self.title, self.badge, self.subline, self.note))
        self.y = L.top
        return img

    @property
    def cur(self):
        return self.pages[-1]

    @property
    def draw(self):
        return ImageDraw.Draw(self.pages[-1])

    def ensure(self, h):
        if self.y + h > self.L.bottom:
            self.new_page()
            return True
        return False

    # -- 页眉页脚 --
    def finish(self):
        L = self.L
        n = len(self.pages)
        s = L.s
        f_small = get_font(19 * s, bold=True)
        f_title = get_font(29 * s, bold=True)
        f_badge = get_font(21 * s, bold=True)
        f_sub = get_font(20 * s)
        f_foot = get_font(19 * s)
        f_page = get_font(20 * s, bold=True)
        for i, pg in enumerate(self.pages):
            title, badge, subline, note = self.metas[i]
            d = ImageDraw.Draw(pg)
            # 第一行：左「发票归档打印版」，右侧当前文件（与第二行右侧徽标上下调换）
            d.text((L.MX, int(46 * s)), "发票归档打印版", font=f_small, fill=ACCENT)
            if subline:
                left_w = f_small.getlength("发票归档打印版")
                avail = L.CW - left_w - int(26 * s)
                f_sub_fit, sub_shown = fit_one_line(subline, max(avail, int(200 * s)), 20, s, min_size=13)
                d.text((L.W - L.MX, int(58 * s)), sub_shown, font=f_sub_fit, fill=MUTED, anchor="rm")
            # 第二行：左主标题（无序号前缀）；右侧徽标（与第一行右侧文件名上下调换）
            bw = 0
            if badge:
                tw = f_badge.getlength(badge)
                bw = int(tw + 38 * s)
            avail_title = L.CW - (bw + int(26 * s) if badge else 0)
            if f_title.getlength(title) <= avail_title:
                f_title_use, title_shown = f_title, title
            else:
                f_title_use, title_shown = fit_one_line(title, max(avail_title, int(200 * s)), 29, s, min_size=18)
            d.text((L.MX, int(84 * s)), title_shown, font=f_title_use, fill=INK)
            if badge:
                bh = int(42 * s)
                bx = L.W - L.MX - bw
                by = int(82 * s)
                solid = badge.strip().startswith("★")
                fill = PRIMARY if solid else (232, 239, 246)
                text_fill = (255, 255, 255) if solid else PRIMARY
                d.rounded_rectangle([bx, by, bx + bw, by + bh], radius=int(9 * s), fill=fill)
                d.text((bx + bw / 2, by + bh / 2 - 1), badge, font=f_badge, fill=text_fill, anchor="mm")
            # 第三行（整行）：本条记录的备注信息（为避让第二行右侧徽标，下移至 132）
            if note:
                f_nlabel, f_ntext, note_shown = fit_prefix_line("备注：", note, L.CW, 20, s, min_size=13)
                lw = f_nlabel.getlength("备注：")
                d.text((L.MX, int(132 * s)), "备注：", font=f_nlabel, fill=ACCENT)
                d.text((L.MX + lw, int(132 * s)), note_shown, font=f_ntext, fill=(52, 66, 82))
            # 分隔线
            d.line([(L.MX, int(168 * s)), (L.W - L.MX, int(168 * s))], fill=BORDER, width=max(1, int(1.5 * s)))
            # 页脚
            fy = L.H - int(108 * s)
            d.line([(L.MX, fy), (L.W - L.MX, fy)], fill=BORDER, width=max(1, int(1.2 * s)))
            d.text((L.MX, fy + int(18 * s)), self.footer_left, font=f_foot, fill=MUTED)
            d.text(
                (L.W - L.MX, fy + int(18 * s)),
                f"第 {i + 1} 页 / 共 {n} 页",
                font=f_page,
                fill=MUTED,
                anchor="ra",
            )

    def save(self, path, quality=86):
        self.finish()
        os.makedirs(os.path.dirname(path), exist_ok=True)
        self.pages[0].save(
            path,
            "PDF",
            save_all=True,
            append_images=self.pages[1:],
            resolution=self.L.dpi,
            quality=quality,
        )


def draw_chunk(draw, cx, y, text, st, size, scale=1.0, color=INK, bold_color=INK,
               code_color=PRIMARY, bg_code=True):
    """绘制一段同风格文本，返回新的 x。code 段内中文自动回退 CJK 字体。"""
    if not text:
        return cx
    bold = st.get("bold", False)
    code = st.get("code", False)
    if not code:
        f = get_font(size * scale, bold=bold)
        draw.text((cx, y), text, font=f, fill=bold_color if bold else color)
        return cx + f.getlength(text)
    if bg_code:
        w = runs_width([(text, st)], size, scale)
        pad = max(2, int(3 * scale))
        draw.rounded_rectangle(
            [cx - pad, y - pad, cx + w + pad, y + size * scale * 0.98 + pad],
            radius=max(2, int(3 * scale)),
            fill=CODE_BG,
        )
    i = 0
    while i < len(text):
        ch = text[i]
        wide = is_wide(ch)
        j = i + 1
        while j < len(text) and is_wide(text[j]) == wide:
            j += 1
        seg = text[i:j]
        f = char_font(ch, st, size, scale)
        draw.text((cx, y), seg, font=f, fill=code_color)
        cx += f.getlength(seg)
        i = j
    return cx


# ---------- 富文本绘制 ----------
def draw_rich_lines(doc, runs, x, size, max_w, line_h, scale=1.0,
                    color=INK, bold_color=INK, code_color=PRIMARY, gap_after=0):
    """在 doc 当前 y 处绘制 runs（自动换行/翻页），返回结束 y。"""
    lines = wrap_runs(runs, size, max_w, scale)
    for ln in lines:
        doc.ensure(line_h)
        d = doc.draw
        cx = x
        for text, (bold, code), _w in group_line_chunks(ln):
            cx = draw_chunk(d, cx, doc.y, text, {"bold": bold, "code": code}, size, scale,
                            color=color, bold_color=bold_color, code_color=code_color)
        doc.y += line_h
    doc.y += gap_after
    return doc.y


def line_to_runs(line_chars, bold=False):
    """把折行后的 [(char, style, width)] 合并为 [(text, style)] 供 draw_runs_at 使用。"""
    out = []
    for text, (b, code), _w in group_line_chunks(line_chars):
        out.append((text, {"bold": bool(bold or b), "code": bool(code)}))
    return out


def draw_runs_at(draw, x, y, runs, size, scale=1.0, color=INK, bold_color=INK,
                 code_color=PRIMARY, bg_code=True):
    """在固定坐标画一行 runs（用于表格单元格）。runs: [(text, style)]。"""
    cx = x
    for text, st in runs:
        cx = draw_chunk(draw, cx, y, text, st, size, scale, color=color,
                        bold_color=bold_color, code_color=code_color, bg_code=bg_code)


def draw_table(doc, header_cells, body_rows, x, max_w, scale=1.0,
               size=22, row_bold_flags=None, rich=True,
               pad_x=14, pad_y=11, header_fill=PRIMARY, min_col=56, max_natural=470):
    """
    通用表格绘制（自动折行、跨页重复表头）。
    header_cells: list[str]
    body_rows: list[list[str]]
    row_bold_flags: list[bool]（整行加粗 + 合计底色）
    """
    L = doc.L
    s = scale
    ncol = len(header_cells)
    f_size = size
    line_h = int(f_size * 1.52)
    pad_x = int(pad_x * s)
    pad_y = int(pad_y * s)

    def cell_runs(text, bold=False):
        if rich:
            return parse_inline(str(text), base_bold=bold)
        else:
            return [(clean_text(str(text)), {"bold": bold, "code": False})]

    # 表头 / 每行解析为 runs
    header_runs = [cell_runs(h, bold=True) for h in header_cells]
    rows_runs = []
    flags = row_bold_flags or [False] * len(body_rows)
    for row, bf in zip(body_rows, flags):
        row = list(row) + [""] * (ncol - len(row))
        rows_runs.append(([cell_runs(c, bold=bf) for c in row[:ncol]], bf))

    # 自然列宽
    nat = []
    for c in range(ncol):
        w = runs_width(header_runs[c], f_size, s)
        for rr, _ in rows_runs:
            w = max(w, runs_width(rr[c], f_size, s))
        w += 2 * pad_x
        nat.append(max(min_col * s, min(w, max_natural * s)))

    total = sum(nat)
    if total > max_w:
        cols = [max(min_col * s, w * max_w / total) for w in nat]
        diff = sum(cols) - max_w
        # 从最宽列扣减差额
        idx = sorted(range(ncol), key=lambda i: cols[i], reverse=True)
        for i in idx:
            if diff <= 0:
                break
            cut = min(diff, cols[i] - min_col * s * 0.9)
            if cut > 0:
                cols[i] -= cut
                diff -= cut
        # 仍有差额则整体微调
        cols = [c * max_w / sum(cols) for c in cols]
    else:
        extra = max_w - total
        cols = [w + extra * (w / total) for w in nat]
    cols = [int(round(c)) for c in cols]
    # 修正舍入误差
    cols[-1] += max_w - sum(cols)

    # 每行折行后的结构
    def layout_row(cell_runs_list, bf):
        wrapped = []
        for c in range(ncol):
            wrapped.append(wrap_runs(cell_runs_list[c], f_size, cols[c] - 2 * pad_x, s))
        nlines = max(len(wl) for wl in wrapped)
        h = nlines * line_h + 2 * pad_y
        return wrapped, h

    header_wrapped, header_h = layout_row(header_runs, True)

    def draw_header():
        d = doc.draw
        y0 = doc.y
        d.rectangle([x, y0, x + max_w, y0 + header_h], fill=header_fill)
        for c in range(ncol):
            cx = x + sum(cols[:c]) + pad_x
            for li, ln in enumerate(header_wrapped[c]):
                draw_runs_at(d, cx, y0 + pad_y + li * line_h, line_to_runs(ln, bold=True),
                             f_size, s, color=(255, 255, 255), bold_color=(255, 255, 255), bg_code=False)
        doc.y = y0 + header_h

    draw_header()
    body_index = 0
    for wrapped, h in [layout_row(rr, bf) for rr, bf in rows_runs]:
        bf = flags[body_index]
        if doc.y + h > L.bottom:
            doc.new_page()
            draw_header()
        d = doc.draw
        y0 = doc.y
        bg = TOTAL_BG if bf else (STRIPE if body_index % 2 == 1 else (255, 255, 255))
        d.rectangle([x, y0, x + max_w, y0 + h], fill=bg)
        # 网格横线
        d.line([(x, y0 + h), (x + max_w, y0 + h)], fill=BORDER, width=max(1, int(1.1 * s)))
        if bf:
            d.line([(x, y0), (x + max_w, y0)], fill=(154, 172, 190), width=max(1, int(1.6 * s)))
        for c in range(ncol):
            cx = x + sum(cols[:c]) + pad_x
            for li, ln in enumerate(wrapped[c]):
                draw_runs_at(d, cx, y0 + pad_y + li * line_h, line_to_runs(ln, bold=bool(bf)),
                             f_size, s,
                             color=INK, bold_color=PRIMARY if bf else INK,
                             code_color=PRIMARY, bg_code=not bf)
        body_index += 1
        doc.y = y0 + h
    # 外框 + 竖线
    top_y = None  # 外框逐页单独画由 finish 外简单处理：这里只画当前页列线
    return doc.y


# ---------- 文件渲染：媒体（PDF / 图片） ----------
def render_pdf_file(doc, path, title, badge, label_base, scale_img=1.0):
    L = doc.L
    pdf = pdfium.PdfDocument(path)
    n = len(pdf)
    scale = L.dpi / 72.0
    for p in range(n):
        suffix = f" · PDF 第 {p + 1}/{n} 页" if n > 1 else ""
        doc.new_page(title=title, badge=badge, subline=f"{label_base}{suffix}")
        page = pdf[p]
        im = page.render(scale=scale).to_pil().convert("RGB")
        place_media(doc, im, scale_img)
    pdf.close()


def render_image_file(doc, path, title, badge, label_base, scale_img=1.0):
    doc.new_page(title=title, badge=badge, subline=label_base)
    im = Image.open(path)
    if im.mode in ("RGBA", "LA", "P"):
        im = im.convert("RGBA")
        bg = Image.new("RGB", im.size, "white")
        bg.paste(im, mask=im.split()[-1])
        im = bg
    else:
        im = im.convert("RGB")
    place_media(doc, im, scale_img)


def place_media(doc, im, scale_img=1.0):
    L = doc.L
    s = L.s
    box_x, box_y = L.MX, doc.y
    box_w, box_h = L.CW, L.bottom - doc.y
    iw, ih = im.size
    factor = min(box_w / iw, box_h / ih, 1.0 * scale_img)
    nw, nh = max(1, int(iw * factor)), max(1, int(ih * factor))
    if factor < 1.0:
        im = im.resize((nw, nh), Image.LANCZOS)
    x = box_x + (box_w - nw) // 2
    y = box_y
    doc.cur.paste(im, (x, y))
    d = doc.draw
    d.rectangle([x - 1, y - 1, x + nw + 1, y + nh + 1], outline=(205, 213, 222), width=max(1, int(1.5 * s)))
    doc.y = L.bottom + 1


# ---------- 归档清单 Markdown → 结构化 A4 ----------
def render_markdown(doc, md_path, title, badge, subline):
    raw = open(md_path, encoding="utf-8-sig").read().replace("\r\n", "\n")
    raw = clean_text(raw)
    lines = raw.split("\n")
    L = doc.L
    s = L.s
    x0 = L.MX
    max_w = L.CW
    doc.new_page(title=title, badge=badge, subline=subline)

    def ensure_room(h):
        if doc.y + h > L.bottom:
            doc.new_page()

    i = 0
    n = len(lines)
    while i < n:
        line = lines[i]
        sline = line.strip()
        if not sline:
            i += 1
            continue

        # H1
        if sline.startswith("# "):
            text = sline[2:].strip()
            ensure_room(int(90 * s))
            y = doc.y
            d = doc.draw
            d.rounded_rectangle([x0, y + 4, x0 + int(9 * s), y + int(54 * s)], radius=int(4 * s), fill=ACCENT)
            d.text((x0 + int(26 * s), y + 4), text, font=get_font(40 * s, bold=True), fill=INK)
            doc.y = y + int(68 * s)
            d.line([(x0, doc.y), (x0 + max_w, doc.y)], fill=(214, 222, 231), width=max(1, int(1.5 * s)))
            doc.y += int(20 * s)
            i += 1
            continue

        # H2
        if sline.startswith("## "):
            text = sline[3:].strip()
            ensure_room(int(140 * s))
            doc.y += int(8 * s)
            y = doc.y
            h = int(56 * s)
            d = doc.draw
            d.rounded_rectangle([x0, y, x0 + max_w, y + h], radius=int(8 * s), fill=(236, 242, 248))
            d.rounded_rectangle([x0, y, x0 + int(8 * s), y + h], radius=int(4 * s), fill=PRIMARY)
            d.text((x0 + int(26 * s), y + h / 2), text, font=get_font(30 * s, bold=True), fill=PRIMARY, anchor="lm")
            doc.y = y + h + int(18 * s)
            i += 1
            continue

        # H3
        if sline.startswith("### "):
            text = sline[4:].strip()
            ready = sline.replace("### ", "", 1)
            runs = parse_inline(ready, base_bold=True)
            # 先量高度，确保标题不与下文分离
            wrap = wrap_runs(runs, 26 * s, max_w - int(22 * s), s)
            h = len(wrap) * int(40 * s)
            ensure_room(h + 90 * s)
            doc.y += int(10 * s)
            y = doc.y
            d = doc.draw
            d.rounded_rectangle([x0, y + int(5 * s), x0 + int(5 * s), y + int(31 * s)], radius=int(2 * s), fill=ACCENT)
            doc.y = y
            draw_rich_lines(doc, runs, x0 + int(18 * s), 26 * s, max_w - int(18 * s), int(40 * s), s,
                            color=INK, bold_color=INK)
            doc.y += int(8 * s)
            i += 1
            continue

        # 水平线
        if re.fullmatch(r"-{3,}|\*{3,}", sline):
            ensure_room(int(30 * s))
            doc.y += int(10 * s)
            d = doc.draw
            d.line([(x0, doc.y), (x0 + max_w, doc.y)], fill=(214, 222, 231), width=max(1, int(1.3 * s)))
            doc.y += int(18 * s)
            i += 1
            continue

        # 表格
        if sline.startswith("|") and i + 1 < n and re.match(r"^\s*\|?[\s:|-]+\|?\s*$", lines[i + 1]) and "|" in lines[i + 1]:
            header = [c.strip() for c in sline.strip("|").split("|")]
            # 去掉行首尾残留空格
            j = i + 2
            rows = []
            while j < n and lines[j].strip().startswith("|"):
                row = [c.strip() for c in lines[j].strip().strip("|").split("|")]
                rows.append(row)
                j += 1
            doc.y += int(4 * s)
            draw_table(doc, header, rows, x0, max_w, s, size=21 * s, rich=True,
                       pad_x=13, pad_y=10)
            doc.y += int(22 * s)
            i = j
            continue

        # 引用块
        if sline.startswith(">"):
            qlines = []
            while i < n and lines[i].strip().startswith(">"):
                t = re.sub(r"^\s*>\s?", "", lines[i]).rstrip()
                qlines.append(t)
                i += 1
            # 去掉首尾空行
            while qlines and not qlines[0].strip():
                qlines.pop(0)
            while qlines and not qlines[-1].strip():
                qlines.pop()
            qsize = 22 * s
            qlh = int(35 * s)
            pad = int(20 * s)
            inner_w = max_w - pad * 2 - int(16 * s)
            # 预排版
            blocks = []
            total_h = pad
            for t in qlines:
                if not t.strip():
                    total_h += int(8 * s)
                    blocks.append(("gap", []))
                    continue
                runs = parse_inline(t)
                wr = wrap_runs(runs, qsize, inner_w, s)
                blocks.append(("lines", wr))
                total_h += len(wr) * qlh + int(6 * s)
            total_h += pad
            ensure_room(total_h)
            y0 = doc.y
            d = doc.draw
            d.rounded_rectangle([x0, y0, x0 + max_w, y0 + total_h], radius=int(9 * s), fill=(243, 247, 251))
            d.rounded_rectangle([x0, y0, x0 + int(5 * s), y0 + total_h], radius=int(3 * s), fill=ACCENT)
            ty = y0 + pad
            for kind, data in blocks:
                if kind == "gap":
                    ty += int(8 * s)
                    continue
                for ln in data:
                    cx = x0 + pad + int(8 * s)
                    for text, (bold, code), w in group_line_chunks(ln):
                        cx = draw_chunk(d, cx, ty, text, {"bold": bold, "code": code}, qsize, s,
                                        color=(55, 72, 90), bold_color=INK, code_color=PRIMARY)
                    ty += qlh
                ty += int(6 * s)
            doc.y = y0 + total_h + int(22 * s)
            continue

        # 列表项
        m_list = re.match(r"^(\s*)([-*]|\d+\.)\s+(.*)$", line)
        if m_list:
            indent = len(m_list.group(1))
            marker = m_list.group(2)
            body = m_list.group(3).strip()
            level = min(2, indent // 2)
            ordered = marker not in ("-", "*")
            if ordered:
                # 连续编号列表内使用实际编号
                marker_txt = marker
            else:
                marker_txt = "•"
            runs = parse_inline(body)
            bsize = 24 * s if level == 0 else 22 * s
            blh = int(37 * s) if level == 0 else int(34 * s)
            left = x0 + int(6 * s) + level * int(24 * s)
            text_left = left + int(46 * s if ordered else 32 * s)
            tw = max_w - (text_left - x0)
            wr = wrap_runs(runs, bsize, tw, s)
            # 避免孤行：至少 2 行空间或整项
            need = min(len(wr), 2) * blh
            ensure_room(need)
            start_y = doc.y
            d = doc.draw
            # marker
            if ordered:
                d.text((left + int(10 * s), start_y), marker_txt, font=get_font(0.95 * bsize, bold=True), fill=ACCENT)
            else:
                d.ellipse([left + int(8 * s), start_y + int(11 * s), left + int(17 * s), start_y + int(20 * s)], fill=ACCENT)
            for ln in wr:
                doc.ensure(blh)
                d = doc.draw
                cx = text_left
                for text, (bold, code), w in group_line_chunks(ln):
                    cx = draw_chunk(d, cx, doc.y, text, {"bold": bold, "code": code}, bsize, s,
                                    color=(40, 52, 66), bold_color=INK, code_color=PRIMARY)
                doc.y += blh
            doc.y += int(7 * s)
            i += 1
            continue

        # 普通段落
        para_lines = [sline]
        j = i + 1
        while j < n and lines[j].strip() and not re.match(r"^(#|\||>|[-*]\s|\d+\.\s|---)", lines[j].strip()):
            para_lines.append(lines[j].strip())
            j += 1
        runs = parse_inline(" ".join(para_lines))
        draw_rich_lines(doc, runs, x0, 24 * s, max_w, int(38 * s), s, gap_after=int(12 * s))
        i = j


# ---------- CSV ----------
def render_csv(doc, path, title, badge, label_base):
    L = doc.L
    s = L.s
    doc.new_page(title=title, badge=badge, subline=label_base)
    with open(path, encoding="utf-8-sig", newline="") as f:
        raw_rows = list(csv.reader(f))
    raw_rows = [r for r in raw_rows if any((c or "").strip() for c in r)]
    if not raw_rows:
        draw_rich_lines(doc, parse_inline("（空文件）"), L.MX, 24 * s, L.CW, 38 * s, s)
        return
    # 找到模态列数，作为表格起始
    from collections import Counter
    counts = Counter(len(r) for r in raw_rows)
    modal = counts.most_common(1)[0][0]
    first_table = 0
    while first_table < len(raw_rows) and len(raw_rows[first_table]) < modal:
        first_table += 1
    pre = raw_rows[:first_table]
    table = raw_rows[first_table:]
    # 前言：首行标题 + 其余说明
    if pre:
        head = " ".join(c.strip() for c in pre[0] if c.strip())
        if head:
            head_runs = [(head, {"bold": True, "code": False})]
            wr = wrap_runs(head_runs, 26 * s, L.CW - int(22 * s), s)
            hlh = int(40 * s)
            hh = len(wr) * hlh
            y = doc.y
            d = doc.draw
            d.rounded_rectangle([L.MX, y + 4, L.MX + int(6 * s), y + hh - 4], radius=int(3 * s), fill=ACCENT)
            for li, ln in enumerate(wr):
                draw_runs_at(d, L.MX + int(20 * s), y + li * hlh, line_to_runs(ln, bold=True),
                             26 * s, s, color=INK, bold_color=INK, bg_code=False)
            doc.y = y + hh + int(12 * s)
        for r in pre[1:]:
            txt = "  ".join(c.strip() for c in r if c.strip())
            if txt:
                draw_rich_lines(doc, [(txt, {"bold": False, "code": False})], L.MX, 21 * s, L.CW, 34 * s, s,
                                color=MUTED, gap_after=int(4 * s))
        doc.y += int(14 * s)
    header = [c.strip() for c in table[0]]
    body = table[1:]
    flags = []
    for r in body:
        joined = " ".join(r)
        flags.append(("合计" in joined or "小计" in joined))
    draw_table(doc, header, body, L.MX, L.CW, s, size=21 * s, rich=False,
               row_bold_flags=flags, pad_x=12, pad_y=10)


# ---------- TXT ----------
def is_sep_line(line):
    return bool(re.fullmatch(r"-{10,}", line.strip()))


def render_txt(doc, path, title, badge, label_base):
    L = doc.L
    s = L.s
    doc.new_page(title=title, badge=badge, subline=label_base)
    text = open(path, encoding="utf-8-sig").read().replace("\r\n", "\n").replace("\r", "\n")
    lines = [clean_text(l).rstrip() for l in text.split("\n")]
    non_empty = [l for l in lines if l.strip()]
    sep_idx = [i for i, l in enumerate(lines) if is_sep_line(l)]

    # 检测「固定列宽表格」型 txt（如补助逐日台账）
    structured = False
    if sep_idx:
        pre = [l for l in lines[:sep_idx[0]] if l.strip()]
        # 在分隔线前找表头行：含 2+ 空格分隔的多个词组
        if pre:
            header_idx = None
            for k in range(len(pre) - 1, -1, -1):
                parts = re.split(r"\s{2,}", pre[k].strip())
                if len(parts) >= 4:
                    header_idx = k
                    break
            if header_idx is not None:
                cols = re.split(r"\s{2,}", pre[header_idx].strip())
                if len(cols) >= 4:
                    structured = True

    if structured:
        pre = [l for l in lines[:sep_idx[0]] if l.strip()]
        # 重新在原始 lines 定位 header 行
        header_line_no = None
        for idx in range(sep_idx[0]):
            if lines[idx].strip() and len(re.split(r"\s{2,}", lines[idx].strip())) >= 4:
                header_line_no = idx
                break
        # 标题 / 说明
        head_blocks = [l.strip() for l in lines[:header_line_no] if l.strip()]
        cols = re.split(r"\s{2,}", lines[header_line_no].strip())
        # 标题块
        if head_blocks:
            y = doc.y
            d = doc.draw
            d.rounded_rectangle([L.MX, y + 4, L.MX + int(8 * s), y + int(44 * s)], radius=int(4 * s), fill=ACCENT)
            d.text((L.MX + int(22 * s), y), head_blocks[0], font=get_font(29 * s, bold=True), fill=INK)
            doc.y = y + int(58 * s)
            for note in head_blocks[1:]:
                draw_rich_lines(doc, [(note, {"bold": False, "code": False})], L.MX, 21 * s, L.CW, 34 * s, s,
                                color=MUTED, gap_after=int(3 * s))
        doc.y += int(14 * s)
        # 表格段
        end_first = sep_idx[0]
        next_sep = sep_idx[1] if len(sep_idx) > 1 else len(lines)
        rows = []
        flags = []
        for l in lines[end_first + 1:next_sep]:
            if not l.strip() or is_sep_line(l):
                continue
            parts = re.split(r"\s{2,}", l.strip())
            if len(parts) < len(cols):
                # 描述中含空格等，把多余部分合并到最后一列
                parts = parts[: len(cols) - 1] + [" ".join(parts[len(cols) - 1:])]
            parts = parts[: len(cols)]
            m_total = re.match(r"^合计\s+([\d.]+\s*天)\s+(.*)$", l.strip())
            if m_total:
                # 合计行：天数放补助天数列（倒数第二列），算式放最后一列
                row = [""] * len(cols)
                row[0] = "合计"
                idx_day = next((k for k, c in enumerate(cols) if "天数" in c), len(cols) - 2)
                row[idx_day] = m_total.group(1)
                row[-1] = m_total.group(2)
                rows.append(row)
                flags.append(True)
            else:
                rows.append(parts)
                flags.append(False)
        draw_table(doc, cols, rows, L.MX, L.CW, s, size=21 * s, rich=False,
                   row_bold_flags=flags, pad_x=12, pad_y=10)
        doc.y += int(18 * s)
        # 表格之后的内容（合计若在第二个分隔线后也处理）
        rest_start = next_sep + 1
        rest = lines[rest_start:] if next_sep < len(lines) else []
        # 若合计行未在表格段中出现，单独处理
        blocks = []
        for l in rest:
            if not l.strip():
                blocks.append(("gap", ""))
            elif l.strip().startswith("【"):
                blocks.append(("h", l.strip()))
            elif l.strip().startswith("合计"):
                blocks.append(("total", l.strip()))
            elif l.strip().startswith("结论"):
                blocks.append(("concl", l.strip()))
            else:
                blocks.append(("p", l.strip()))
        for kind, txt in blocks:
            if kind == "gap":
                doc.y += int(8 * s)
            elif kind == "h":
                doc.y += int(6 * s)
                hsize = 24 * s
                f = get_font(hsize, bold=True)
                wr = wrap_runs([(txt, {"bold": True, "code": False})], hsize, L.CW, s)
                ensure_h = len(wr) * int(38 * s)
                doc.ensure(ensure_h + int(10 * s))
                for ln in wr:
                    doc.ensure(int(38 * s))
                    draw_runs_at(doc.draw, L.MX, doc.y, line_to_runs(ln, bold=True),
                                 hsize, s, color=PRIMARY, bold_color=PRIMARY, bg_code=False)
                    doc.y += int(38 * s)
                doc.y += int(4 * s)
            elif kind == "total":
                doc.y += int(6 * s)
                tot_runs = [(txt, {"bold": True, "code": False})]
                pad = int(16 * s)
                wr = wrap_runs(tot_runs, 23 * s, L.CW - 2 * pad, s)
                h = len(wr) * int(36 * s) + 2 * pad
                doc.ensure(h + int(8 * s))
                y0 = doc.y
                d = doc.draw
                d.rounded_rectangle([L.MX, y0, L.MX + L.CW, y0 + h], radius=int(8 * s), fill=TOTAL_BG)
                d.rounded_rectangle([L.MX, y0, L.MX + int(6 * s), y0 + h], radius=int(3 * s), fill=PRIMARY)
                ty = y0 + pad
                for ln in wr:
                    draw_runs_at(d, L.MX + pad + int(4 * s), ty, line_to_runs(ln, bold=True),
                                 23 * s, s, color=PRIMARY, bold_color=PRIMARY, bg_code=False)
                    ty += int(36 * s)
                doc.y = y0 + h + int(10 * s)
            elif kind == "concl":
                doc.y += int(6 * s)
                pad = int(16 * s)
                wr = wrap_runs([(txt, {"bold": True, "code": False})], 23 * s, L.CW - 2 * pad, s)
                h = len(wr) * int(36 * s) + 2 * pad
                doc.ensure(h + int(8 * s))
                y0 = doc.y
                d = doc.draw
                d.rounded_rectangle([L.MX, y0, L.MX + L.CW, y0 + h], radius=int(8 * s), fill=(243, 247, 251))
                d.rounded_rectangle([L.MX, y0, L.MX + int(6 * s), y0 + h], radius=int(3 * s), fill=ACCENT)
                ty = y0 + pad
                for ln in wr:
                    draw_runs_at(d, L.MX + pad + int(4 * s), ty, line_to_runs(ln, bold=True),
                                 23 * s, s, color=INK, bold_color=INK, bg_code=False)
                    ty += int(36 * s)
                doc.y = y0 + h + int(10 * s)
            else:
                body = re.sub(r"^\s+", "", txt)
                draw_rich_lines(doc, [(body, {"bold": False, "code": False})], L.MX, 22 * s, L.CW, int(36 * s), s,
                                color=(45, 58, 72), gap_after=int(4 * s))
        return

    # 普通 txt：按段落 / 等宽表格通用渲染
    if sep_idx:
        # 有分隔线但非结构化表格：按等宽网格渲染
        grid_start = sep_idx[0] + 1
        grid_end = sep_idx[1] if len(sep_idx) > 1 else len(lines)
        grid_lines = [l for l in lines[grid_start:grid_end] if l.strip()]
        maxw = max((display_width(l) for l in grid_lines), default=80)
        u = min(13.2 * s, L.CW / max(maxw, 1))
        line_h = int(u * 3.1)
        cjk_size = int(round(2 * u * 0.96))
        mono_size = int(round(u / 0.6))
        f_cjk = get_font(cjk_size)
        f_cjk_b = get_font(cjk_size, bold=True)
        f_mono = get_font(mono_size)
        f_mono_b = get_font(mono_size, bold=True)
        # 标题/说明
        pre = [l for l in lines[:sep_idx[0]] if l.strip()]
        if pre:
            doc.y = draw_rich_lines(doc, [(pre[0], {"bold": True})], L.MX, 28 * s, L.CW, int(40 * s), s)
            for note in pre[1:]:
                doc.y = draw_rich_lines(doc, [(note, {"bold": False})], L.MX, 21 * s, L.CW, int(33 * s), s, color=MUTED)
            doc.y += int(10 * s)

        def draw_grid_line(text, bold=False, fill=None):
            doc.ensure(line_h)
            d = doc.draw
            y = doc.y
            if fill:
                d.rectangle([L.MX - int(8 * s), y, L.MX + L.CW + int(8 * s), y + line_h], fill=fill)
            cx = L.MX
            for ch in text:
                cw = display_width(ch)
                if ch != " ":
                    if cw == 2:
                        d.text((cx, y), ch, font=f_cjk_b if bold else f_cjk, fill=INK)
                    else:
                        d.text((cx, y), ch, font=f_mono_b if bold else f_mono, fill=INK)
                cx += cw * u
            doc.y += line_h

        for k, l in enumerate(grid_lines):
            draw_grid_line(l, bold=(k == 0), fill=(238, 243, 248) if k == 0 else None)
        doc.y += int(10 * s)
        post = lines[grid_end + 1:]
        for l in post:
            if not l.strip():
                doc.y += int(6 * s)
            elif l.strip().startswith("【"):
                doc.y += int(8 * s)
                draw_rich_lines(doc, [(l.strip(), {"bold": True})], L.MX, 24 * s, L.CW, int(38 * s), s, color=PRIMARY)
            else:
                draw_rich_lines(doc, [(re.sub(r"^\s+", "", l), {"bold": False})], L.MX, 22 * s, L.CW, int(36 * s), s)
        return

    # 纯段落文本
    if non_empty:
        title_line = non_empty[0]
        y = doc.y
        d = doc.draw
        d.rounded_rectangle([L.MX, y + 4, L.MX + int(8 * s), y + int(42 * s)], radius=int(4 * s), fill=ACCENT)
        doc.y = y
        doc.y = draw_rich_lines(doc, [(title_line, {"bold": True})], L.MX + int(22 * s), 28 * s, L.CW - int(22 * s),
                                int(44 * s), s)
        doc.y += int(14 * s)
        for l in non_empty[1:]:
            draw_rich_lines(doc, [(l.strip(), {"bold": False})], L.MX, 24 * s, L.CW, int(40 * s), s,
                            color=(40, 52, 66), gap_after=int(6 * s))


# ---------- 主流程 ----------
def group_label(dirname):
    if "票据本体" in dirname:
        return "body"
    if "附件" in dirname:
        return "attach"
    return "other"


def collect_record_files(record_dir):
    """返回 [(group, rel_label, fullpath)]：票据本体在前，附件按文件名排序。"""
    items = []
    body_dir = attach_dir = None
    for d in sorted(os.listdir(record_dir)):
        full = os.path.join(record_dir, d)
        if not os.path.isdir(full):
            continue
        if "票据本体" in d:
            body_dir = full
        elif "附件" in d:
            attach_dir = full
    for grp, d in (("body", body_dir), ("attach", attach_dir)):
        if not d:
            continue
        for f in sorted(os.listdir(d)):
            if f == ".DS_Store" or f.startswith("."):
                continue
            full = os.path.join(d, f)
            if os.path.isfile(full):
                items.append((grp, f, full))
    return items


def make_batch_label(invoice_dir):
    base = os.path.basename(invoice_dir.rstrip("/"))
    return base.replace("发票目录-", "")


def main():
    ap = argparse.ArgumentParser(description="为发票归档目录生成 A4 打印版 PDF")
    ap.add_argument("invoice_dir", help="发票目录（内含 01-xxx、02-xxx 记录文件夹与 归档清单.md）")
    ap.add_argument("--out", default=None, help="打印版输出目录，默认 <发票目录>/00-打印版")
    ap.add_argument("--dpi", type=int, default=200)
    ap.add_argument("--only", nargs="*", default=None, help="只处理指定编号，如 00 01 06")
    ap.add_argument("--pages-dir", default=None, help="调试：把每份 PDF 首页导出 PNG 到该目录")
    args = ap.parse_args()

    invoice_dir = os.path.abspath(args.invoice_dir)
    out_dir = os.path.abspath(args.out) if args.out else os.path.join(invoice_dir, "00-打印版")
    os.makedirs(out_dir, exist_ok=True)
    L = Layout(args.dpi)
    batch = make_batch_label(invoice_dir)

    # 批次副标题：尝试从 归档清单.md 的 H1 取
    md_path = os.path.join(invoice_dir, "归档清单.md")
    batch_line = batch
    md_title = f"发票归档清单 · {batch}"
    if os.path.exists(md_path):
        first = open(md_path, encoding="utf-8-sig").readline().strip()
        if first.startswith("# "):
            md_title = first[2:].strip()
            batch_line = md_title.split("·", 1)[-1].strip() if "·" in md_title else batch

    only = set(args.only) if args.only else None
    notes = load_record_notes(md_path)
    results = []

    # 00 归档清单
    if os.path.exists(md_path) and (only is None or "00" in only):
        doc = A4Doc(L, batch_line)
        render_markdown(doc, md_path, md_title, "00 · 归档清单", "归档清单.md · 结构化打印版")
        out = os.path.join(out_dir, "00-归档清单.pdf")
        doc.save(out)
        results.append(("00", out, len(doc.pages)))
        print(f"[00] {os.path.basename(out)}  {len(doc.pages)} 页  {os.path.getsize(out)/1024:.0f} KB")

    # 记录文件夹
    records = []
    for d in sorted(os.listdir(invoice_dir)):
        full = os.path.join(invoice_dir, d)
        if not os.path.isdir(full):
            continue
        m = re.match(r"^(\d{2})-", d)
        if not m:
            continue
        if os.path.abspath(full) == out_dir:
            continue
        # 只认带 票据本体/附件 子目录的记录文件夹
        if not any(("票据本体" in x or "附件" in x) and os.path.isdir(os.path.join(full, x)) for x in os.listdir(full)):
            continue
        records.append((m.group(1), d, full))
    records.sort(key=lambda x: x[0])
    check_numbering_order(records, load_record_dates(md_path))
    total_records = len(records)

    for num, dname, full in records:
        if only is not None and num not in only:
            continue
        files = collect_record_files(full)
        if not files:
            continue
        attach_total = sum(1 for g, _, _ in files if g == "attach")
        # 页眉主标题去掉文件名前缀序号（01-），文件名仍保留序号
        disp_title = re.sub(r"^\d{2}-", "", dname)
        doc = A4Doc(L, batch_line)
        doc.note = notes.get(num, "")
        attach_seen = 0
        for grp, fname, fpath in files:
            ext = os.path.splitext(fname)[1].lower()
            if grp == "body":
                badge = "★ 票据本体"
                label = f"★票据本体 / {fname}"
            else:
                attach_seen += 1
                badge = f"☆ 附件 {attach_seen}/{attach_total}"
                label = f"☆附件 / {fname}"
            if ext == ".pdf":
                render_pdf_file(doc, fpath, disp_title, badge, label)
            elif ext in (".png", ".jpg", ".jpeg", ".webp"):
                render_image_file(doc, fpath, disp_title, badge, label)
            elif ext == ".csv":
                render_csv(doc, fpath, disp_title, badge, label)
            elif ext == ".txt":
                render_txt(doc, fpath, disp_title, badge, label)
            else:
                doc.new_page(title=disp_title, badge=badge, subline=label)
                draw_rich_lines(doc, [(f"（暂不支持直接打印的文件类型：{ext}）", {"bold": False})],
                                L.MX, 24 * L.s, L.CW, 38 * L.s, L.s)
        out = os.path.join(out_dir, f"{dname}.pdf")
        doc.save(out)
        results.append((num, out, len(doc.pages)))
        print(f"[{num}] {os.path.basename(out)}  {len(doc.pages)} 页  {os.path.getsize(out)/1024:.0f} KB")

    # 调试导出首页预览
    if args.pages_dir:
        os.makedirs(args.pages_dir, exist_ok=True)
        for num, path, pages in results:
            pdf = pdfium.PdfDocument(path)
            for idx in range(min(pages, 2)):
                im = pdf[idx].render(scale=0.5).to_pil().convert("RGB")
                im.save(os.path.join(args.pages_dir, f"{num}_p{idx+1}.png"))
            pdf.close()

    print(f"\n输出目录：{out_dir}（{len(results)} 份 PDF）")


if __name__ == "__main__":
    main()
