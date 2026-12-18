"""Intelligent parser for Holiday lists & Calendar of Events (Images, PDFs, and Text).

Supports:
1. Institutional Calendar of Events grids (Month | Mon..Sat | Activities) with H / DH markers.
2. Textual / PDF holiday notices with DD/MM/YYYY, YYYY-MM-DD, or 'DD Month YYYY' formats.
"""

from __future__ import annotations

from datetime import date, datetime
import io
import re
from typing import Any, Dict, List, Optional, Tuple

from .ocr_utils import ServerOcrUnavailableError, run_tesseract_tsv
from .timetable_parser import (
    _iter_docx_tables_recursive,
    _preprocess_image_for_ocr,
    extract_largest_image_from_docx,
    extract_text_from_docx,
    extract_text_from_pdf,
)

try:
    from PIL import Image
except ImportError:
    Image = None

try:
    import winocr
except ImportError:
    winocr = None

MONTH_MAP = {
    "JAN": 1, "JANUARY": 1,
    "FEB": 2, "FEBRUARY": 2,
    "MAR": 3, "MARCH": 3,
    "APR": 4, "APRIL": 4,
    "MAY": 5,
    "JUN": 6, "JUNE": 6,
    "JUL": 7, "JULY": 7,
    "AUG": 8, "AUGUST": 8,
    "SEP": 9, "SEPT": 9, "SEPTEMBER": 9,
    "OCT": 10, "OCTOBER": 10, "OCR": 10,
    "NOV": 11, "NOVEMBER": 11, "SOV": 11,
    "DEC": 12, "DECEMBER": 12,
}

NON_HOLIDAY_ACTIVITY_KEYWORDS = (
    "COMMENCEMENT",
    "TIME TABLE",
    "TIMETABLE",
    "TIME TAH",
    "LIME TAH",
    "TAHJE",
    "FEED BACK",
    "FEEDBACK",
    "LAST WORKING",
    "HACKATHON",
    "LLACKATHON",
    "VERIFICATION",
)


def _infer_year_for_month(month: int, header_text: str, term_start: Optional[date], term_end: Optional[date]) -> int:
    # Try explicit "MONTH YEAR" pairs in header (e.g. "SEPT 2026 TO DEC 2026")
    years = [int(y) for y in re.findall(r"\b(20\d{2})\b", header_text)]
    if term_start and term_end:
        if term_start.year == term_end.year:
            return term_start.year
        return term_start.year if month >= term_start.month else term_end.year
    if years:
        if len(years) >= 2 and month <= 5 and max(years) > min(years):
            return max(years)
        return years[0]
    return date.today().year


def _clean_activity_reason(text: str) -> str:
    res = text.strip()
    # Strip leading day number and separator, e.g. "14 - Ganesha Chaturthi" -> "Ganesha Chaturthi"
    res = re.sub(r"^\d{1,2}\s*[-–—.:•]+\s*", "", res).strip()
    # Fix common OCR typos
    res = res.replace("Chatutlhi", "Chaturthi").replace("Ghandhi", "Gandhi")
    res = res.replace("Jayanthi", "Jayanthi").replace("Ja nthi", "Jayanthi")
    res = res.replace("Vij.adashami", "Vijayadashami").replace("Ayuda Pooja", "Ayudha Pooja")
    return res or "Holiday"


