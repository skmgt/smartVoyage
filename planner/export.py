# -*- Coding:UTF-8 -*- #
"""
@filename:export.py
@author:skmgt
@time:2026-12-15

行程方案导出层：把 planner 产出的 Itinerary 渲染成 Word（.docx）与 PDF。

设计要点：
    - 两种格式共用 build_report() 的板块数据，保证 Word 与 PDF 内容完全一致，
      不会出现「Word 有预算表、PDF 没有」这类偏差；
    - 只做渲染，不做任何规划决策，输入就是 engine.py 已经算好的 Itinerary；
    - 中文字体在 Windows 下优先嵌入 微软雅黑/宋体，找不到时回退到
      reportlab 内置的 STSong-Light（CID 字体，不嵌入但能正常显示中文）。

上下游：
    上游：app.py 的 /api/trip/answer 在收集齐槽位后调用 plan()，再把结果交给本模块；
    下游：写到 data/exports/ 目录，由 FileResponse 返回给浏览器下载。
"""
from __future__ import annotations

import os
import re
from datetime import datetime
from pathlib import Path
from typing import Any

from .models import Itinerary

# 导出目录：与 POI 数据同级放在 data/exports，便于用户直接去文件夹里取文件
EXPORT_DIR = Path(__file__).resolve().parent.parent / "data" / "exports"

# 行程条目类型 → 中文标签；PDF/Word 里直接展示中文
# 注意模型里的枚举是 transfer（通行），这里同时保留 transport 作为兼容键
_KIND_LABELS = {
    "sight": "景点",
    "meal": "餐饮",
    "rest": "休息",
    "transfer": "通行",
    "transport": "交通",
}

# 交通方式 → 中文
_MODE_LABELS = {
    "walk": "步行",
    "metro": "地铁",
    "bus": "公交",
    "taxi": "打车",
    "train": "火车",
    "flight": "航班",
    "none": "—",
}


def _hhmm(value: datetime | None) -> str:
    """把 datetime 格式化成 HH:MM；None 返回占位符。"""
    return value.strftime("%H:%M") if value else "--:--"


def _money(value: float | None) -> str:
    """金额统一保留整数，避免 1508.3 这类小数影响阅读。"""
    if value is None:
        return "—"
    return f"¥{value:,.0f}"


