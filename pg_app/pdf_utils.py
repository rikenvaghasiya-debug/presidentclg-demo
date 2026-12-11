"""Reusable ReportLab PDF generation helpers for PG Management System."""

from io import BytesIO
from xml.sax.saxutils import escape

from django.http import HttpResponse
from django.utils import timezone
from reportlab.lib import colors
from reportlab.lib.pagesizes import A4, landscape
from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
from reportlab.lib.units import mm
from reportlab.platypus import (
    Paragraph,
    SimpleDocTemplate,
    Spacer,
    Table,
    TableStyle,
)

PRIMARY_DARK = colors.HexColor("#0f172a")
PRIMARY_INDIGO = colors.HexColor("#4f46e5")
LIGHT_INDIGO = colors.HexColor("#eef2ff")
SLATE_TEXT = colors.HexColor("#1e293b")
MUTED_TEXT = colors.HexColor("#64748b")
BORDER_COLOR = colors.HexColor("#cbd5e1")
ROW_ALT = colors.HexColor("#f8fafc")


def _safe_text(value):
    """Format a value safely for ReportLab Paragraph XML."""
    if value is None or value == "":
        return "-"
    return escape(str(value))


def _create_styles():
    """Return consistent paragraph styles for PDF reports."""
    base = getSampleStyleSheet()
    return {
        "banner_title": ParagraphStyle(
            "BannerTitle",
            parent=base["Heading1"],
            fontName="Helvetica-Bold",
            fontSize=16,
            leading=20,
            textColor=colors.white,
            spaceAfter=2,
        ),
        "banner_subtitle": ParagraphStyle(
            "BannerSubtitle",
            parent=base["Normal"],
            fontName="Helvetica",
            fontSize=9.5,
            leading=13,
            textColor=colors.HexColor("#c7d2fe"),
        ),
        "section_title": ParagraphStyle(
            "SectionTitle",
            parent=base["Heading2"],
            fontName="Helvetica-Bold",
            fontSize=11.5,
            leading=15,
            textColor=PRIMARY_DARK,
            spaceBefore=10,
            spaceAfter=5,
        ),
        "stat_label": ParagraphStyle(
            "StatLabel",
            parent=base["Normal"],
            fontName="Helvetica-Bold",
            fontSize=7.5,
            leading=10,
            textColor=MUTED_TEXT,
        ),
        "stat_value": ParagraphStyle(
            "StatValue",
            parent=base["Normal"],
            fontName="Helvetica-Bold",
            fontSize=12,
            leading=15,
            textColor=PRIMARY_DARK,
        ),
        "th": ParagraphStyle(
            "TableHeader",
            parent=base["Normal"],
            fontName="Helvetica-Bold",
            fontSize=8.5,
            leading=11,
            textColor=colors.white,
        ),
        "td": ParagraphStyle(
            "TableCell",
            parent=base["Normal"],
            fontName="Helvetica",
            fontSize=8,
            leading=11,
            textColor=SLATE_TEXT,
        ),
        "kv_label": ParagraphStyle(
            "KVLabel",
            parent=base["Normal"],
            fontName="Helvetica-Bold",
            fontSize=8.5,
            leading=11,
            textColor=MUTED_TEXT,
        ),
        "kv_val": ParagraphStyle(
            "KVValue",
            parent=base["Normal"],
            fontName="Helvetica",
            fontSize=9,
            leading=12,
            textColor=SLATE_TEXT,
        ),
        "empty": ParagraphStyle(
            "EmptyText",
            parent=base["Normal"],
            fontName="Helvetica-Oblique",
            fontSize=9,
            leading=12,
            textColor=MUTED_TEXT,
        ),
    }


