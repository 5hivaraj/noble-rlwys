"""Generate branded PDF and Excel (.xlsx) catalogues from live inventory & S3 photos."""

from collections import defaultdict
from datetime import datetime, timezone
from io import BytesIO
from pathlib import Path
from xml.sax.saxutils import escape as xml_escape

import openpyxl
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.utils import get_column_letter
from PIL import Image as PILImage
from reportlab.lib import colors
from reportlab.lib.pagesizes import A4
from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
from reportlab.lib.units import mm
from reportlab.platypus import (
    CondPageBreak,
    HRFlowable,
    Image as RLImage,
    KeepTogether,
    PageBreak,
    Paragraph,
    SimpleDocTemplate,
    Spacer,
    Table,
    TableStyle,
)

TEAL = colors.HexColor("#1d8c93")
TEAL_DEEP = colors.HexColor("#146e78")
TEAL_LIGHT = colors.HexColor("#e7f4f5")
PEARL_BLUE = colors.HexColor("#3f56a6")
INK = colors.HexColor("#1c2430")
MUTED = colors.HexColor("#5c6773")
LINE = colors.HexColor("#cbd5e1")
ROW_ALT = colors.HexColor("#f8fbfc")

MAX_PHOTOS_PER_CITY = 12


def fmt_int(value):
    return f"{int(value):,}"


def fmt_area(value, approximate=False):
    val = float(value or 0)
    text = f"{val:,.1f}".rstrip("0").rstrip(".")
    prefix = "~" if approximate else ""
    return f"{prefix}{text} sq ft"


def catalogue_title_and_filename(selected, ext):
    if not selected:
        return "Railway Media Inventory Catalogue", f"Pearl-Railway-Catalogue.{ext}"
    if len(selected) == 1:
        st, loc = selected[0]
        safe = "".join(ch if ch.isalnum() or ch in ("-", "_") else "-" for ch in loc["id"]).strip("-")
        return f"{loc['name']} · {st['name']}", f"Pearl-Railway-Catalogue-{safe or 'city'}.{ext}"
    unique_states = []
    for st, _ in selected:
        if st["id"] not in {s["id"] for s in unique_states}:
            unique_states.append(st)
    if len(unique_states) == 1:
        st = unique_states[0]
        if len(selected) == len(st.get("locations", [])):
            return (
                f"{st['name']} State Catalogue ({len(selected)} Cities)",
                f"Pearl-Railway-Catalogue-{st['id']}.{ext}",
            )
        return (
            f"{st['name']} · {len(selected)} Selected Cities",
            f"Pearl-Railway-Catalogue-{st['id']}-{len(selected)}-cities.{ext}",
        )
    return (
        f"Multi-City Railway Inventory ({len(selected)} Cities · {len(unique_states)} States)",
        f"Pearl-Railway-Catalogue-{len(selected)}-cities.{ext}",
    )


def photos_for_location(all_photos, state_id, location_id):
    station_scope = f"station:{state_id}/{location_id}"
    place_prefix = f"place:{state_id}/{location_id}/"
    matched = [
        row for row in all_photos
        if row.get("scope") == station_scope or str(row.get("scope", "")).startswith(place_prefix)
    ]
    matched.sort(key=lambda r: r.get("addedAt", 0), reverse=True)
    return matched


def scope_media_id(scope):
    """Return the media format a photo belongs to, or None for general station photos."""
    scope = str(scope or "")
    if scope.startswith("place:"):
        parts = scope.split("/")
        if len(parts) == 3:
            return parts[2]
    return None