def build_report(itinerary: Itinerary) -> dict[str, Any]:
    """把 Itinerary 拍平成「标题 + 概览 + 每日 + 预算 + 指标 + 提示」的结构。

    返回：
        {
          "title", "subtitle",
          "summary": [(label, value), ...],
          "days": [{"heading", "window", "rows": [[时间, 安排, 门票, 通行]], "note"}],
          "budget": {"rows": [[项目, 金额]], "notes": [...]},
          "metrics": [(label, value), ...],
          "warnings": [str],
          "footer": str,
        }
    两种导出格式都只依赖这个结构，改版式时不必重复写业务逻辑。
    """
    request = itinerary.request
    start = itinerary.start_date
    end = itinerary.end_date

    title = f"{itinerary.city} {itinerary.days} 天行程方案"
    subtitle = (
        f"{start.isoformat()} ~ {end.isoformat()}　"
        f"{request.travelers} 人　节奏：{request.pace}　版本：v{itinerary.version}"
    )

    # 概览：把用户最关心的几个决策点放一行一条，方便打印后快速核对
    summary: list[tuple[str, str]] = [
        ("出行城市", itinerary.city),
        ("出发地", request.origin or "未指定"),
        ("日期", f"{start.isoformat()} 至 {end.isoformat()}（{itinerary.days} 天）"),
        ("人数", f"{request.travelers} 人"),
        ("预算", _money(itinerary.budget.budget) if itinerary.budget.budget else "不限"),
        ("偏好", "、".join(request.preferences) or "未指定"),
        ("必去", "、".join(request.must_visit) or "无"),
        ("住宿", itinerary.budget.lodging_area or "未指定"),
    ]
    if itinerary.intercity.summary:
        summary.append(("城际交通", itinerary.intercity.summary))

    # 每日安排：时间 / 安排 / 门票 / 从上一站过来的通行
    days = []
    for day in itinerary.days_plan:
        rows = []
        for item in day.items:
            kind = _KIND_LABELS.get(item.kind, item.kind)
            travel = ""
            if item.travel_from_prev_minutes:
                mode = _MODE_LABELS.get(item.travel_mode or "none", item.travel_mode or "")
                travel = f"{mode} {item.travel_from_prev_minutes} 分钟 / {item.travel_distance_km:.2f} km"
            rows.append([
                f"{_hhmm(item.start)}–{_hhmm(item.end)}",
                f"[{kind}] {item.title}",
                _money(item.ticket_price) if item.ticket_price else "免费",
                travel,
            ])
        days.append({
            "heading": f"{day.date.isoformat()}（{_weekday_cn(day.date)}）",
            "window": f"可用时间 {_hhmm(day.window_start)}–{_hhmm(day.window_end)}",
            "rows": rows,
            "note": (
                f"当日通行约 {day.total_travel_km:.2f} km，游览 {day.total_sight_minutes} 分钟"
                + ("；" + "；".join(day.warnings) if day.warnings else "")
            ),
        })

    budget = itinerary.budget
    budget_rows = [
        ["门票", _money(budget.tickets)],
        ["城际交通", _money(budget.intercity)],
        ["住宿", _money(budget.lodging)],
        ["餐饮", _money(budget.meals)],
        ["市内交通", _money(budget.local_transport)],
        ["合计", _money(budget.total)],
        ["人均", _money(budget.per_person)],
        ["预算余量", _money(budget.delta) if budget.budget else "未设置预算"],
    ]
    budget_notes = [budget.lodging_note] if budget.lodging_note else []
    budget_notes.extend(budget.suggestions)

    metrics = itinerary.metrics
    metric_rows = [
        ("景点数量", f"{metrics.total_sights} 个"),
        ("开放时间冲突", f"{metrics.open_time_conflicts} 处"),
        ("必去项缺失", "、".join(metrics.must_visit_missing) or "无"),
        ("总通行距离", f"{metrics.total_travel_km:.2f} km"),
        ("最长单日", f"{metrics.max_daily_minutes} 分钟"),
        ("过载天数", f"{metrics.overload_days} 天"),
        ("雨天室外景点", f"{metrics.rain_day_outdoor_sights} 个"),
        ("约束满足评分", f"{metrics.constraint_score:.2f}"),
    ]

    footer = (
        f"生成时间：{itinerary.generated_at.strftime('%Y-%m-%d %H:%M')}\n"
        f"{itinerary.data_note}"
    )

    return {
        "title": title,
        "subtitle": subtitle,
        "summary": summary,
        "days": days,
        "budget": {"rows": budget_rows, "notes": [n for n in budget_notes if n]},
        "metrics": metric_rows,
        "warnings": list(itinerary.warnings),
        "footer": footer,
    }


def _weekday_cn(value) -> str:
    """date → 中文星期（周一…周日），与前端展示保持一致。"""
    return "周" + "一二三四五六日"[value.weekday()]


def safe_filename(itinerary: Itinerary, suffix: str) -> str:
    """生成可下载的文件名：城市-起始日-天数-时间戳.扩展名。

    只保留中文、字母、数字、下划线和短横线，避免城市名里的空格或符号
    在 Content-Disposition 里出问题。
    """
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    raw = f"{itinerary.city}-{itinerary.start_date.isoformat()}-{itinerary.days}天-{stamp}"
    cleaned = re.sub(r"[^\w\u4e00-\u9fff-]+", "_", raw)
    return f"{cleaned}.{suffix}"


# ---------------------------------------------------------------- Word