def _parse_calendar_grid_words(
    words: List[Dict[str, Any]],
    raw_text: str,
    W: float,
    H: float,
    term_start: Optional[date],
    term_end: Optional[date],
) -> List[Dict[str, str]]:
    """Parse 2D Calendar of Events grid (Week No | Month | Mon..Sat | Days | Activities)."""
    header_words = [w["text"] for w in words if w["y"] < H * 0.16]
    header_text = " ".join(header_words).upper()

    # Locate grid vertical bounds
    top_hdrs = [
        w["y"] + w["h"]
        for w in words
        if w["y"] < H * 0.25 and w["text"].strip().upper() in ("MON", "TUE", "WED", "THU", "FRI", "SAT", "ACTIVITIES")
    ]
    grid_top_y = (max(top_hdrs) + 4) if top_hdrs else (H * 0.17)

    bottom_hdrs = [
        w["y"]
        for w in words
        if w["y"] > H * 0.50 and any(k in w["text"].upper() for k in ("TOTAL", "LEGEND", "HOLIDAY", "MONDAY"))
    ]
    grid_bottom_y = (min(bottom_hdrs) - 6) if bottom_hdrs else (H * 0.68)

    grid_words = [w for w in words if grid_top_y <= (w["y"] + w["h"] / 2) <= grid_bottom_y]
    if not grid_words:
        return []

    # Group into week rows by Y-coordinate
    y_tol = max(12.0, H * 0.013)
    rows: List[Dict[str, Any]] = []
    for w in sorted(grid_words, key=lambda x: (x["y"], x["x"])):
        cy = w["y"] + w["h"] / 2
        matched = None
        for r in rows:
            if abs(r["cy"] - cy) <= y_tol:
                matched = r
                break
        if matched:
            matched["words"].append(w)
        else:
            rows.append({"cy": cy, "words": [w]})

    rows.sort(key=lambda r: r["cy"])

    month_x1, month_x2 = W * 0.08, W * 0.185
    day_grid_x1, day_grid_x2 = W * 0.185, W * 0.66
    act_x1 = W * 0.70

    found: Dict[date, str] = {}
    last_months: List[int] = [term_start.month] if term_start else [9]

    for r in rows:
        r["words"].sort(key=lambda w: w["x"])
        month_tokens = [
            w["text"].upper()
            for w in r["words"]
            if month_x1 <= (w["x"] + w["w"] / 2) <= month_x2
        ]
        row_months: List[int] = []
        for mt in month_tokens:
            for part in re.split(r"[/,\s+]+", mt):
                clean_part = re.sub(r"[^A-Z]", "", part)
                if clean_part in MONTH_MAP:
                    row_months.append(MONTH_MAP[clean_part])
        if row_months:
            last_months = row_months
        else:
            row_months = last_months

        # Collect all numeric day tokens in Mon..Sat to detect month rollover (e.g. 28..30 -> 1..3)
        row_day_nums = []
        for w in r["words"]:
            if day_grid_x1 <= (w["x"] + w["w"] / 2) <= day_grid_x2:
                m_d = re.match(r"^(\d{1,2})\b", w["text"].strip())
                if m_d and 1 <= int(m_d.group(1)) <= 31:
                    row_day_nums.append(int(m_d.group(1)))

        has_rollover = bool(row_day_nums and max(row_day_nums) >= 25 and min(row_day_nums) <= 7)

        def _resolve_date(day_num: int) -> Optional[date]:
            if not (1 <= day_num <= 31):
                return None
            if len(row_months) >= 2:
                m = row_months[0] if day_num >= 20 else row_months[1]
            elif has_rollover and day_num <= 7:
                m = (row_months[0] % 12) + 1
            else:
                m = row_months[0]
            y = _infer_year_for_month(m, header_text, term_start, term_end)
            try:
                return date(y, m, day_num)
            except ValueError:
                return None

        if has_rollover:
            # Advance tracking month for subsequent weeks after rollover
            last_months = [(row_months[0] % 12) + 1]

        # 1. Scan Mon..Sat cells for H / DH / *DH / DII / DB / M markers
        day_cells = [w for w in r["words"] if day_grid_x1 <= (w["x"] + w["w"] / 2) <= day_grid_x2]
        # Cluster horizontally close tokens inside the same day cell
        cell_clusters: List[List[Dict[str, Any]]] = []
        for w in day_cells:
            if cell_clusters and (w["x"] - (cell_clusters[-1][-1]["x"] + cell_clusters[-1][-1]["w"])) < W * 0.032:
                cell_clusters[-1].append(w)
            else:
                cell_clusters.append([w])

        for cluster in cell_clusters:
            ctext = " ".join(w["text"] for w in cluster).upper().strip()
            # Match DH variants: "19 DH", "19 DII", "21 DB", "19*DH", "3 D11", "17 OH"
            m_dh = re.search(r"\b(\d{1,2})\s*\*?\s*(?:DH|DII|DB|D11|D\|I|OH)\b", ctext)
            # Match H variants: "14 H", "14M", "20 II", "10 11", "5 N", "25 HE"
            m_h = re.search(r"\b(\d{1,2})\s*\*?\s*(?:H|M|HE|II|11|N)\b", ctext)
            if m_dh:
                d_obj = _resolve_date(int(m_dh.group(1)))
                if d_obj and d_obj not in found:
                    found[d_obj] = "Declared Holiday"
            elif m_h:
                d_obj = _resolve_date(int(m_h.group(1)))
                if d_obj and d_obj not in found:
                    found[d_obj] = "Holiday"

        # 2. Scan Activities column for explicit holiday names ("14 - Ganesha Chaturthi", "2- Gandhi Jayanthi", etc.)
        act_words = [w for w in r["words"] if (w["x"] + w["w"] / 2) >= act_x1]
        if act_words:
            # Group activity words into sub-lines by Y
            sub_lines: List[Dict[str, Any]] = []
            for w in sorted(act_words, key=lambda x: (x["y"], x["x"])):
                cy = w["y"] + w["h"] / 2
                placed = False
                for sl in sub_lines:
                    if abs(sl["cy"] - cy) <= max(8.0, H * 0.008):
                        sl["words"].append(w)
                        placed = True
                        break
                if not placed:
                    sub_lines.append({"cy": cy, "words": [w]})

            for sl in sub_lines:
                sl["words"].sort(key=lambda w: w["x"])
                line_txt = " ".join(w["text"] for w in sl["words"]).strip()
                line_txt = re.sub(r"^(?:IO|I0|1O)\b", "10", line_txt)
                line_txt = re.sub(r"^2O\b", "20", line_txt)
                up_line = line_txt.upper()
                if any(kw in up_line for kw in NON_HOLIDAY_ACTIVITY_KEYWORDS):
                    continue
                for m_act in re.finditer(r"(\d{1,2})\s*[-–—.:•]+\s*([A-Za-z][A-Za-z\s&.,]+)", line_txt):
                    day_num = int(m_act.group(1))
                    reason = _clean_activity_reason(m_act.group(2))
                    d_obj = _resolve_date(day_num)
                    if d_obj and len(reason) >= 3:
                        found[d_obj] = reason

    return [
        {
            "start_date": d.isoformat(),
            "end_date": d.isoformat(),
            "reason": found[d],
        }
        for d in sorted(found)
    ]