def group_photos_by_format(photos, assets, media_map, limit=MAX_PHOTOS_PER_CITY):
    """Group a city's photos by media format, in the same order as its inventory table.

    When there are more photos than `limit`, they are shared across formats so
    that one heavily photographed format cannot crowd out the others.
    """
    by_format = defaultdict(list)
    for row in photos:
        by_format[scope_media_id(row.get("scope"))].append(row)

    assets_by_format = defaultdict(list)
    for asset in assets:
        assets_by_format[asset["mediaId"]].append(asset)

    order = [mid for mid in assets_by_format if mid in by_format]
    order += [mid for mid in by_format if mid is not None and mid not in assets_by_format]
    if None in by_format:
        order.append(None)

    quota = dict.fromkeys(order, 0)
    remaining = min(limit, len(photos))
    while remaining > 0:
        for mid in order:
            if remaining and quota[mid] < len(by_format[mid]):
                quota[mid] += 1
                remaining -= 1

    groups = []
    for mid in order:
        if not quota[mid]:
            continue
        group = {"title": "Station Overview", "alias": None, "quantity": None, "sizes": [],
                 "is_format": mid is not None, "photos": by_format[mid][:quota[mid]]}
        if mid is not None:
            media = media_map.get(mid, {})
            group["title"] = media.get("name") or mid
            group["alias"] = media.get("alias")
            rows = assets_by_format.get(mid, [])
            if rows:
                sizes = defaultdict(int)
                for asset in rows:
                    size = str(asset.get("size") or "").strip()
                    if size.lower().startswith("each "):
                        size = size[5:].strip()
                    sizes[size] += int(asset.get("quantity") or 0)
                group["quantity"] = sum(sizes.values())
                group["sizes"] = list(sizes.items())
        groups.append(group)
    return groups


def format_sizes_text(sizes, max_listed=6):
    """Describe the sizes in a photo group, with a per-size quantity when there are several."""
    if not any(size for size, _ in sizes):
        return ""
    if len(sizes) == 1:
        return f"Size: {sizes[0][0]}"
    listed = [f"{size or 'Unspecified'} ({fmt_int(qty)})" for size, qty in sizes[:max_listed]]
    extra = len(sizes) - max_listed
    if extra > 0:
        listed.append(f"+{extra} more")
    return "Sizes (qty): " + " · ".join(listed)


def _fit_photo_bytes(raw_bytes, max_w=720, max_h=480):
    with PILImage.open(BytesIO(raw_bytes)) as img:
        img = img.convert("RGB")
        img.thumbnail((max_w, max_h))
        w, h = img.size
        buf = BytesIO()
        img.save(buf, format="JPEG", quality=80, optimize=True)
        buf.seek(0)
        return buf, w, h