def export_docx(itinerary: Itinerary, path: str | Path) -> Path:
    """把行程写成 Word 文档，返回实际写入的路径。

    版式：
        标题（居中加粗）→ 副标题 → 一、行程概览（表）→ 二、每日安排（每天一张表）
        → 三、费用估算（表）→ 四、约束校验（表）→ 五、提示 → 数据说明
    """
    from docx import Document
    from docx.enum.text import WD_ALIGN_PARAGRAPH
    from docx.oxml.ns import qn
    from docx.shared import Pt

    report = build_report(itinerary)
    doc = Document()

    # 全局正文字体：西文 Calibri + 中文微软雅黑，避免默认宋体显得过时
    style = doc.styles["Normal"]
    style.font.name = "Calibri"
    style.font.size = Pt(10.5)
    style.element.rPr.rFonts.set(qn("w:eastAsia"), "微软雅黑")

    heading = doc.add_heading(report["title"], level=0)
    heading.alignment = WD_ALIGN_PARAGRAPH.CENTER

    subtitle = doc.add_paragraph(report["subtitle"])
    subtitle.alignment = WD_ALIGN_PARAGRAPH.CENTER

    def add_table(rows: list[list[str]], widths: list[float] | None = None):
        """生成带边框的表格；首行自动加粗作为表头。"""
        if not rows:
            return
        table = doc.add_table(rows=len(rows), cols=len(rows[0]))
        table.style = "Table Grid"
        for r, row in enumerate(rows):
            for c, value in enumerate(row):
                cell = table.cell(r, c)
                cell.text = str(value)
                if r == 0:
                    for run in cell.paragraphs[0].runs:
                        run.bold = True
        # 可选列宽（单位：英寸），主要用于「时间/安排」这种宽窄差异大的表
        if widths:
            for row in table.rows:
                for idx, width in enumerate(widths[: len(row.cells)]):
                    row.cells[idx].width = width

    # 一、行程概览
    doc.add_heading("一、行程概览", level=1)
    add_table([["项目", "内容"]] + [[k, v] for k, v in report["summary"]], widths=[1.4, 4.6])

    # 二、每日安排
    doc.add_heading("二、每日安排", level=1)
    for day in report["days"]:
        doc.add_heading(day["heading"], level=2)
        doc.add_paragraph(day["window"])
        add_table(
            [["时间", "安排", "门票", "通行"]] + day["rows"],
            widths=[1.3, 3.0, 0.9, 1.8],
        )
        if day["note"]:
            doc.add_paragraph(day["note"])

    # 三、费用估算
    doc.add_heading("三、费用估算", level=1)
    add_table([["项目", "金额"]] + report["budget"]["rows"], widths=[2.0, 1.6])
    for note in report["budget"]["notes"]:
        doc.add_paragraph(note)

    # 四、约束校验
    doc.add_heading("四、约束校验", level=1)
    add_table([["指标", "结果"]] + [[k, v] for k, v in report["metrics"]], widths=[2.4, 3.0])

    # 五、提示
    if report["warnings"]:
        doc.add_heading("五、提示", level=1)
        for warning in report["warnings"]:
            doc.add_paragraph(warning, style="List Bullet")

    doc.add_paragraph(report["footer"])

    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    doc.save(str(target))
    return target


# ---------------------------------------------------------------- PDF

# 字体缓存：reportlab 注册字体是全局操作，重复注册同名会报错
_PDF_FONT_NAME: str | None = None


def _register_pdf_font() -> str:
    """注册一个能显示中文的字体，返回字体名。

    优先嵌入系统字体（保证任何阅读器显示一致），找不到时退回 CID 字体。
    注册结果缓存，多次导出只做一次。
    """
    global _PDF_FONT_NAME
    if _PDF_FONT_NAME:
        return _PDF_FONT_NAME

    from reportlab.pdfbase import pdfmetrics
    from reportlab.pdfbase.cidfonts import UnicodeCIDFont
    from reportlab.pdfbase.ttfonts import TTFont

    # 常见中文字体路径；.ttc 需要指定子字体序号
    candidates = [
        (r"C:\Windows\Fonts\msyh.ttc", 0),
        (r"C:\Windows\Fonts\msyhbd.ttc", 0),
        (r"C:\Windows\Fonts\simsun.ttc", 0),
        (r"C:\Windows\Fonts\simhei.ttf", None),
        (r"C:\Windows\Fonts\Deng.ttf", None),
        ("/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc", 0),
        ("/System/Library/Fonts/PingFang.ttc", 0),
    ]
    for font_path, index in candidates:
        if not os.path.exists(font_path):
            continue
        try:
            kwargs = {"subfontIndex": index} if index is not None else {}
            pdfmetrics.registerFont(TTFont("SmartVoyageCJK", font_path, **kwargs))
            _PDF_FONT_NAME = "SmartVoyageCJK"
            return _PDF_FONT_NAME
        except Exception:
            continue

    # 兜底：CID 字体不嵌入，但 reportlab 自带，肯定能显示中文
    pdfmetrics.registerFont(UnicodeCIDFont("STSong-Light"))
    _PDF_FONT_NAME = "STSong-Light"
    return _PDF_FONT_NAME