def parse_holidays_text(
    raw_text: str,
    *,
    term_start: Optional[date] = None,
    term_end: Optional[date] = None,
) -> Dict[str, Any]:
    """Parse holidays from PDF/text/CSV lines (supports YYYY-MM-DD, DD/MM/YYYY, DD-MM-YYYY, DD MMM YYYY)."""
    results: List[Dict[str, str]] = []
    seen = set()

    def _parse_any_date(token: str) -> Optional[date]:
        token = token.strip()
        for fmt in ("%Y-%m-%d", "%d/%m/%Y", "%d-%m-%Y", "%d/%m/%y", "%d-%m-%y", "%d %b %Y", "%d %B %Y", "%b %d, %Y", "%B %d, %Y"):
            try:
                return datetime.strptime(token, fmt).date()
            except ValueError:
                continue
        return None

    date_pat = re.compile(
        r"(\d{4}-\d{2}-\d{2}|\d{1,2}[/-]\d{1,2}[/-]\d{2,4}|\d{1,2}\s+[A-Za-z]{3,9}\s+\d{4})"
    )

    for line in raw_text.splitlines():
        line = line.strip()
        if not line:
            continue
        matches = list(date_pat.finditer(line))
        if not matches:
            continue
        d1 = _parse_any_date(matches[0].group(1))
        if not d1:
            continue
        d2 = d1
        reason_start = matches[0].end()
        if len(matches) >= 2:
            maybe_d2 = _parse_any_date(matches[1].group(1))
            if maybe_d2 and maybe_d2 >= d1:
                d2 = maybe_d2
                reason_start = matches[1].end()

        reason = line[reason_start:].strip(" -–—:\t|,")
        if not reason:
            reason = line[: matches[0].start()].strip(" -–—:\t|,") or "Holiday"

        key = (d1.isoformat(), d2.isoformat())
        if key not in seen:
            seen.add(key)
            results.append({"start_date": key[0], "end_date": key[1], "reason": reason})

    return {"status": "ok", "holidays": results, "total": len(results), "raw_text": raw_text}