def build_pdf_catalogue(inventory, selected, photo_store, root_dir):
    """Build a branded PDF catalogue containing live tables and S3 photos."""
    media_map = {m["id"]: m for m in inventory.get("media", [])}
    # Videos cannot be embedded in the PDF.
    all_photos = [p for p in photo_store.list_photos() if p.get("kind") != "video"] if photo_store else []
    subtitle, _ = catalogue_title_and_filename(selected, "pdf")
    generated = datetime.now(timezone.utc).strftime("%d %B %Y")

    total_cities = len(selected)
    total_faces = sum(loc["faces"] for _, loc in selected)
    total_area = sum(loc["area"] for _, loc in selected)
    format_ids = {
        asset["mediaId"]
        for _, loc in selected
        for asset in loc.get("assets", [])
    }

    styles = getSampleStyleSheet()
    title_style = ParagraphStyle(
        "PearlTitle",
        parent=styles["Heading1"],
        fontName="Helvetica-Bold",
        fontSize=20,
        leading=24,
        textColor=INK,
        spaceAfter=4,
    )
    subtitle_style = ParagraphStyle(
        "PearlSubtitle",
        parent=styles["Normal"],
        fontName="Helvetica-Bold",
        fontSize=11,
        leading=15,
        textColor=TEAL_DEEP,
        spaceAfter=2,
    )
    meta_style = ParagraphStyle(
        "PearlMeta",
        parent=styles["Normal"],
        fontName="Helvetica",
        fontSize=9,
        leading=12,
        textColor=MUTED,
    )
    city_heading_style = ParagraphStyle(
        "CityHeading",
        parent=styles["Heading2"],
        fontName="Helvetica-Bold",
        fontSize=14,
        leading=18,
        textColor=colors.white,
    )
    city_sub_style = ParagraphStyle(
        "CitySub",
        parent=styles["Normal"],
        fontName="Helvetica",
        fontSize=9,
        leading=12,
        textColor=colors.HexColor("#d9f3f5"),
    )
    cell_style = ParagraphStyle(
        "Cell",
        parent=styles["Normal"],
        fontName="Helvetica",
        fontSize=8.5,
        leading=11,
        textColor=INK,
    )
    cell_bold = ParagraphStyle(
        "CellBold",
        parent=cell_style,
        fontName="Helvetica-Bold",
    )
    cell_right = ParagraphStyle(
        "CellRight",
        parent=cell_style,
        alignment=2,
    )
    header_cell = ParagraphStyle(
        "HeaderCell",
        parent=styles["Normal"],
        fontName="Helvetica-Bold",
        fontSize=8.5,
        leading=11,
        textColor=colors.white,
    )
    header_right = ParagraphStyle(
        "HeaderRight",
        parent=header_cell,
        alignment=2,
    )
    section_label = ParagraphStyle(
        "SectionLabel",
        parent=styles["Normal"],
        fontName="Helvetica-Bold",
        fontSize=10,
        leading=14,
        textColor=PEARL_BLUE,
        spaceBefore=6,
        spaceAfter=4,
    )
    caption_style = ParagraphStyle(
        "Caption",
        parent=styles["Normal"],
        fontName="Helvetica",
        fontSize=8,
        leading=10,
        textColor=MUTED,
        spaceBefore=3,
    )
    group_label = ParagraphStyle(
        "GroupLabel",
        parent=styles["Normal"],
        fontName="Helvetica-Bold",
        fontSize=7,
        leading=9,
        textColor=MUTED,
    )
    group_title = ParagraphStyle(
        "GroupTitle",
        parent=styles["Normal"],
        fontName="Helvetica-Bold",
        fontSize=11.5,
        leading=15,
        textColor=TEAL_DEEP,
    )
    group_qty_label = ParagraphStyle("GroupQtyLabel", parent=group_label, alignment=2)
    group_qty = ParagraphStyle("GroupQty", parent=group_title, alignment=2, textColor=INK)
    kpi_label = ParagraphStyle(
        "KpiLabel",
        parent=styles["Normal"],
        fontName="Helvetica-Bold",
        fontSize=7.5,
        leading=10,
        textColor=MUTED,
    )
    kpi_val = ParagraphStyle(
        "KpiVal",
        parent=styles["Normal"],
        fontName="Helvetica-Bold",
        fontSize=13,
        leading=16,
        textColor=INK,
    )

    buffer = BytesIO()
    page_w, _ = A4
    margin = 14 * mm
    content_w = page_w - 2 * margin

    doc = SimpleDocTemplate(
        buffer,
        pagesize=A4,
        leftMargin=margin,
        rightMargin=margin,
        topMargin=14 * mm,
        bottomMargin=16 * mm,
        title=f"Pearl Tech Solutions — {subtitle}",
        author="Pearl Tech Solutions",
    )

    story = []

    # Top Brand Header
    logo_path = Path(root_dir) / "assets" / "pearl-tech-solutions.jpg"
    logo_cell = ""
    if logo_path.is_file():
        logo_cell = RLImage(str(logo_path), width=46 * mm, height=10.3 * mm)

    header_table = Table(
        [[
            logo_cell,
            Paragraph(
                f"<b>RAILWAY MEDIA INVENTORY</b><br/><font color='#5c6773' size='8'>Generated {xml_escape(generated)} · railway-ads.com</font>",
                ParagraphStyle("TopRight", parent=meta_style, alignment=2, fontSize=9, leading=12, textColor=PEARL_BLUE),
            ),
        ]],
        colWidths=[content_w * 0.48, content_w * 0.52],
    )
    header_table.setStyle(TableStyle([
        ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
        ("LEFTPADDING", (0, 0), (-1, -1), 0),
        ("RIGHTPADDING", (0, 0), (-1, -1), 0),
        ("TOPPADDING", (0, 0), (-1, -1), 0),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 6),
    ]))
    story.append(header_table)
    story.append(HRFlowable(width="100%", thickness=1.5, color=TEAL, spaceAfter=8))

    story.append(Paragraph("Railway Branding &amp; Display Catalogue", title_style))
    story.append(Paragraph(xml_escape(subtitle), subtitle_style))
    story.append(Paragraph("Out-of-home media and digital displays across selected South India railway stations.", meta_style))
    story.append(Spacer(1, 5 * mm))

    # Summary KPI strip
    kpi_data = [[
        [Paragraph("CITIES / STATIONS", kpi_label), Paragraph(fmt_int(total_cities), kpi_val)],
        [Paragraph("MEDIA FORMATS", kpi_label), Paragraph(fmt_int(len(format_ids)), kpi_val)],
        [Paragraph("TOTAL FACES", kpi_label), Paragraph(fmt_int(total_faces), kpi_val)],
        [Paragraph("TOTAL MEDIA AREA", kpi_label), Paragraph(fmt_area(total_area), kpi_val)],
    ]]
    kpi_table = Table(kpi_data, colWidths=[content_w / 4] * 4)
    kpi_table.setStyle(TableStyle([
        ("BACKGROUND", (0, 0), (-1, -1), TEAL_LIGHT),
        ("BOX", (0, 0), (-1, -1), 0.75, TEAL),
        ("INNERGRID", (0, 0), (-1, -1), 0.5, colors.HexColor("#b8dde0")),
        ("LEFTPADDING", (0, 0), (-1, -1), 8),
        ("RIGHTPADDING", (0, 0), (-1, -1), 8),
        ("TOPPADDING", (0, 0), (-1, -1), 7),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 7),
        ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
    ]))
    story.append(kpi_table)
    story.append(Spacer(1, 6 * mm))

    # Multi-city quick overview table when more than 1 city is selected
    if total_cities > 1:
        story.append(Paragraph("Selected Cities Overview", section_label))
        ov_rows = [[
            Paragraph("City / Station", header_cell),
            Paragraph("State", header_cell),
            Paragraph("Formats", header_right),
            Paragraph("Faces", header_right),
            Paragraph("Area", header_right),
        ]]
        for st, loc in selected:
            ov_rows.append([
                Paragraph(xml_escape(loc["name"]), cell_bold),
                Paragraph(xml_escape(st["name"]), cell_style),
                Paragraph(fmt_int(loc["formats"]), cell_right),
                Paragraph(fmt_int(loc["faces"]), cell_right),
                Paragraph(fmt_area(loc["area"]), cell_right),
            ])
        ov_table = Table(
            ov_rows,
            colWidths=[content_w * 0.34, content_w * 0.24, content_w * 0.12, content_w * 0.13, content_w * 0.17],
            repeatRows=1,
        )
        ov_table.setStyle(TableStyle([
            ("BACKGROUND", (0, 0), (-1, 0), PEARL_BLUE),
            ("ROWBACKGROUNDS", (0, 1), (-1, -1), [colors.white, ROW_ALT]),
            ("GRID", (0, 0), (-1, -1), 0.4, LINE),
            ("LEFTPADDING", (0, 0), (-1, -1), 6),
            ("RIGHTPADDING", (0, 0), (-1, -1), 6),
            ("TOPPADDING", (0, 0), (-1, -1), 5),
            ("BOTTOMPADDING", (0, 0), (-1, -1), 5),
            ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
        ]))
        story.append(ov_table)
        story.append(Spacer(1, 6 * mm))

    # Detailed sections per city
    for idx, (st, loc) in enumerate(selected):
        if idx > 0 and total_cities > 1:
            story.append(PageBreak())

        city_banner = Table(
            [[
                [
                    Paragraph(xml_escape(loc["name"]), city_heading_style),
                    Paragraph(xml_escape(st["name"]), city_sub_style),
                ],
                Paragraph(
                    f"<b>{fmt_int(loc['formats'])}</b> Formats &nbsp;|&nbsp; <b>{fmt_int(loc['faces'])}</b> Faces &nbsp;|&nbsp; <b>{xml_escape(fmt_area(loc['area']))}</b>",
                    ParagraphStyle("BannerStats", parent=city_sub_style, alignment=2, textColor=colors.white),
                ),
            ]],
            colWidths=[content_w * 0.52, content_w * 0.48],
        )
        city_banner.setStyle(TableStyle([
            ("BACKGROUND", (0, 0), (-1, -1), TEAL_DEEP),
            ("LEFTPADDING", (0, 0), (-1, -1), 10),
            ("RIGHTPADDING", (0, 0), (-1, -1), 10),
            ("TOPPADDING", (0, 0), (-1, -1), 8),
            ("BOTTOMPADDING", (0, 0), (-1, -1), 8),
            ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
        ]))

        assets = loc.get("assets", [])
        if assets:
            rows = [[
                Paragraph("Format", header_cell),
                Paragraph("Size", header_cell),
                Paragraph("Qty", header_right),
                Paragraph("Area", header_right),
                Paragraph("Remarks", header_cell),
            ]]
            for asset in assets:
                media = media_map.get(asset["mediaId"], {"name": asset["mediaId"], "alias": None, "areaApproximate": False})
                label = xml_escape(media["name"])
                if media.get("alias"):
                    label += f"<br/><font size='7.5' color='#5c6773'>{xml_escape(media['alias'])}</font>"
                rows.append([
                    Paragraph(label, cell_bold),
                    Paragraph(xml_escape(asset.get("size") or "—"), cell_style),
                    Paragraph(fmt_int(asset.get("quantity", 0)), cell_right),
                    Paragraph(xml_escape(fmt_area(asset.get("area", 0), media.get("areaApproximate"))), cell_right),
                    Paragraph(xml_escape(asset.get("remarks") or "—"), cell_style),
                ])

            asset_table = Table(
                rows,
                colWidths=[content_w * 0.28, content_w * 0.21, content_w * 0.09, content_w * 0.16, content_w * 0.26],
                repeatRows=1,
            )
            asset_table.setStyle(TableStyle([
                ("BACKGROUND", (0, 0), (-1, 0), PEARL_BLUE),
                ("ROWBACKGROUNDS", (0, 1), (-1, -1), [colors.white, ROW_ALT]),
                ("GRID", (0, 0), (-1, -1), 0.4, LINE),
                ("LEFTPADDING", (0, 0), (-1, -1), 6),
                ("RIGHTPADDING", (0, 0), (-1, -1), 6),
                ("TOPPADDING", (0, 0), (-1, -1), 5),
                ("BOTTOMPADDING", (0, 0), (-1, -1), 5),
                ("VALIGN", (0, 0), (-1, -1), "TOP"),
            ]))
            story.append(KeepTogether([city_banner, Spacer(1, 3 * mm), asset_table]))
        else:
            story.append(KeepTogether([
                city_banner,
                Spacer(1, 3 * mm),
                Paragraph("No media assets recorded yet for this city.", meta_style),
            ]))

        # Attach S3 site photographs for this city, grouped by media format
        city_photos = photos_for_location(all_photos, st["id"], loc["id"])
        group_tables = []
        shown_photos = 0
        for group in (group_photos_by_format(city_photos, assets, media_map) if photo_store else []):
            photo_cards = []
            for row in group["photos"]:
                try:
                    raw_img = photo_store.get_photo(row["id"])
                except Exception:
                    raw_img = None
                if not raw_img:
                    continue
                try:
                    img_buf, pw, ph = _fit_photo_bytes(raw_img)
                except Exception:
                    continue
                box_w = (content_w - 8 * mm) / 2
                max_h = 52 * mm
                scale = min(box_w / pw, max_h / ph)
                disp_w = pw * scale
                disp_h = ph * scale
                photo_cards.append([
                    RLImage(img_buf, width=disp_w, height=disp_h),
                    Paragraph(xml_escape(row.get("name") or "Photo"), caption_style),
                ])
            if not photo_cards:
                continue
            shown_photos += len(photo_cards)

            title = xml_escape(group["title"])
            if group["alias"]:
                title += f" <font name='Helvetica' size='8.5' color='#5c6773'>({xml_escape(group['alias'])})</font>"
            heading = []
            if group["is_format"]:
                heading.append(Paragraph("MEDIA TYPE / FORMAT", group_label))
            heading.append(Paragraph(title, group_title))
            qty_cell = ""
            if not group["is_format"]:
                heading.append(Paragraph("General photos of this station", cell_style))
            elif group["quantity"] is None:
                heading.append(Paragraph("Quantity not recorded for this station", cell_style))
            else:
                sizes_text = format_sizes_text(group["sizes"])
                if sizes_text:
                    heading.append(Paragraph(xml_escape(sizes_text), cell_style))
                qty_cell = [
                    Paragraph("QUANTITY", group_qty_label),
                    Paragraph(fmt_int(group["quantity"]), group_qty),
                ]
            header = Table([[heading, qty_cell]], colWidths=[content_w * 0.78, content_w * 0.22])
            header.setStyle(TableStyle([
                ("BACKGROUND", (0, 0), (-1, -1), TEAL_LIGHT),
                ("LINEBEFORE", (0, 0), (0, 0), 3, TEAL),
                ("LEFTPADDING", (0, 0), (-1, -1), 8),
                ("RIGHTPADDING", (0, 0), (-1, -1), 8),
                ("TOPPADDING", (0, 0), (-1, -1), 5),
                ("BOTTOMPADDING", (0, 0), (-1, -1), 6),
                ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
            ]))

            # The heading is a repeating table row, so it stays with its photos across pages.
            grid_rows = [[header, ""]]
            for i in range(0, len(photo_cards), 2):
                left = photo_cards[i]
                right = photo_cards[i + 1] if i + 1 < len(photo_cards) else ""
                grid_rows.append([left, right])
            col_w = content_w / 2
            grid = Table(grid_rows, colWidths=[col_w, col_w], repeatRows=1)
            grid.setStyle(TableStyle([
                ("VALIGN", (0, 0), (-1, -1), "TOP"),
                ("LEFTPADDING", (0, 0), (-1, -1), 3),
                ("RIGHTPADDING", (0, 0), (-1, -1), 3),
                ("TOPPADDING", (0, 0), (-1, -1), 6),
                ("BOTTOMPADDING", (0, 0), (-1, -1), 4),
                ("SPAN", (0, 0), (1, 0)),
                ("LEFTPADDING", (0, 0), (1, 0), 0),
                ("RIGHTPADDING", (0, 0), (1, 0), 0),
                ("TOPPADDING", (0, 0), (1, 0), 0),
                ("BOTTOMPADDING", (0, 0), (1, 0), 2),
            ]))
            group_tables.append(grid)

        if group_tables:
            # Avoid leaving the section title stranded at the bottom of a page.
            story.append(CondPageBreak(100 * mm))
            story.append(Spacer(1, 4 * mm))
            story.append(Paragraph(f"Site Photographs ({shown_photos})", section_label))
            for group_idx, grid in enumerate(group_tables):
                if group_idx:
                    story.append(Spacer(1, 4 * mm))
                story.append(grid)

    def draw_footer(canvas, doc_obj):
        canvas.saveState()
        canvas.setStrokeColor(LINE)
        canvas.setLineWidth(0.5)
        canvas.line(margin, 11.5 * mm, page_w - margin, 11.5 * mm)
        canvas.setFont("Helvetica", 8)
        canvas.setFillColor(MUTED)
        canvas.drawString(margin, 7.5 * mm, "Pearl Tech Solutions · Railway Signage & Display Inventory · railway-ads.com")
        canvas.drawRightString(page_w - margin, 7.5 * mm, f"Page {doc_obj.page}")
        canvas.restoreState()

    doc.build(story, onFirstPage=draw_footer, onLaterPages=draw_footer)
    return buffer.getvalue()