def export_pdf(itinerary: Itinerary, path: str | Path) -> Path:
    """把行程写成 PDF（A4，表格版式与 Word 对齐）。"""
    from reportlab.lib import colors
    from reportlab.lib.pagesizes import A4
    from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
    from reportlab.lib.units import mm
    from reportlab.platypus import (
        Paragraph,
        SimpleDocTemplate,
        Spacer,
        Table,
        TableStyle,
    )

    font = _register_pdf_font()
    report = build_report(itinerary)

    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)

    doc = SimpleDocTemplate(
        str(target),
        pagesize=A4,
        leftMargin=18 * mm,
        rightMargin=18 * mm,
        topMargin=16 * mm,
        bottomMargin=16 * mm,
        title=report["title"],
        author="SmartVoyage",
    )

    base = getSampleStyleSheet()
    # 正文/标题都显式指定字体，否则中文会变成黑方块
    title_style = ParagraphStyle(
        "SVTitle", parent=base["Title"], fontName=font, fontSize=20, leading=26, spaceAfter=6
    )
    sub_style = ParagraphStyle(
        "SVSub", parent=base["Normal"], fontName=font, fontSize=9.5,
        leading=14, textColor=colors.HexColor("#555555"), alignment=1, spaceAfter=10,
    )
    h1 = ParagraphStyle(
        "SVH1", parent=base["Heading1"], fontName=font, fontSize=13.5,
        leading=18, spaceBefore=12, spaceAfter=6, textColor=colors.HexColor("#1f3b57"),
    )
    h2 = ParagraphStyle(
        "SVH2", parent=base["Heading2"], fontName=font, fontSize=11,
        leading=16, spaceBefore=8, spaceAfter=4, textColor=colors.HexColor("#2c4f6e"),
    )
    body = ParagraphStyle(
        "SVBody", parent=base["Normal"], fontName=font, fontSize=9, leading=13
    )
    small = ParagraphStyle(
        "SVSmall", parent=body, fontSize=8, leading=11, textColor=colors.HexColor("#666666")
    )

    def table(data: list[list[str]], widths: list[float] | None = None) -> Table:
        """统一样式的表格：浅色表头 + 细边框，单元格文字自动换行。"""
        rows = [[Paragraph(str(cell), body) for cell in row] for row in data]
        t = Table(rows, colWidths=widths, repeatRows=1, hAlign="LEFT")
        t.setStyle(TableStyle([
            ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#e8eef5")),
            ("GRID", (0, 0), (-1, -1), 0.4, colors.HexColor("#c2cdd8")),
            ("VALIGN", (0, 0), (-1, -1), "TOP"),
            ("LEFTPADDING", (0, 0), (-1, -1), 5),
            ("RIGHTPADDING", (0, 0), (-1, -1), 5),
            ("TOPPADDING", (0, 0), (-1, -1), 3),
            ("BOTTOMPADDING", (0, 0), (-1, -1), 3),
        ]))
        return t

    # A4 去掉左右边距后约 174mm，表格列宽按这个总量分配
    full = 174 * mm
    story: list = [
        Paragraph(report["title"], title_style),
        Paragraph(report["subtitle"], sub_style),
    ]

    story.append(Paragraph("一、行程概览", h1))
    story.append(table([["项目", "内容"]] + [[k, v] for k, v in report["summary"]],
                       [38 * mm, full - 38 * mm]))

    story.append(Paragraph("二、每日安排", h1))
    for day in report["days"]:
        story.append(Paragraph(day["heading"], h2))
        story.append(Paragraph(day["window"], small))
        story.append(table(
            [["时间", "安排", "门票", "通行"]] + day["rows"],
            [24 * mm, 72 * mm, 18 * mm, full - 114 * mm],
        ))
        if day["note"]:
            story.append(Paragraph(day["note"], small))
        story.append(Spacer(1, 4))

    story.append(Paragraph("三、费用估算", h1))
    story.append(table([["项目", "金额"]] + report["budget"]["rows"],
                       [50 * mm, 40 * mm]))
    for note in report["budget"]["notes"]:
        story.append(Paragraph(note, small))

    story.append(Paragraph("四、约束校验", h1))
    story.append(table([["指标", "结果"]] + [[k, v] for k, v in report["metrics"]],
                       [55 * mm, full - 55 * mm]))

    if report["warnings"]:
        story.append(Paragraph("五、提示", h1))
        for warning in report["warnings"]:
            story.append(Paragraph(f"• {warning}", body))

    story.append(Spacer(1, 10))
    for line in report["footer"].splitlines():
        story.append(Paragraph(line, small))

    doc.build(story)
    return target


def export_itinerary(itinerary: Itinerary, fmt: str) -> Path:
    """按格式导出并返回文件路径；fmt 只接受 docx / pdf。"""
    fmt = (fmt or "").lower().lstrip(".")
    if fmt == "docx":
        return export_docx(itinerary, EXPORT_DIR / safe_filename(itinerary, "docx"))
    if fmt == "pdf":
        return export_pdf(itinerary, EXPORT_DIR / safe_filename(itinerary, "pdf"))
    raise ValueError(f"不支持的导出格式：{fmt}（仅支持 docx / pdf）")