def parse_holidays_from_image(
    file_bytes_or_stream,
    *,
    term_start: Optional[date] = None,
    term_end: Optional[date] = None,
) -> Dict[str, Any]:
    """Extract holidays from a Calendar of Events or holiday notice image."""
    if Image is None:
        raise ValueError("Pillow is required for image processing.")

    if isinstance(file_bytes_or_stream, bytes):
        orig_img = Image.open(io.BytesIO(file_bytes_or_stream))
    else:
        orig_img = Image.open(file_bytes_or_stream)

    from PIL import ImageEnhance, ImageFilter, ImageOps

    # 3x upscale for calendar tables so small H/DH markers and Activities text are crystal clear
    img = ImageOps.exif_transpose(orig_img)
    img = ImageOps.grayscale(img)
    img = ImageOps.autocontrast(img, cutoff=1)
    if img.width < 2200:
        scale = 3 if img.width < 1100 else 2
        img = img.resize((img.width * scale, img.height * scale), Image.Resampling.LANCZOS)
    img = ImageEnhance.Contrast(img).enhance(1.45)
    img = img.filter(ImageFilter.SHARPEN)
    pil_img = img.convert("RGBA")

    raw_text = ""
    words_data: List[Dict[str, Any]] = []

    if winocr is not None:
        import asyncio
        from winrt.windows.media.ocr import OcrEngine
        from winrt.windows.globalization import Language
        from winrt.windows.storage.streams import DataWriter
        from winrt.windows.graphics.imaging import SoftwareBitmap, BitmapPixelFormat

        def _ocr_pil(target_img):
            w_buf = DataWriter()
            w_buf.write_bytes(target_img.tobytes())
            sb = SoftwareBitmap.create_copy_from_buffer(
                w_buf.detach_buffer(), BitmapPixelFormat.RGBA8, target_img.width, target_img.height
            )
            eng = OcrEngine.try_create_from_language(Language("en"))

            async def _run():
                return await eng.recognize_async(sb)

            try:
                loop = asyncio.get_running_loop()
            except RuntimeError:
                loop = None
            if loop and loop.is_running():
                import concurrent.futures
                with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
                    return pool.submit(lambda: asyncio.run(_run())).result()
            return asyncio.run(_run())

        ocr_res = _ocr_pil(pil_img)
        raw_text = ocr_res.text or ""
        for line in ocr_res.lines:
            for w in line.words:
                r = w.bounding_rect
                words_data.append({"text": w.text, "x": r.x, "y": r.y, "w": r.width, "h": r.height})

        # Second dedicated high-contrast pass on the Mon..Sat day grid + Activities strip
        if words_data and ("CALENDAR" in raw_text.upper() or "WEEK" in raw_text.upper()):
            crop_x0 = int(pil_img.width * 0.18)
            crop_y0 = int(pil_img.height * 0.15)
            crop_x1 = int(pil_img.width * 0.98)
            crop_y1 = int(pil_img.height * 0.72)
            grid_crop = pil_img.crop((crop_x0, crop_y0, crop_x1, crop_y1))
            grid_crop = ImageEnhance.Contrast(grid_crop.convert("L")).enhance(1.3).convert("RGBA")
            crop_res = _ocr_pil(grid_crop)
            crop_words = []
            for line in crop_res.lines:
                for w in line.words:
                    r = w.bounding_rect
                    crop_words.append({
                        "text": w.text,
                        "x": r.x + crop_x0,
                        "y": r.y + crop_y0,
                        "w": r.width,
                        "h": r.height,
                    })
            if crop_words:
                # Merge any newly discovered tokens from the cropped pass
                existing_boxes = {(int(w["x"] / 15), int(w["y"] / 15)) for w in words_data}
                for cw in crop_words:
                    key = (int(cw["x"] / 15), int(cw["y"] / 15))
                    if key not in existing_boxes:
                        words_data.append(cw)
    else:
        tess_res = run_tesseract_tsv(pil_img)
        if tess_res is not None:
            raw_text, words_data = tess_res
        else:
            raise ServerOcrUnavailableError("Server OCR engine unavailable.")

    return parse_holidays_from_ocr_payload(
        words_data,
        raw_text,
        img_width=float(pil_img.width),
        img_height=float(pil_img.height),
        term_start=term_start,
        term_end=term_end,
    )