def build_xlsx_catalogue(inventory, selected, photo_store):
    """Build a multi-sheet styled Excel (.xlsx) workbook for selected cities."""
    media_map = {m["id"]: m for m in inventory.get("media", [])}
    all_photos = photo_store.list_photos() if photo_store else []
    subtitle, _ = catalogue_title_and_filename(selected, "xlsx")
    generated = datetime.now(timezone.utc).strftime("%d %B %Y")

    wb = openpyxl.Workbook()

    teal_fill = PatternFill("solid", fgColor="146E78")
    blue_fill = PatternFill("solid", fgColor="3F56A6")
    soft_fill = PatternFill("solid", fgColor="E7F4F5")
    alt_fill = PatternFill("solid", fgColor="F8FBFC")
    white_bold = Font(name="Calibri", size=11, bold=True, color="FFFFFF")
    title_font = Font(name="Calibri", size=15, bold=True, color="1C2430")
    sub_font = Font(name="Calibri", size=10, bold=True, color="146E78")
    bold_font = Font(name="Calibri", size=10, bold=True, color="1C2430")
    body_font = Font(name="Calibri", size=10, color="1C2430")
    thin_side = Side(style="thin", color="CBD5E1")
    border = Border(left=thin_side, right=thin_side, top=thin_side, bottom=thin_side)

    def style_header(ws, row_idx, col_count, fill):
        for col in range(1, col_count + 1):
            cell = ws.cell(row=row_idx, column=col)
            cell.fill = fill
            cell.font = white_bold
            cell.alignment = Alignment(vertical="center", horizontal="left")
            cell.border = border
        ws.row_dimensions[row_idx].height = 24

    def autosize(ws, min_width=12, max_width=46):
        for col in ws.columns:
            letter = get_column_letter(col[0].column)
            best = min_width
            for cell in col:
                val = str(cell.value or "")
                if val.startswith("="):
                    continue
                best = max(best, min(max_width, len(val) + 3))
            ws.column_dimensions[letter].width = best

    # --- Sheet 1: Summary ---
    ws_sum = wb.active
    ws_sum.title = "Summary"
    ws_sum["A1"] = "Pearl Tech Solutions — Railway Media Inventory Catalogue"
    ws_sum["A1"].font = title_font
    ws_sum["A2"] = f"{subtitle}  |  Generated {generated}"
    ws_sum["A2"].font = sub_font

    headers = ["State", "City / Station", "Formats", "Total Faces", "Total Area (Sq Ft)", "Site Photos"]
    ws_sum.append([])
    ws_sum.append(headers)
    style_header(ws_sum, 4, len(headers), teal_fill)

    row_num = 5
    for st, loc in selected:
        photo_count = len(photos_for_location(all_photos, st["id"], loc["id"]))
        ws_sum.append([
            st["name"],
            loc["name"],
            loc["formats"],
            loc["faces"],
            round(float(loc["area"]), 2),
            photo_count,
        ])
        for c in range(1, len(headers) + 1):
            cell = ws_sum.cell(row=row_num, column=c)
            cell.font = body_font
            cell.border = border
            if row_num % 2 == 0:
                cell.fill = alt_fill
            if c in (3, 4, 6):
                cell.number_format = "#,##0"
                cell.alignment = Alignment(horizontal="right")
            elif c == 5:
                cell.number_format = "#,##0.0"
                cell.alignment = Alignment(horizontal="right")
        row_num += 1

    if selected:
        ws_sum.append([
            "TOTAL",
            f"{len(selected)} Cities",
            "",
            f"=SUM(D5:D{row_num - 1})",
            f"=SUM(E5:E{row_num - 1})",
            f"=SUM(F5:F{row_num - 1})",
        ])
        for c in range(1, len(headers) + 1):
            cell = ws_sum.cell(row=row_num, column=c)
            cell.font = bold_font
            cell.fill = soft_fill
            cell.border = border
            if c in (4, 6):
                cell.number_format = "#,##0"
                cell.alignment = Alignment(horizontal="right")
            elif c == 5:
                cell.number_format = "#,##0.0"
                cell.alignment = Alignment(horizontal="right")

    ws_sum.freeze_panes = "A5"
    autosize(ws_sum)

    # --- Sheet 2: Inventory Details ---
    ws_det = wb.create_sheet("Inventory Details")
    det_headers = ["State", "City / Station", "Format", "Alias", "Size", "Quantity (Faces)", "Area (Sq Ft)", "Approx Area?", "Remarks"]
    ws_det.append(det_headers)
    style_header(ws_det, 1, len(det_headers), blue_fill)

    format_totals = defaultdict(lambda: {"locations": set(), "faces": 0, "area": 0.0})
    det_row = 2
    for st, loc in selected:
        for asset in loc.get("assets", []):
            media = media_map.get(asset["mediaId"], {"name": asset["mediaId"], "alias": None, "areaApproximate": False})
            ws_det.append([
                st["name"],
                loc["name"],
                media["name"],
                media.get("alias") or "",
                asset.get("size") or "",
                int(asset.get("quantity", 0)),
                round(float(asset.get("area", 0)), 2),
                "Yes" if media.get("areaApproximate") else "No",
                asset.get("remarks") or "",
            ])
            ft = format_totals[asset["mediaId"]]
            ft["locations"].add((st["id"], loc["id"]))
            ft["faces"] += int(asset.get("quantity", 0))
            ft["area"] += float(asset.get("area", 0))

            for c in range(1, len(det_headers) + 1):
                cell = ws_det.cell(row=det_row, column=c)
                cell.font = body_font
                cell.border = border
                if det_row % 2 == 1:
                    cell.fill = alt_fill
                if c == 6:
                    cell.number_format = "#,##0"
                    cell.alignment = Alignment(horizontal="right")
                elif c == 7:
                    cell.number_format = "#,##0.0"
                    cell.alignment = Alignment(horizontal="right")
            det_row += 1

    if det_row > 2:
        ws_det.append([
            "TOTAL",
            "",
            "",
            "",
            "",
            f"=SUM(F2:F{det_row - 1})",
            f"=SUM(G2:G{det_row - 1})",
            "",
            "",
        ])
        for c in range(1, len(det_headers) + 1):
            cell = ws_det.cell(row=det_row, column=c)
            cell.font = bold_font
            cell.fill = soft_fill
            cell.border = border
            if c == 6:
                cell.number_format = "#,##0"
                cell.alignment = Alignment(horizontal="right")
            elif c == 7:
                cell.number_format = "#,##0.0"
                cell.alignment = Alignment(horizontal="right")

    ws_det.freeze_panes = "A2"
    ws_det.auto_filter.ref = f"A1:I{max(1, det_row - 1)}"
    autosize(ws_det)

    # --- Sheet 3: Format Summary ---
    ws_fmt = wb.create_sheet("Format Summary")
    fmt_headers = ["Format", "Alias", "Cities Present", "Total Faces", "Total Area (Sq Ft)"]
    ws_fmt.append(fmt_headers)
    style_header(ws_fmt, 1, len(fmt_headers), teal_fill)

    fmt_row = 2
    for media in inventory.get("media", []):
        mid = media["id"]
        if mid not in format_totals:
            continue
        ft = format_totals[mid]
        ws_fmt.append([
            media["name"],
            media.get("alias") or "",
            len(ft["locations"]),
            ft["faces"],
            round(ft["area"], 2),
        ])
        for c in range(1, len(fmt_headers) + 1):
            cell = ws_fmt.cell(row=fmt_row, column=c)
            cell.font = body_font
            cell.border = border
            if fmt_row % 2 == 1:
                cell.fill = alt_fill
            if c in (3, 4):
                cell.number_format = "#,##0"
                cell.alignment = Alignment(horizontal="right")
            elif c == 5:
                cell.number_format = "#,##0.0"
                cell.alignment = Alignment(horizontal="right")
        fmt_row += 1

    ws_fmt.freeze_panes = "A2"
    autosize(ws_fmt)

    buf = BytesIO()
    wb.save(buf)
    return buf.getvalue()