def _draw_page_chrome(canvas_obj, doc):
    """Draw footer with generation timestamp and page number on every page."""
    canvas_obj.saveState()
    page_w, _ = doc.pagesize
    generated = timezone.localtime().strftime("%d %b %Y, %I:%M %p")

    canvas_obj.setStrokeColor(BORDER_COLOR)
    canvas_obj.setLineWidth(0.5)
    canvas_obj.line(doc.leftMargin, 13 * mm, page_w - doc.rightMargin, 13 * mm)

    canvas_obj.setFont("Helvetica", 7.5)
    canvas_obj.setFillColor(MUTED_TEXT)
    canvas_obj.drawString(
        doc.leftMargin,
        8.5 * mm,
        f"Paying Guest Management System | Generated: {generated}",
    )
    canvas_obj.drawRightString(
        page_w - doc.rightMargin,
        8.5 * mm,
        f"Page {canvas_obj.getPageNumber()}",
    )
    canvas_obj.restoreState()


def _build_header_story(title, subtitle, summary_items, styles, avail_width):
    """Build the branded report header and optional KPI summary cards."""
    elements = []
    banner_table = Table(
        [
            [
                Paragraph(_safe_text(title), styles["banner_title"]),
            ],
            [
                Paragraph(_safe_text(subtitle), styles["banner_subtitle"]),
            ],
        ],
        colWidths=[avail_width],
    )
    banner_table.setStyle(
        TableStyle(
            [
                ("BACKGROUND", (0, 0), (-1, -1), PRIMARY_DARK),
                ("LEFTPADDING", (0, 0), (-1, -1), 14),
                ("RIGHTPADDING", (0, 0), (-1, -1), 14),
                ("TOPPADDING", (0, 0), (0, 0), 12),
                ("BOTTOMPADDING", (0, 0), (0, 0), 2),
                ("TOPPADDING", (0, 1), (0, 1), 0),
                ("BOTTOMPADDING", (0, 1), (0, 1), 12),
            ]
        )
    )
    elements.append(banner_table)
    elements.append(Spacer(1, 8))

    if summary_items:
        cols = len(summary_items)
        col_w = avail_width / cols
        row = [
            [
                Paragraph(_safe_text(label).upper(), styles["stat_label"]),
                Paragraph(_safe_text(val), styles["stat_value"]),
            ]
            for label, val in summary_items
        ]
        summary_table = Table([row], colWidths=[col_w] * cols)
        summary_table.setStyle(
            TableStyle(
                [
                    ("BACKGROUND", (0, 0), (-1, -1), LIGHT_INDIGO),
                    ("BOX", (0, 0), (-1, -1), 0.6, BORDER_COLOR),
                    ("INNERGRID", (0, 0), (-1, -1), 0.6, BORDER_COLOR),
                    ("LEFTPADDING", (0, 0), (-1, -1), 8),
                    ("RIGHTPADDING", (0, 0), (-1, -1), 8),
                    ("TOPPADDING", (0, 0), (-1, -1), 7),
                    ("BOTTOMPADDING", (0, 0), (-1, -1), 7),
                    ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
                ]
            )
        )
        elements.append(summary_table)
        elements.append(Spacer(1, 8))

    return elements


def _build_kv_section(title, pairs, styles, avail_width):
    """Build a 2-column key-value details section."""
    elements = [Paragraph(_safe_text(title), styles["section_title"])]
    if not pairs:
        elements.append(Paragraph("No details available.", styles["empty"]))
        return elements

    table_rows = [
        [
            Paragraph(_safe_text(label), styles["kv_label"]),
            Paragraph(_safe_text(value), styles["kv_val"]),
        ]
        for label, value in pairs
    ]
    kv_table = Table(
        table_rows,
        colWidths=[avail_width * 0.30, avail_width * 0.70],
    )
    kv_table.setStyle(
        TableStyle(
            [
                ("ROWBACKGROUNDS", (0, 0), (-1, -1), [colors.white, ROW_ALT]),
                ("BOX", (0, 0), (-1, -1), 0.6, BORDER_COLOR),
                ("INNERGRID", (0, 0), (-1, -1), 0.4, BORDER_COLOR),
                ("LEFTPADDING", (0, 0), (-1, -1), 8),
                ("RIGHTPADDING", (0, 0), (-1, -1), 8),
                ("TOPPADDING", (0, 0), (-1, -1), 5),
                ("BOTTOMPADDING", (0, 0), (-1, -1), 5),
                ("VALIGN", (0, 0), (-1, -1), "TOP"),
            ]
        )
    )
    elements.append(kv_table)
    elements.append(Spacer(1, 6))
    return elements