def parse_holidays_from_ocr_payload(
    words_data: List[Dict[str, Any]],
    raw_text: str,
    *,
    img_width: float = 1000.0,
    img_height: float = 800.0,
    term_start: Optional[date] = None,
    term_end: Optional[date] = None,
) -> Dict[str, Any]:
    """Parse holiday entries from pre-extracted OCR words and/or raw text."""
    holidays: List[Dict[str, str]] = []
    if words_data and ("CALENDAR" in raw_text.upper() or "WEEK" in raw_text.upper()):
        holidays = _parse_calendar_grid_words(
            words_data, raw_text, float(img_width), float(img_height), term_start, term_end
        )

    if not holidays and raw_text:
        return parse_holidays_text(raw_text, term_start=term_start, term_end=term_end)

    return {"status": "ok", "holidays": holidays, "total": len(holidays), "raw_text": raw_text}


def parse_holidays_from_docx(
    file_bytes_or_stream,
    *,
    term_start: Optional[date] = None,
    term_end: Optional[date] = None,
) -> Dict[str, Any]:
    """Extract holidays from a .docx Calendar of Events table, text notice, or embedded image."""
    try:
        from docx import Document
    except ImportError as exc:
        raise ValueError("python-docx is not available for Word document processing.") from exc

    raw_bytes = (
        file_bytes_or_stream
        if isinstance(file_bytes_or_stream, bytes)
        else file_bytes_or_stream.read()
    )
    doc = Document(io.BytesIO(raw_bytes))
    raw_text = extract_text_from_docx(raw_bytes)

    found: Dict[date, str] = {}
    holiday_cell_pat = re.compile(r"\b(\d{1,2})\s*\*?\s*(DH|H)\b", re.IGNORECASE)
    day_num_pat = re.compile(r"\b(\d{1,2})\b")
    act_pat = re.compile(r"(\d{1,2})\s*(?:[-–—.]|\s)\s*([A-Za-z][A-Za-z\s&/'.()-]{2,})")

    for table in _iter_docx_tables_recursive(doc.tables):
        grid: List[List[str]] = []
        for row in table.rows:
            grid.append([re.sub(r"\s+", " ", (c.text or "").strip()) for c in row.cells])
        if len(grid) < 3:
            continue

        # Locate Month column and Mon..Sat columns from header rows
        month_col = None
        day_cols: List[int] = []
        act_col = None
        header_end = 0
        for r_idx, r_cells in enumerate(grid[:3]):
            row_is_header = False
            for c_idx, txt in enumerate(r_cells):
                up = txt.upper()
                if "MONTH" in up and month_col is None:
                    month_col = c_idx
                    row_is_header = True
                if any(d in up for d in ("MON", "TUE", "WED", "THU", "FRI", "SAT")):
                    if c_idx not in day_cols:
                        day_cols.append(c_idx)
                    row_is_header = True
                if "ACTIVIT" in up and act_col is None:
                    act_col = c_idx
                    row_is_header = True
            if row_is_header:
                header_end = r_idx + 1

        if month_col is None and len(day_cols) < 3:
            # Fallback: detect rows where col 1 is a month name
            has_month_rows = any(
                len(r) >= 8 and any(p in MONTH_MAP for p in re.split(r"[/\s-]+", r[1].upper()))
                for r in grid[:5]
            )
            if not has_month_rows:
                continue
            month_col = 1
            day_cols = [2, 3, 4, 5, 6, 7]
            act_col = len(grid[0]) - 1
            header_end = 1

        if not day_cols:
            day_cols = list(range(month_col + 1, min(month_col + 7, len(grid[0]))))
        day_cols = sorted(day_cols)
        if act_col is None:
            act_col = len(grid[0]) - 1

        for r_cells in grid[header_end:]:
            if month_col >= len(r_cells):
                continue
            month_tokens = [
                MONTH_MAP[p]
                for p in re.split(r"[/\s-]+", r_cells[month_col].upper())
                if p in MONTH_MAP
            ]
            if not month_tokens:
                continue

            act_text = r_cells[act_col] if act_col < len(r_cells) else ""
            act_reasons: Dict[int, str] = {}
            for m_act in act_pat.finditer(act_text):
                d_num = int(m_act.group(1))
                r_txt = m_act.group(2).strip(" -–—.,")
                if 1 <= d_num <= 31 and r_txt:
                    act_reasons[d_num] = r_txt

            prev_day = 0
            month_idx = 0
            for c_idx in day_cols:
                if c_idx >= len(r_cells):
                    continue
                cell_txt = r_cells[c_idx]
                if not cell_txt:
                    continue
                m_num = day_num_pat.search(cell_txt)
                if not m_num:
                    continue
                day_val = int(m_num.group(1))
                if not (1 <= day_val <= 31):
                    continue
                if prev_day and day_val < prev_day and month_idx + 1 < len(month_tokens):
                    month_idx += 1
                prev_day = day_val

                m_hol = holiday_cell_pat.search(cell_txt)
                if not m_hol:
                    continue
                marker = m_hol.group(2).upper()
                month_val = month_tokens[month_idx]
                yr = _infer_year_for_month(month_val, raw_text, term_start, term_end)
                try:
                    hol_date = date(yr, month_val, day_val)
                except ValueError:
                    continue
                default_reason = "Declared Holiday" if marker == "DH" else "Holiday"
                found[hol_date] = _clean_activity_reason(act_reasons[day_val]) if day_val in act_reasons else default_reason

    if found:
        holidays = [
            {
                "start_date": d.isoformat(),
                "end_date": d.isoformat(),
                "reason": found[d],
            }
            for d in sorted(found)
        ]
        return {"status": "ok", "holidays": holidays, "total": len(holidays), "raw_text": raw_text}

    if raw_text:
        text_res = parse_holidays_text(raw_text, term_start=term_start, term_end=term_end)
        if text_res.get("holidays"):
            return text_res

    img_bytes = extract_largest_image_from_docx(raw_bytes)
    if img_bytes and len(img_bytes) > 4096:
        return parse_holidays_from_image(img_bytes, term_start=term_start, term_end=term_end)

    return {"status": "ok", "holidays": [], "total": 0, "raw_text": raw_text}