def _build_data_table_section(title, headers, rows, col_ratios, styles, avail_width):
    """Build a styled data table with repeating headers and wrapped cell text."""
    elements = []
    if title:
        elements.append(Paragraph(_safe_text(title), styles["section_title"]))

    if not rows:
        elements.append(Paragraph("No records found.", styles["empty"]))
        elements.append(Spacer(1, 6))
        return elements

    total_ratio = sum(col_ratios) if col_ratios else len(headers)
    ratios = col_ratios or [1] * len(headers)
    col_widths = [avail_width * (r / total_ratio) for r in ratios]

    table_data = [
        [Paragraph(_safe_text(h), styles["th"]) for h in headers]
    ]
    for row in rows:
        table_data.append(
            [Paragraph(_safe_text(cell), styles["td"]) for cell in row]
        )

    data_table = Table(table_data, colWidths=col_widths, repeatRows=1)
    data_table.setStyle(
        TableStyle(
            [
                ("BACKGROUND", (0, 0), (-1, 0), PRIMARY_INDIGO),
                ("ROWBACKGROUNDS", (0, 1), (-1, -1), [colors.white, ROW_ALT]),
                ("BOX", (0, 0), (-1, -1), 0.6, BORDER_COLOR),
                ("INNERGRID", (0, 0), (-1, -1), 0.4, BORDER_COLOR),
                ("LEFTPADDING", (0, 0), (-1, -1), 6),
                ("RIGHTPADDING", (0, 0), (-1, -1), 6),
                ("TOPPADDING", (0, 0), (-1, -1), 5),
                ("BOTTOMPADDING", (0, 0), (-1, -1), 5),
                ("VALIGN", (0, 0), (-1, -1), "TOP"),
            ]
        )
    )
    elements.append(data_table)
    elements.append(Spacer(1, 8))
    return elements


def _render_pdf(filename, elements_builder, landscape_mode=False):
    """Render a ReportLab document into a downloadable PDF HttpResponse."""
    buffer = BytesIO()
    pagesize = landscape(A4) if landscape_mode else A4
    doc = SimpleDocTemplate(
        buffer,
        pagesize=pagesize,
        leftMargin=12 * mm,
        rightMargin=12 * mm,
        topMargin=12 * mm,
        bottomMargin=18 * mm,
        title=filename,
    )
    styles = _create_styles()
    story = elements_builder(styles, doc.width)
    doc.build(story, onFirstPage=_draw_page_chrome, onLaterPages=_draw_page_chrome)

    response = HttpResponse(buffer.getvalue(), content_type="application/pdf")
    response["Content-Disposition"] = f'attachment; filename="{filename}"'
    return response


def build_list_pdf(
    filename,
    title,
    subtitle,
    headers,
    rows,
    col_ratios=None,
    summary_items=None,
    landscape_mode=False,
    section_title=None,
):
    """Build a single-table PDF report with branded header and summary metrics."""
    def _builder(styles, avail_width):
        story = _build_header_story(title, subtitle, summary_items, styles, avail_width)
        story.extend(
            _build_data_table_section(
                section_title,
                headers,
                rows,
                col_ratios,
                styles,
                avail_width,
            )
        )
        return story

    return _render_pdf(filename, _builder, landscape_mode=landscape_mode)


def build_multi_section_pdf(
    filename,
    title,
    subtitle,
    sections,
    summary_items=None,
    landscape_mode=False,
):
    """Build a multi-section PDF combining key-value cards and data tables."""
    def _builder(styles, avail_width):
        story = _build_header_story(title, subtitle, summary_items, styles, avail_width)
        for sec in sections:
            if sec.get("kind") == "kv":
                story.extend(
                    _build_kv_section(
                        sec.get("title", ""),
                        sec.get("pairs", []),
                        styles,
                        avail_width,
                    )
                )
            else:
                story.extend(
                    _build_data_table_section(
                        sec.get("title", ""),
                        sec.get("headers", []),
                        sec.get("rows", []),
                        sec.get("col_ratios"),
                        styles,
                        avail_width,
                    )
                )
        return story

    return _render_pdf(filename, _builder, landscape_mode=landscape_mode)
