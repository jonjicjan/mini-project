"""Intelligent parser for timetable text extracted from images (OCR) and PDF files.

Extracts weekly recurring timetable slots, period numbers, time windows, and weekdays
from common college timetable layouts (grid matrices, tabular text, and list routines),
including VTU/engineering master timetable sheets.
"""

from datetime import date, time
import io
import re
from typing import Any, Dict, List, Optional, Tuple

from scheduling.ocr_utils import ServerOcrUnavailableError, run_tesseract_tsv

try:
    from pypdf import PdfReader
except ImportError:
    PdfReader = None

try:
    from PIL import Image, ImageEnhance, ImageFilter, ImageOps
except ImportError:
    Image = None
    ImageEnhance = None
    ImageFilter = None
    ImageOps = None

try:
    import winocr
except ImportError:
    winocr = None

WEEKDAY_NAMES = [
    "Monday",
    "Tuesday",
    "Wednesday",
    "Thursday",
    "Friday",
    "Saturday",
    "Sunday",
]

WEEKDAY_PATTERNS = {
    0: re.compile(r"\b(?:mon(?:day)?|monday)\b", re.IGNORECASE),
    1: re.compile(r"\b(?:tue(?:s|sday)?|tuesday)\b", re.IGNORECASE),
    2: re.compile(r"\b(?:wed(?:nesday)?|wednesday)\b", re.IGNORECASE),
    3: re.compile(r"\b(?:thu(?:r|rs|rsday)?|thursday)\b", re.IGNORECASE),
    4: re.compile(r"\b(?:fri(?:day)?|friday)\b", re.IGNORECASE),
    5: re.compile(r"\b(?:sat(?:urday)?|saturday)\b", re.IGNORECASE),
    6: re.compile(r"\b(?:sun(?:day)?|sunday)\b", re.IGNORECASE),
}

# Standard time range pattern: e.g. "09:00 - 10:00", "9:25 to 10:20", "1:15-2:10"
TIME_RANGE_REGEX = re.compile(
    r"\b(\d{1,2})[:.](\d{2})\s*(AM|PM)?\s*(?:to|-|–|—|/)\s*(\d{1,2})[:.](\d{2})\s*(AM|PM)?\b",
    re.IGNORECASE,
)

PERIOD_REGEX = re.compile(
    r"\b(?:Period|P|Slot|Hour|Hr)?[.\s]*([1-9]|10)\b",
    re.IGNORECASE,
)

# Standard KSIT / Engineering College Period Timing Template
STANDARD_PERIOD_TIMINGS = {
    "1": ("08:30", "09:25"),
    "2": ("09:25", "10:20"),
    "3": ("10:35", "11:30"),
    "4": ("11:30", "12:25"),
    "5": ("13:15", "14:10"),
    "6": ("14:10", "15:05"),
    "7": ("15:05", "16:00"),
}

# Known college subject codes and common acronyms / aliases
COMMON_SUBJECT_ALIASES: Dict[str, List[str]] = {
    "BCS501": ["BCS501", "SE&PM", "SE & PM", "SOFTWARE ENGINEERING"],
    "BCS502": ["BCS502", "CN", "COMPUTER NETWORKS"],
    "BCS503": ["BCS503", "TOC", "THEORY OF COMPUTATION", "•ROC", "•TOC"],
    "BAIL504": ["BAIL504", "BAILS04", "DV LAB", "DATA VISUALIZATION"],
    "BCS515C": ["BCS515C", "BCS51SC", "BCS515", "USP", "UNIX SYSTEM"],
    "BRMK557": ["BRMK557", "RM", "RESEARCH METHODOLOGY"],
    "BCS508": ["BCS508", "EVS", "ENVIRONMENTAL STUDIES"],
    "BAI586": ["BAI586", "BA1586", "MINI PROJECT"],
}

COURSE_CODE_REGEX = re.compile(
    r"\b([A-Z]{2,5}\d{2,4}[A-Z]?|\d{2}[A-Z]{2,5}\d{2,4}[A-Z]?)\b",
    re.IGNORECASE,
)

ACRONYM_REGEX = re.compile(
    r"\b([A-Z]{2,6}(?:&[A-Z]{2,6})?)\b"
)

IGNORE_CELL_WORDS = {
    "MON", "MONDAY", "TUE", "TUESDAY", "WED", "WEDNESDAY", "THU", "THUR", "THURSDAY", "FRI", "FRIDAY",
    "SAT", "SATURDAY", "SUN", "SUNDAY", "PERIOD", "TIME", "DAY", "HOUR", "SLOT", "AM", "PM", "ROOM",
    "CLASS", "SEC", "SECTION", "DEPT", "BREAK", "TEA", "LUNCH", "RECESS", "FREE", "W.E.F", "WEF",
    "HEAD", "HOD", "PRIN", "PRINCIPAL", "SIGN", "SIGNATURE", "SUBJECT", "CODE", "FACULTY", "NAME",
    "SL.NO", "NO", "TOTAL", "KSIT", "OB", "CR", "LH", "BATCH", "B1", "B2", "B3", "406A", "406B",
    "LAB", "SC", "BL", "LA", "DB", "MONGO", "KILL", "PEJAP", "AP", "PE",
}

_DIGIT_CONFUSIONS = str.maketrans({"S": "5", "O": "0", "I": "1", "J": "1", "Z": "2"})


def normalize_course_code(raw: str) -> str:
    """Normalize OCR-corrupted course codes into canonical alphanumeric form."""
    if not raw:
        return ""
    token = re.sub(r"[^A-Z0-9]", "", raw.upper())
    if not token:
        return ""

    # Common prefix OCR repairs
    if token.startswith("HRMK"):
        token = "BRMK" + token[4:]
    elif token.startswith("BRVIK"):
        token = "BRMK" + token[5:]
    elif token.startswith("RMK") and len(token) >= 6:
        token = "BRMK" + token[3:]
    elif token.startswith("GAD") and len(token) >= 6:
        token = "BAD" + token[3:]
    elif token.startswith("BC5"):
        token = "BCS" + token[3:]
    elif token.startswith("BCSS") and len(token) >= 6:
        token = "BCS5" + token[4:]
    elif token.startswith("BDSIA"):
        token = "BDSL4" + token[5:]
    elif token.startswith("BDSLA"):
        token = "BDSL4" + token[5:]
    elif token.startswith("BA1L"):
        token = "BAIL" + token[4:]
    elif token.startswith("BA1") and len(token) == 6:
        token = "BAI" + token[3:]
    elif token in ("BA11", "BAILS04", "BAIL504"):
        return "BAIL504"
    elif token.startswith("BNSK55"):
        return "BNSK559"

    # Structural repair for [2-4 letters][3 digits][optional 1 letter]
    m = re.match(r"^([A-Z]{2,4})([A-Z0-9]{3})([A-Z]?)$", token)
    if m:
        prefix, mid, suffix = m.groups()
        mid_fixed = mid.translate(_DIGIT_CONFUSIONS)
        # In 3-digit course numbers, trailing E is often 3 (e.g. BCSSOE -> BCS503)
        if mid_fixed.endswith("E"):
            mid_fixed = mid_fixed[:-1] + "3"
        # Leading A in digit block (e.g. BDSLA56B -> BDSL456B)
        if mid_fixed.startswith("A") and prefix.endswith("L"):
            mid_fixed = "4" + mid_fixed[1:]
        if mid_fixed.isdigit():
            # Fix suffix S -> C when BCS515S -> BCS515C if needed, or keep suffix
            if prefix == "BCS" and mid_fixed == "515" and suffix in ("S", "C", ""):
                suffix = "C"
            token = f"{prefix}{mid_fixed}{suffix}"

    return token


def _generate_subject_aliases(code: str, name: str) -> List[str]:
    """Automatically derive acronyms, short forms, and clipped-code aliases for any subject."""
    aliases = [code]
    # Clipped leading letter (e.g. "(BCS401)" OCR'd as "CS401", "(BAD402)" -> "AD402")
    if len(code) >= 5 and code[0].isalpha():
        aliases.append(code[1:])

    up_name = re.sub(r"[^A-Z0-9&\s/]", " ", name.upper()).strip()
    if not up_name:
        return aliases

    # Extract parentheses acronyms like (NSS), (PE)
    aliases.extend(re.findall(r"\(([A-Z]{2,})\)", name.upper()))

    # Build initialism from words (e.g. "Analysis & Design of Algorithms" -> "ADA")
    stop_words = {"OF", "FOR", "AND", "THE", "IN", "TO", "COURSE", "ENGINEERS", "ENGINNERS", "LAB", "LABORATORY"}
    words = [w for w in re.split(r"[\s/]+", up_name) if w and w != "&"]
    is_lab_name = "LAB" in words or "LABORATORY" in words
    sig_words = [w for w in words if w not in stop_words]
    if len(sig_words) >= 2 and "DATABASE MANAGEMENT" not in up_name:
        initials = "".join(w[0] for w in sig_words)
        if len(initials) >= 2:
            if is_lab_name:
                aliases.append(f"{initials} LAB")
            else:
                aliases.append(initials)

    # Handle "&" preserved acronyms like SE&PM
    if "&" in up_name and len(sig_words) >= 3:
        parts = [p.strip() for p in up_name.split("&")]
        amp_initials = "&".join(
            "".join(w[0] for w in p.split() if w not in stop_words)
            for p in parts if p.strip()
        )
        if len(amp_initials) >= 3:
            aliases.append(amp_initials)

    # Common academic abbreviations
    if "BIOLOGY" in up_name:
        aliases.append("BIO")
    if "MONGO" in up_name:
        aliases.extend(["MONGO DB", "MONGO DB LAB"])
    if "DISCRETE MATHEMATICAL" in up_name:
        aliases.append("DMS")
    if "ENVIRONMENTAL" in up_name:
        aliases.append("EVS")
    if "MINI PROJECT" in up_name:
        aliases.append("MINI PROJECT")
    if "RESEARCH METHODOLOGY" in up_name:
        aliases.append("RM")
    if "DATA VISUALIZATION" in up_name:
        aliases.extend(["DV", "DV LAB"])
    if "THEORY OF COMPUTATION" in up_name:
        aliases.append("TOC")
    if "UNIX" in up_name:
        aliases.append("USP")
    if "DATABASE MANAGEMENT" in up_name:
        aliases.extend(["DBMS", "DBMS LAB"] if "LAB" in words else ["DBMS"])
    if "ARTIFICIAL INTELLIGENCE" in up_name:
        aliases.extend(["AI", "AI LAB"] if "LAB" in words else ["AI"])

    return aliases


def clean_ocr_typos(text: str) -> str:
    """Normalize common OCR misrecognitions and substitutions in timetable text."""
    if not text:
        return ""
    res = text
    # TOC misreads
    res = re.sub(r"[•·*]\s*(?:roc|TOC|roc)\b", "TOC", res, flags=re.IGNORECASE)
    res = re.sub(r"\b•roc\b", "TOC", res, flags=re.IGNORECASE)
    # SKILL LAB / MONGO DB LAB misreads
    res = re.sub(r"\bKILL\s+LAB\b", "SKILL LAB", res, flags=re.IGNORECASE)
    res = re.sub(r"\bMONGO\s+DB\s+LA\b", "MONGO DB LAB", res, flags=re.IGNORECASE)
    # PE/AP misreads
    res = re.sub(r"\bPEJAP\b", "PE/AP", res, flags=re.IGNORECASE)
    # BCS51SC / BCS5 1 SC -> BCS515C
    res = re.sub(r"\bBCS51S([A-Z])\b", r"BCS515\1", res, flags=re.IGNORECASE)
    res = re.sub(r"\bBCS51\s+([A-Z0-9])\s*([A-Z])\b", r"BCS515\2", res, flags=re.IGNORECASE)
    res = re.sub(r"\bBCS51\b(?!\d)", "BCS515C", res, flags=re.IGNORECASE)
    # BA1586 -> BAI586, BAIS86 -> BAI586
    res = re.sub(r"\bBA[1I][S5]86\b", "BAI586", res, flags=re.IGNORECASE)
    res = re.sub(r"\bBA1(\d{3})\b", r"BAI\1", res, flags=re.IGNORECASE)
    # BAILS04 / BA11 -> BAIL504
    res = re.sub(r"\bBAIL[S5](\d{2})\b", r"BAIL5\1", res, flags=re.IGNORECASE)
    res = re.sub(r"\bBA11\b", "BAIL504", res, flags=re.IGNORECASE)
    # BCSSxx -> BCS5xx
    res = re.sub(r"\bBCSS0([0-9])\b", r"BCS50\1", res, flags=re.IGNORECASE)
    res = re.sub(r"\bBCSSOI\b", "BCS501", res, flags=re.IGNORECASE)
    res = re.sub(r"\bBCSSOE\b", "BCS503", res, flags=re.IGNORECASE)
    # BDSIA56B / BDSLA56B -> BDSL456B
    res = re.sub(r"\bBDSL?[IA]56B\b", "BDSL456B", res, flags=re.IGNORECASE)
    # GAD402 -> BAD402
    res = re.sub(r"\bGAD402\b", "BAD402", res, flags=re.IGNORECASE)
    # HRMKS57 / BRVIK557 / RMKSS -> BRMK557
    res = re.sub(r"\b(?:HRMKS57|BRVIK557|RMKSS)\b", "BRMK557", res, flags=re.IGNORECASE)
    return res


def extract_text_from_pdf(file_bytes_or_stream) -> str:
    """Extract all text pages from an uploaded PDF document."""
    if PdfReader is None:
        raise ValueError("pypdf is not available for PDF processing.")
    if isinstance(file_bytes_or_stream, bytes):
        stream = io.BytesIO(file_bytes_or_stream)
    else:
        stream = file_bytes_or_stream
    reader = PdfReader(stream)
    text_chunks = []
    for page in reader.pages:
        page_text = page.extract_text()
        if page_text:
            text_chunks.append(page_text)
    return "\n".join(text_chunks)


def _iter_docx_tables_recursive(tables):
    """Yield every table in a python-docx table list, including nested tables inside cells."""
    for table in tables:
        yield table
        seen_cells = set()
        for row in table.rows:
            for cell in row.cells:
                tc_id = id(cell._tc)
                if tc_id in seen_cells:
                    continue
                seen_cells.add(tc_id)
                if cell.tables:
                    yield from _iter_docx_tables_recursive(cell.tables)


def _extract_docx_textbox_lines(root_element) -> List[str]:
    """Extract paragraph text from Word text boxes / drawing shapes (w:txbxContent)."""
    lines: List[str] = []
    if root_element is None:
        return lines
    for p in root_element.xpath(".//w:txbxContent//w:p"):
        text = "".join(p.xpath(".//w:t/text()")).strip()
        if text:
            lines.append(re.sub(r"\s+", " ", text))
    return lines


def extract_text_from_docx(file_bytes_or_stream) -> str:
    """Extract paragraphs, headers/footers, textboxes, and nested tables from a .docx file."""
    try:
        from docx import Document
    except ImportError as exc:
        raise ValueError("python-docx is not available for Word document processing.") from exc

    if isinstance(file_bytes_or_stream, bytes):
        stream = io.BytesIO(file_bytes_or_stream)
    else:
        if hasattr(file_bytes_or_stream, "seek"):
            file_bytes_or_stream.seek(0)
        stream = file_bytes_or_stream

    doc = Document(stream)
    chunks: List[str] = []

    for section in doc.sections:
        for container in (section.header, section.footer):
            for para in container.paragraphs:
                txt = (para.text or "").strip()
                if txt:
                    chunks.append(txt)
            for tbl in _iter_docx_tables_recursive(container.tables):
                for row in tbl.rows:
                    cells = [re.sub(r"\s+", " ", (c.text or "").strip()) for c in row.cells]
                    if any(cells):
                        chunks.append("\t".join(cells))

    for para in doc.paragraphs:
        txt = (para.text or "").strip()
        if txt:
            chunks.append(txt)

    chunks.extend(_extract_docx_textbox_lines(doc.element.body))

    for table in _iter_docx_tables_recursive(doc.tables):
        for row in table.rows:
            cells = [
                re.sub(r"\s+", " ", (cell.text or "").strip())
                for cell in row.cells
            ]
            if any(cells):
                chunks.append("\t".join(cells))

    return "\n".join(chunks).strip()


def parse_timetable_from_docx(
    file_bytes_or_stream,
    *,
    subject_filter: Optional[str] = None,
    term_start: Optional[date] = None,
    term_end: Optional[date] = None,
) -> Dict[str, Any]:
    """Production-ready parser for .docx timetable documents (tables, text, and embedded images)."""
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

    eff_from_str = term_start.isoformat() if term_start else ""
    eff_to_str = term_end.isoformat() if term_end else ""
    clean_filter = subject_filter.strip().upper() if subject_filter and subject_filter.strip() else None
    aliases = get_subject_aliases(subject_filter, raw_text) if subject_filter else []

    all_slots: List[Dict[str, Any]] = []
    ignore_words = ("LUNCH", "BREAK", "TEA", "RECESS", "SHORT BREAK")

    for table in _iter_docx_tables_recursive(doc.tables):
        grid: List[List[str]] = []
        for row in table.rows:
            grid.append([re.sub(r"\s+", " ", (c.text or "").strip()) for c in row.cells])
        if len(grid) < 2:
            continue

        # Layout A: Pick the header row with the MOST time ranges (avoids picking a row that only has Break times)
        time_col_map: Dict[int, Tuple[time, time, str]] = {}
        header_idx = -1
        for r_idx, r_cells in enumerate(grid[:6]):
            col_times: Dict[int, Tuple[time, time, str]] = {}
            for c_idx, cell_txt in enumerate(r_cells):
                ranges = extract_time_ranges_from_line(clean_ocr_typos(cell_txt))
                if ranges:
                    col_times[c_idx] = ranges[0]
            if len(col_times) >= 2 and len(col_times) > len(time_col_map):
                time_col_map = col_times
                header_idx = r_idx

        if time_col_map:
            # Check if a row above header_idx has explicit period numbers (e.g. 1, 2, ..., 7)
            col_period_labels: Dict[int, str] = {}
            if header_idx > 0:
                above_cells = grid[header_idx - 1]
                for c_idx in time_col_map:
                    if c_idx < len(above_cells):
                        m_p = re.fullmatch(r"\s*(?:P|Period)?\s*([1-9]|10)\s*", above_cells[c_idx], re.IGNORECASE)
                        if m_p:
                            col_period_labels[c_idx] = m_p.group(1)

            ordered_cols = sorted(time_col_map.keys())
            for r_idx in range(header_idx + 1, len(grid)):
                r_cells = grid[r_idx]
                row_day = None
                for c_idx in range(min(2, len(r_cells))):
                    row_day = match_weekday(r_cells[c_idx])
                    if row_day is not None:
                        break
                if row_day is None:
                    continue

                period_num = 0
                for c_idx in ordered_cols:
                    st, et, _ = time_col_map[c_idx]
                    cell_txt = r_cells[c_idx] if c_idx < len(r_cells) else ""
                    upper_cell = cell_txt.upper()
                    if any(ign in upper_cell for ign in ignore_words):
                        continue
                    period_num += 1
                    if not cell_txt:
                        continue
                    p_label = col_period_labels.get(c_idx, str(period_num))
                    all_slots.append(
                        {
                            "weekday": WEEKDAY_NAMES[row_day],
                            "period": p_label,
                            "start_time": st.strftime("%H:%M"),
                            "end_time": et.strftime("%H:%M"),
                            "effective_from": eff_from_str,
                            "effective_to": eff_to_str,
                            "raw_cell": cell_txt,
                        }
                    )
            continue

        # Layout B: Weekdays in header row, time ranges in rows
        day_col_map: Dict[int, int] = {}
        day_header_idx = -1
        for r_idx, r_cells in enumerate(grid[:6]):
            d_cols: Dict[int, int] = {}
            for c_idx, cell_txt in enumerate(r_cells):
                d = match_weekday(cell_txt)
                if d is not None:
                    d_cols[c_idx] = d
            if len(d_cols) >= 2:
                day_col_map = d_cols
                day_header_idx = r_idx
                break

        if day_col_map:
            period_num = 0
            for r_idx in range(day_header_idx + 1, len(grid)):
                r_cells = grid[r_idx]
                row_time = None
                for c_idx in range(min(2, len(r_cells))):
                    ranges = extract_time_ranges_from_line(clean_ocr_typos(r_cells[c_idx]))
                    if ranges:
                        row_time = ranges[0]
                        break
                if row_time is None:
                    continue
                st, et, _ = row_time
                period_num += 1
                for c_idx, day_num in day_col_map.items():
                    cell_txt = r_cells[c_idx] if c_idx < len(r_cells) else ""
                    upper_cell = cell_txt.upper()
                    if not cell_txt or any(ign in upper_cell for ign in ignore_words):
                        continue
                    all_slots.append(
                        {
                            "weekday": WEEKDAY_NAMES[day_num],
                            "period": str(period_num),
                            "start_time": st.strftime("%H:%M"),
                            "end_time": et.strftime("%H:%M"),
                            "effective_from": eff_from_str,
                            "effective_to": eff_to_str,
                            "raw_cell": cell_txt,
                        }
                    )

    if not all_slots and raw_text:
        text_parsed = parse_timetable_text(
            raw_text,
            subject_filter=subject_filter,
            term_start=term_start,
            term_end=term_end,
        )
        if text_parsed.get("slots"):
            return text_parsed

    if not all_slots:
        img_bytes = extract_largest_image_from_docx(raw_bytes)
        if img_bytes and len(img_bytes) > 4096:
            return parse_timetable_from_image(
                img_bytes,
                subject_filter=subject_filter,
                term_start=term_start,
                term_end=term_end,
            )

    # Deduplicate and sort
    seen = set()
    unique_all: List[Dict[str, Any]] = []
    for s in all_slots:
        k = (s["weekday"], s["period"], s["start_time"])
        if k not in seen:
            seen.add(k)
            unique_all.append(s)

    day_order = {name: i for i, name in enumerate(WEEKDAY_NAMES)}
    unique_all.sort(key=lambda s: (day_order.get(s["weekday"], 9), s["start_time"]))

    if clean_filter:
        filtered_slots = [
            s for s in unique_all if any(a in s["raw_cell"].upper() for a in aliases)
        ]
        filter_matched = len(filtered_slots) > 0
        final_slots = filtered_slots if filter_matched else unique_all
    else:
        filter_matched = True
        final_slots = unique_all

    # Extract subject metadata from any Subject Code / Subject Name / Faculty legend table
    legend_meta: Dict[str, Dict[str, str]] = {}
    for table in _iter_docx_tables_recursive(doc.tables):
        for row in table.rows:
            cells = [re.sub(r"\s+", " ", (c.text or "").strip()) for c in row.cells]
            if len(cells) >= 2:
                codes_in_c0 = COURSE_CODE_REGEX.findall(cells[0])
                if codes_in_c0 and "SUBJECT" not in cells[0].upper():
                    ucode = codes_in_c0[0].upper()
                    if ucode not in legend_meta:
                        legend_meta[ucode] = {
                            "name": cells[1] if len(cells) > 1 else ucode,
                            "faculty": cells[2] if len(cells) > 2 else "",
                        }

    detected_subjects: List[Dict[str, Any]] = []
    found_codes = set()
    for s in unique_all:
        cell_text = s.get("raw_cell", "")
        upper_cell = cell_text.upper()
        matched_codes = [c.upper() for c in COURSE_CODE_REGEX.findall(cell_text)]
        for lcode in legend_meta:
            if lcode in upper_cell and lcode not in matched_codes:
                matched_codes.append(lcode)
        for ucode in matched_codes:
            if ucode not in IGNORE_CELL_WORDS and ucode not in found_codes:
                found_codes.add(ucode)
                is_lab = "LAB" in upper_cell or "LAB" in (legend_meta.get(ucode, {}).get("name", "").upper())
                detected_subjects.append(
                    {
                        "code": ucode,
                        "display_code": f"{ucode} (LAB)" if is_lab and not ucode.endswith("LAB") else ucode,
                        "is_lab": is_lab,
                        "name": legend_meta.get(ucode, {}).get("name", ucode),
                        "faculty": legend_meta.get(ucode, {}).get("faculty", ""),
                        "aliases": [ucode],
                        "slot_count": 0,
                        "slots": [],
                    }
                )
    for ds in detected_subjects:
        ds_slots = [s for s in unique_all if ds["code"].upper() in s["raw_cell"].upper()]
        ds["slot_count"] = len(ds_slots)
        ds["slots"] = ds_slots

    return {
        "status": "ok",
        "slots": final_slots,
        "all_slots": unique_all,
        "detected_subjects": detected_subjects,
        "total_extracted": len(final_slots),
        "filter_matched": filter_matched,
        "raw_text": raw_text,
    }


def extract_largest_image_from_docx(file_bytes_or_stream) -> Optional[bytes]:
    """Return the largest embedded image (bytes) inside a .docx archive, if any."""
    import zipfile

    if isinstance(file_bytes_or_stream, bytes):
        stream = io.BytesIO(file_bytes_or_stream)
    else:
        if hasattr(file_bytes_or_stream, "seek"):
            file_bytes_or_stream.seek(0)
        stream = file_bytes_or_stream

    image_exts = (".png", ".jpg", ".jpeg", ".webp", ".bmp")
    best_bytes: Optional[bytes] = None
    with zipfile.ZipFile(stream, "r") as zf:
        for name in zf.namelist():
            lower = name.lower()
            if lower.startswith("word/media/") and lower.endswith(image_exts):
                data = zf.read(name)
                if best_bytes is None or len(data) > len(best_bytes):
                    best_bytes = data
    return best_bytes


def normalize_time(hour: int, minute: int, am_pm: Optional[str] = None) -> time:
    """Convert parsed hour/minute to 24-hour time.
    
    If am_pm is omitted, college schedules typically run from 8:00 AM to 5:00 PM.
    Hours 1..6 without PM are treated as afternoon (13:00..18:00).
    """
    if am_pm:
        am_pm = am_pm.upper()
        if am_pm == "PM" and hour < 12:
            hour += 12
        elif am_pm == "AM" and hour == 12:
            hour = 0
    else:
        if 1 <= hour <= 6:
            hour += 12
    return time(hour, minute)


def extract_time_ranges_from_line(line: str) -> List[Tuple[time, time, str]]:
    """Find all time ranges in a single line or header."""
    matches = []
    # Support formats: "08:30-09:25", "9.25 AM to 10.20 AM", "1:15-2:10", "14:00 - 15:00"
    for m in TIME_RANGE_REGEX.finditer(line):
        h1, m1, ap1, h2, m2, ap2 = m.groups()
        if ap2 and not ap1:
            ap1 = ap2
        t1 = normalize_time(int(h1), int(m1), ap1)
        t2 = normalize_time(int(h2), int(m2), ap2)
        if t2 <= t1:
            if t2.hour < t1.hour:
                t2 = time(t2.hour + 12, t2.minute)
        matches.append((t1, t2, m.group(0)))
    return matches


def match_weekday(text: str) -> Optional[int]:
    """Identify which weekday number (0=Mon .. 6=Sun) matches text."""
    for day_num, pattern in WEEKDAY_PATTERNS.items():
        if pattern.search(text):
            return day_num
    return None


def get_subject_aliases(target_code: Optional[str], raw_text: str = "") -> List[str]:
    """Get all alias variations and acronyms for a subject code."""
    if not target_code or not str(target_code).strip():
        return []
    target_clean = str(target_code).strip().upper()
    clean = target_clean.replace("-", "").replace(" ", "")
    aliases = {clean, target_clean}

    # Check known subject codes in pre-defined mapping
    if clean in COMMON_SUBJECT_ALIASES:
        aliases.update(COMMON_SUBJECT_ALIASES[clean])

    # Check if target_code itself matches an acronym in COMMON_SUBJECT_ALIASES
    for code, mapped_list in COMMON_SUBJECT_ALIASES.items():
        if any(clean == a.upper().replace("-", "").replace(" ", "") for a in mapped_list):
            aliases.add(code)
            aliases.update(mapped_list)

    # If code has year prefix like "21CS51" -> also match "CS51"
    prefix_match = re.match(r"^\d{2}([A-Z]+\d+[A-Z]*)$", clean)
    if prefix_match:
        aliases.add(prefix_match.group(1))

    return [a for a in aliases if len(a) >= 2]


def _preprocess_image_for_ocr(pil_img: "Image.Image") -> "Image.Image":
    """Enhance photo contrast, sharpness, and resolution for cleaner OCR on timetable photos."""
    img = pil_img
    if ImageOps is not None:
        img = ImageOps.exif_transpose(img)
        img = ImageOps.grayscale(img)
        img = ImageOps.autocontrast(img, cutoff=1)
    if img.width < 2000:
        scale = 2 if img.width >= 900 else 3
        img = img.resize((img.width * scale, img.height * scale), Image.Resampling.LANCZOS)
    if ImageEnhance is not None:
        img = ImageEnhance.Contrast(img).enhance(1.35)
    if ImageFilter is not None:
        img = img.filter(ImageFilter.SHARPEN)
    return img.convert("RGBA")


def parse_timetable_from_image(
    file_bytes_or_stream,
    *,
    subject_filter: Optional[str] = None,
    term_start: Optional[date] = None,
    term_end: Optional[date] = None,
) -> Dict[str, Any]:
    """Extract and parse timetable slots directly from an uploaded image using native OCR."""
    if Image is None:
        raise ValueError("Pillow is required for image processing.")

    if isinstance(file_bytes_or_stream, bytes):
        orig_img = Image.open(io.BytesIO(file_bytes_or_stream))
    else:
        orig_img = Image.open(file_bytes_or_stream)

    pil_img = _preprocess_image_for_ocr(orig_img)

    raw_text = ""
    words_data = []

    # Attempt native Windows OCR with spatial word coordinates
    if winocr is not None:
        try:
            import asyncio
            from winrt.windows.media.ocr import OcrEngine
            from winrt.windows.globalization import Language
            from winrt.windows.storage.streams import DataWriter
            from winrt.windows.graphics.imaging import SoftwareBitmap, BitmapPixelFormat

            writer = DataWriter()
            writer.write_bytes(pil_img.tobytes())
            sb = SoftwareBitmap.create_copy_from_buffer(
                writer.detach_buffer(), BitmapPixelFormat.RGBA8, pil_img.width, pil_img.height
            )
            engine = OcrEngine.try_create_from_language(Language("en"))

            async def run_ocr():
                return await engine.recognize_async(sb)

            try:
                loop = asyncio.get_running_loop()
            except RuntimeError:
                loop = None

            if loop and loop.is_running():
                import concurrent.futures
                with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
                    ocr_res = pool.submit(lambda: asyncio.run(run_ocr())).result()
            else:
                ocr_res = asyncio.run(run_ocr())

            raw_text = ocr_res.text or ""
            for line in ocr_res.lines:
                for w in line.words:
                    r = w.bounding_rect
                    words_data.append({"text": w.text, "x": r.x, "y": r.y, "w": r.width, "h": r.height})
        except Exception:
            pass

    if not words_data and not raw_text:
        tess_res = run_tesseract_tsv(pil_img)
        if tess_res is not None:
            raw_text, words_data = tess_res
        elif winocr is None:
            raise ServerOcrUnavailableError("Server OCR engine unavailable.")

    return parse_timetable_from_ocr_payload(
        words_data,
        raw_text,
        img_width=float(pil_img.width),
        img_height=float(pil_img.height),
        subject_filter=subject_filter,
        term_start=term_start,
        term_end=term_end,
    )


def parse_timetable_from_ocr_payload(
    words_data: List[Dict[str, Any]],
    raw_text: str,
    *,
    img_width: float = 1000.0,
    img_height: float = 800.0,
    subject_filter: Optional[str] = None,
    term_start: Optional[date] = None,
    term_end: Optional[date] = None,
) -> Dict[str, Any]:
    """Parse timetable slots from pre-extracted OCR words and/or raw text."""
    if words_data and len(words_data) > 10:
        return extract_slots_from_spatial_words(
            words_data,
            raw_text=raw_text,
            img_width=img_width,
            img_height=img_height,
            subject_filter=subject_filter,
            term_start=term_start,
            term_end=term_end,
        )

    return parse_timetable_text(
        raw_text,
        subject_filter=subject_filter,
        term_start=term_start,
        term_end=term_end,
    )


def extract_subjects_from_timetable_words(
    words: List[Dict[str, Any]],
    raw_text: str = "",
    img_width: float = 1000.0,
    img_height: float = 800.0,
) -> List[Dict[str, Any]]:
    """Extract subjects, course codes, names, faculty, and aliases from footer reference table."""
    # Dynamically find the start of the footer reference table
    footer_headers = [
        w["y"]
        for w in words
        if any(kw in w.get("text", "").upper() for kw in ["SUBJECT", "CODE", "FACULTY", "SL.NO", "NAME OF THE", "STAFF"])
        and w.get("y", 0) > img_height * 0.4
    ]
    footer_y = min(footer_headers) - 8 if footer_headers else (img_height * 0.52)

    footer_words = [w for w in words if w.get("y", 0) >= footer_y]
    if not footer_words:
        return []

    footer_words.sort(key=lambda w: (w["y"], w["x"]))

    # Group words into horizontal lines (scale tolerance with image height)
    y_tol = max(10.0, img_height * 0.013)
    rows: List[Dict[str, Any]] = []
    for w in footer_words:
        cy = w["y"] + w["h"] / 2
        matched = False
        for r in rows:
            if abs(r["cy"] - cy) <= y_tol:
                r["words"].append(w)
                matched = True
                break
        if not matched:
            rows.append({"cy": cy, "words": [w]})

    rows.sort(key=lambda r: r["cy"])

    # Dynamically locate footer column boundaries using course codes and faculty prefixes (Mr./Ms./Dr./Prof.)
    fac_prefix_xs = [
        w["x"]
        for w in footer_words
        if re.match(r"^(?:Mr|Ms|Mrs|Dr|Prof)\.?$", w.get("text", "").strip(), re.IGNORECASE)
        and w.get("x", 0) > img_width * 0.48
    ]
    if fac_prefix_xs:
        # Use a conservative percentile/minimum so faculty column starts cleanly before Mr./Ms./Dr.
        fac_prefix_xs.sort()
        name_col_end = fac_prefix_xs[0] - img_width * 0.01
    else:
        name_col_end = img_width * 0.58

    code_col_end = img_width * 0.215

    detected_subjects: List[Dict[str, Any]] = []
    for r in rows:
        r["words"].sort(key=lambda w: w["x"])
        code_text = " ".join(w["text"] for w in r["words"] if w["x"] < code_col_end).strip()
        name_text = " ".join(w["text"] for w in r["words"] if code_col_end <= w["x"] < name_col_end).strip()
        fac_text = " ".join(w["text"] for w in r["words"] if w["x"] >= name_col_end).strip()

        if (
            not code_text
            or any(
                kw in code_text.upper()
                for kw in ["SUBJECT", "CODE", "SUB", "TIME", "HEAD", "PRIN", "SIGN", "DATE", "DEPT", "CLASS", "PERIOD"]
            )
        ):
            continue

        # Clean OCR text and normalize course code
        clean_code = clean_ocr_typos(code_text)
        raw_primary = clean_code.split("/")[0].split()[0]
        primary_code = normalize_course_code(raw_primary)

        if not re.match(r"^[A-Z0-9]{3,}$", primary_code):
            continue

        aliases = _generate_subject_aliases(primary_code, name_text)
        if primary_code in COMMON_SUBJECT_ALIASES:
            aliases.extend(COMMON_SUBJECT_ALIASES[primary_code])

        up_name = name_text.upper()

        # Unique aliases preserving order
        seen = set()
        unique_aliases = []
        for a in aliases:
            ua = a.strip()
            if ua and ua.upper() not in seen:
                seen.add(ua.upper())
                unique_aliases.append(ua)

        is_lab = (
            "LAB" in up_name
            or "LABORATORY" in up_name
            or bool(re.match(r"^[A-Z]{2,3}L\d", primary_code))
        )
        display_code = f"{primary_code} (LAB)" if is_lab and not primary_code.endswith("LAB") else primary_code

        detected_subjects.append(
            {
                "code": primary_code,
                "display_code": display_code,
                "is_lab": is_lab,
                "name": name_text,
                "faculty": fac_text,
                "aliases": unique_aliases,
                "slot_count": 0,
                "slots": [],
            }
        )

    # Check if SKILL LAB is in timetable grid
    if any("SKILL" in clean_ocr_typos(w.get("text", "")).upper() or "KILL" in w.get("text", "").upper() for w in words):
        detected_subjects.append(
            {
                "code": "SKILL LAB",
                "display_code": "SKILL LAB",
                "is_lab": True,
                "name": "SKILL LAB",
                "faculty": "",
                "aliases": ["SKILL LAB", "SKILL", "KILL LAB"],
                "slot_count": 0,
                "slots": [],
            }
        )

    return detected_subjects


def detect_layout_orientation_and_days(
    words: List[Dict[str, Any]], W: float, H: float
) -> Tuple[str, List[str]]:
    """Detect whether days are in rows (standard) or in columns (inverted), and whether Saturday is included."""
    detected_days = []
    has_saturday = False

    for w in words:
        clean = re.sub(r"[^A-Z]", "", w.get("text", "").upper())
        if clean in ("SAT", "SATURDAY"):
            has_saturday = True
        for day_num, pattern in WEEKDAY_PATTERNS.items():
            if pattern.search(w.get("text", "")):
                detected_days.append(
                    {
                        "day": WEEKDAY_NAMES[day_num],
                        "cx": w["x"] + w["w"] / 2,
                        "cy": w["y"] + w["h"] / 2,
                    }
                )
                break

    # Determine working days list
    base_days = ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday"]
    if has_saturday:
        base_days.append("Saturday")

    # If weekdays are spread horizontally across the top (X span > 0.35 * W, Y < 0.35 * H)
    top_days = [d for d in detected_days if d["cy"] < H * 0.35]
    if len(top_days) >= 3:
        xs = [d["cx"] for d in top_days]
        if (max(xs) - min(xs)) > 0.35 * W:
            return "DAYS_IN_COLUMNS", base_days

    return "DAYS_IN_ROWS", base_days


def extract_slots_from_spatial_words(
    words: List[Dict[str, Any]],
    *,
    raw_text: str = "",
    img_width: Optional[float] = None,
    img_height: Optional[float] = None,
    subject_filter: Optional[str] = None,
    term_start: Optional[date] = None,
    term_end: Optional[date] = None,
) -> Dict[str, Any]:
    """Parse slots from 2D OCR word coordinates across any timetable format, orientation, or resolution."""
    eff_from_str = term_start.isoformat() if term_start else ""
    eff_to_str = term_end.isoformat() if term_end else ""

    W = float(img_width) if img_width else 1024.0
    H = float(img_height) if img_height else 887.0

    # 1. Orientation & Days Detection
    orientation, day_names = detect_layout_orientation_and_days(words, W, H)

    # 2. Grid Boundary Detection
    footer_headers = [
        w["y"]
        for w in words
        if any(kw in w.get("text", "").upper() for kw in ["SUBJECT", "CODE", "FACULTY", "SL.NO", "NAME OF THE", "STAFF"])
        and w.get("y", 0) > H * 0.4
    ]
    grid_bottom_y = (min(footer_headers) - 8) if footer_headers else (H * 0.53)

    header_candidates = [
        w["y"] + w["h"]
        for w in words
        if any(kw in w.get("text", "").upper() for kw in ["PERIOD", "TIME", "8:30", "9.25", "10.35", "DAY"])
        and w.get("y", 0) < H * 0.35
    ]
    grid_top_y = (max(header_candidates) + 6) if header_candidates else (H * 0.245)

    # Extract detected subjects from reference table (if present)
    detected_subjects = extract_subjects_from_timetable_words(words, raw_text, img_width=W, img_height=H)

    all_slots: List[Dict[str, Any]] = []

    if orientation == "DAYS_IN_ROWS":
        # Standard Layout: Rows = Weekdays, Columns = Periods
        # Dynamically locate each weekday row's Y-center from left-margin day labels
        day_y_anchors: Dict[str, float] = {}
        for w in words:
            cx = w["x"] + w["w"] / 2
            cy = w["y"] + w["h"] / 2
            if cx <= W * 0.22 and (grid_top_y - H * 0.04) <= cy <= grid_bottom_y:
                d_num = match_weekday(w.get("text", ""))
                if d_num is not None:
                    d_name = WEEKDAY_NAMES[d_num]
                    if d_name not in day_y_anchors:
                        day_y_anchors[d_name] = cy

        if len(day_y_anchors) >= 2:
            # Interpolate any missing weekdays linearly from detected anchors
            detected_indices = [(i, day_y_anchors[d]) for i, d in enumerate(day_names) if d in day_y_anchors]
            if len(detected_indices) >= 2:
                # Linear regression / slope from first and last detected day
                i0, y0 = detected_indices[0]
                i1, y1_anc = detected_indices[-1]
                avg_h = (y1_anc - y0) / max(i1 - i0, 1)
                interpolated = []
                for i, d_name in enumerate(day_names):
                    cy = day_y_anchors[d_name] if d_name in day_y_anchors else (y0 + (i - i0) * avg_h)
                    interpolated.append((d_name, cy))
            else:
                num_days = len(day_names)
                avg_h = (grid_bottom_y - grid_top_y) / max(num_days, 1)
                interpolated = [(d, grid_top_y + (i + 0.5) * avg_h) for i, d in enumerate(day_names)]

            day_rows = []
            for i, (d_name, cy) in enumerate(interpolated):
                y1 = max(grid_top_y - 4, (interpolated[i - 1][1] + cy) / 2) if i > 0 else max(grid_top_y - 4, cy - avg_h * 0.52)
                y2 = min(grid_bottom_y + 4, (cy + interpolated[i + 1][1]) / 2) if i + 1 < len(interpolated) else min(grid_bottom_y + 4, cy + avg_h * 0.52)
                day_rows.append((d_name, y1, y2))
        else:
            num_days = len(day_names)
            row_height = (grid_bottom_y - grid_top_y) / max(num_days, 1)
            day_rows = [(d, grid_top_y + i * row_height, grid_top_y + (i + 1) * row_height) for i, d in enumerate(day_names)]

        # Dynamically locate period column X-centers from header row numbers (1..7)
        period_hdr_x: Dict[str, float] = {}
        period_hdr_pts: List[Tuple[float, float]] = []
        for w in words:
            cy = w["y"] + w["h"] / 2
            cx = w["x"] + w["w"] / 2
            txt = w.get("text", "").strip()
            if (H * 0.10) <= cy <= (grid_top_y + H * 0.02) and cx > W * 0.10:
                if txt in ("1", "2", "3", "4", "5", "6", "7", "8") and txt not in period_hdr_x:
                    period_hdr_x[txt] = cx
                    period_hdr_pts.append((cx, cy))

        # Estimate horizontal photo tilt (dy/dx) from period header row to deskew row Y-coordinates
        skew_slope = 0.0
        if len(period_hdr_pts) >= 4:
            period_hdr_pts.sort(key=lambda pt: pt[0])
            x_left, y_left = period_hdr_pts[0]
            x_right, y_right = period_hdr_pts[-1]
            if (x_right - x_left) > W * 0.35:
                candidate_slope = (y_right - y_left) / (x_right - x_left)
                if abs(candidate_slope) <= 0.08:
                    skew_slope = candidate_slope

        def _deskew_cy(w: Dict[str, Any]) -> float:
            cx = w["x"] + w["w"] / 2
            cy = w["y"] + w["h"] / 2
            return cy - skew_slope * (cx - W * 0.10)

        is_ksit = any("KSIT" in w.get("text", "").upper() or "OB-40" in w.get("text", "").upper() or "8:30" in w.get("text", "") for w in words)

        if len(period_hdr_x) >= 5 and is_ksit:
            ordered_p = sorted(period_hdr_x.items(), key=lambda item: int(item[0]))
            # Estimate typical single-column width from adjacent non-break periods (e.g. 1->2, 3->4, 5->6, 6->7)
            widths = []
            for i in range(len(ordered_p) - 1):
                p_curr, cx_curr = ordered_p[i]
                p_next, cx_next = ordered_p[i + 1]
                if int(p_next) - int(p_curr) == 1 and not (p_curr == "2" and p_next == "3") and not (p_curr == "4" and p_next == "5"):
                    widths.append(cx_next - cx_curr)
            col_w = sum(widths) / len(widths) if widths else (W * 0.105)

            # Infer Period "1" if OCR missed it in the header but "2" is present
            if "1" not in period_hdr_x and "2" in period_hdr_x:
                period_hdr_x["1"] = max(W * 0.12, period_hdr_x["2"] - col_w)
                ordered_p = sorted(period_hdr_x.items(), key=lambda item: int(item[0]))

            col_boundaries = []
            for idx_p, (p_num, cx) in enumerate(ordered_p):
                x1 = cx - col_w * 0.52
                x2 = cx + col_w * 0.52
                if idx_p > 0 and int(ordered_p[idx_p - 1][0]) == int(p_num) - 1 and not (p_num in ("3", "5")):
                    x1 = (ordered_p[idx_p - 1][1] + cx) / 2
                if idx_p + 1 < len(ordered_p) and int(ordered_p[idx_p + 1][0]) == int(p_num) + 1 and not (p_num in ("2", "4")):
                    x2 = (cx + ordered_p[idx_p + 1][1]) / 2
                st, et = STANDARD_PERIOD_TIMINGS.get(p_num, ("09:00", "10:00"))
                col_boundaries.append((p_num, x1, x2, st, et))
        elif is_ksit:
            col_boundaries = [
                ("1", 0.078 * W, 0.180 * W, "08:30", "09:25"),
                ("2", 0.180 * W, 0.288 * W, "09:25", "10:20"),
                ("3", 0.360 * W, 0.490 * W, "10:35", "11:30"),
                ("4", 0.490 * W, 0.605 * W, "11:30", "12:25"),
                ("5", 0.695 * W, 0.795 * W, "13:15", "14:10"),
                ("6", 0.795 * W, 0.898 * W, "14:10", "15:05"),
                ("7", 0.898 * W, 1.000 * W, "15:05", "16:00"),
            ]
        else:
            # Universal column proportional subdivision (standard 6-period default)
            col_boundaries = [
                ("1", 0.12 * W, 0.26 * W, "09:00", "10:00"),
                ("2", 0.26 * W, 0.40 * W, "10:00", "11:00"),
                ("3", 0.40 * W, 0.55 * W, "11:15", "12:15"),
                ("4", 0.55 * W, 0.70 * W, "13:15", "14:15"),
                ("5", 0.70 * W, 0.85 * W, "14:15", "15:15"),
                ("6", 0.85 * W, 1.00 * W, "15:15", "16:15"),
            ]

        # Helper to look up column x-bounds by period number
        col_map = {p_num: (x1, x2) for p_num, x1, x2, _, _ in col_boundaries}

        for day_name, y1, y2 in day_rows:
            p1_x1 = col_map.get("1", (0.078 * W, 0.180 * W))[0]
            p2_x2 = col_map.get("2", (0.180 * W, 0.288 * W))[1]
            p3_x1, p3_x2 = col_map.get("3", (0.360 * W, 0.490 * W))
            p4_x2 = col_map.get("4", (0.490 * W, 0.605 * W))[1]
            p5_x1 = col_map.get("5", (0.695 * W, 0.795 * W))[0]

            # Check P1-P3 span (e.g. TUE MONGO DB LAB / ADA LAB spanning P1..P3 across Tea Break)
            p12_words = [
                w["text"]
                for w in words
                if y1 <= _deskew_cy(w) <= y2 and p1_x1 <= (w["x"] + w["w"] / 2) <= p2_x2
            ]
            p3_words = [
                w["text"]
                for w in words
                if y1 <= _deskew_cy(w) <= y2 and p3_x1 <= (w["x"] + w["w"] / 2) <= p3_x2
            ]
            p12_text = " ".join(p12_words).upper()
            p3_text = " ".join(p3_words).upper()
            is_p123_lab = (
                "LAB" in p12_text
                and any(b in p12_text for b in ["B1", "B2", "404", "406"])
                and "LAB" in p3_text
                and not COURSE_CODE_REGEX.search(p3_text)
            )
            p123_words = [
                w["text"]
                for w in words
                if y1 <= _deskew_cy(w) <= y2 and p1_x1 <= (w["x"] + w["w"] / 2) <= p3_x2
            ] if is_p123_lab else []

            # Check P3-P4 span
            p34_words = [
                w["text"]
                for w in words
                if y1 <= _deskew_cy(w) <= y2 and p3_x1 <= (w["x"] + w["w"] / 2) <= p4_x2
            ]
            p34_text = " ".join(p34_words).upper()
            is_p34_lab = not is_p123_lab and "LAB" in p34_text and any(b in p34_text for b in ["B1", "B2", "406A", "406B", "404"])

            # Check P5-P7 afternoon span (or P6-P7 span when P5 has its own subject)
            p5_x1, p5_x2 = col_map.get("5", (0.695 * W, 0.795 * W))
            p6_x1 = col_map.get("6", (0.795 * W, 0.898 * W))[0]
            p5_words = [
                w["text"]
                for w in words
                if y1 <= _deskew_cy(w) <= y2 and p5_x1 <= (w["x"] + w["w"] / 2) <= p5_x2
            ]
            p67_words = [
                w["text"]
                for w in words
                if y1 <= _deskew_cy(w) <= y2 and p6_x1 <= (w["x"] + w["w"] / 2) <= W
            ]
            p5_text = clean_ocr_typos(" ".join(p5_words)).upper()
            p67_text = clean_ocr_typos(" ".join(p67_words)).upper()
            p5_has_own_code = bool(COURSE_CODE_REGEX.search(p5_text)) and not any(
                kw in p5_text for kw in ["MINI PROJECT", "SKILL LAB", "NSS", "SPORTS", "YOGA"]
            )
            pm_span_words = [
                w["text"]
                for w in words
                if y1 <= _deskew_cy(w) <= y2 and p5_x1 <= (w["x"] + w["w"] / 2) <= W
            ]
            pm_span_text = clean_ocr_typos(" ".join(pm_span_words)).upper()

            is_p67_span = p5_has_own_code and any(
                kw in p67_text for kw in ["SKILL LAB", "NSS", "SPORTS", "YOGA", "PE/AP", "PE"]
            )
            is_pm_span = (not p5_has_own_code) and (
                any(kw in pm_span_text for kw in ["SKILL LAB", "MINI PROJECT", "NSS", "SPORTS", "YOGA"])
                or ("LAB" in pm_span_text and any(b in pm_span_text for b in ["B1", "B2", "404", "406"]))
            )

            for p_num, x1, x2, st, et in col_boundaries:
                cell_words = [
                    w["text"]
                    for w in words
                    if y1 <= _deskew_cy(w) <= y2 and x1 <= (w["x"] + w["w"] / 2) <= x2
                ]

                if is_p123_lab and p_num in ("1", "2", "3"):
                    cell_words = p123_words
                elif is_p34_lab and p_num in ("3", "4"):
                    cell_words = p34_words
                elif is_p67_span and p_num in ("6", "7"):
                    cell_words = p67_words
                elif is_pm_span and p_num in ("5", "6", "7"):
                    cell_words = pm_span_words

                raw_cell = clean_ocr_typos(" ".join(cell_words).strip())
                if not raw_cell:
                    continue

                all_slots.append(
                    {
                        "weekday": day_name,
                        "period": p_num,
                        "start_time": st,
                        "end_time": et,
                        "effective_from": eff_from_str,
                        "effective_to": eff_to_str,
                        "raw_cell": raw_cell,
                        "subject_code": "",
                        "subject_name": "",
                        "faculty_name": "",
                        "all_matched_codes": [],
                    }
                )
    else:
        # Inverted Layout: Columns = Weekdays, Rows = Periods
        num_days = len(day_names)
        col_w = (W * 0.85) / max(num_days, 1)
        day_cols = [(d, 0.15 * W + i * col_w, 0.15 * W + (i + 1) * col_w) for i, d in enumerate(day_names)]

        # Row periods (typically 4 to 8 periods down the Y-axis)
        period_rows = [
            ("1", grid_top_y + 0 * 50, grid_top_y + 1 * 50, "09:00", "10:00"),
            ("2", grid_top_y + 1 * 50, grid_top_y + 2 * 50, "10:00", "11:00"),
            ("3", grid_top_y + 2 * 50, grid_top_y + 3 * 50, "11:15", "12:15"),
            ("4", grid_top_y + 3 * 50, grid_top_y + 4 * 50, "13:15", "14:15"),
            ("5", grid_top_y + 4 * 50, grid_top_y + 5 * 50, "14:15", "15:15"),
            ("6", grid_top_y + 5 * 50, grid_top_y + 6 * 50, "15:15", "16:15"),
        ]

        for p_num, y1, y2, st, et in period_rows:
            for day_name, x1, x2 in day_cols:
                cell_words = [
                    w["text"]
                    for w in words
                    if y1 <= (w["y"] + w["h"] / 2) <= y2 and x1 <= (w["x"] + w["w"] / 2) <= x2
                ]
                raw_cell = clean_ocr_typos(" ".join(cell_words).strip())
                if not raw_cell:
                    continue

                all_slots.append(
                    {
                        "weekday": day_name,
                        "period": p_num,
                        "start_time": st,
                        "end_time": et,
                        "effective_from": eff_from_str,
                        "effective_to": eff_to_str,
                        "raw_cell": raw_cell,
                        "subject_code": "",
                        "subject_name": "",
                        "faculty_name": "",
                        "all_matched_codes": [],
                    }
                )

    # 3. Universal In-Cell Subject Discovery
    # If timetable has no footer table or omitted some subjects, discover them from cells!
    def _is_known_token(tok: str) -> bool:
        utok = tok.upper()
        if utok in IGNORE_CELL_WORDS:
            return True
        for ds in detected_subjects:
            if ds["code"].upper() == utok or utok in (al.upper() for al in ds["aliases"]):
                return True
            # Also match if token is a substring/clipped version of a footer code (e.g. BOC40 -> BBOC407)
            if len(utok) >= 4 and (utok in ds["code"].upper() or ds["code"].upper().endswith(utok)):
                return True
        return False

    for s in all_slots:
        raw_cell = s.get("raw_cell", "")
        # Look for course codes
        codes = COURSE_CODE_REGEX.findall(raw_cell)
        for code in codes:
            ucode = normalize_course_code(code)
            if ucode and not _is_known_token(ucode):
                is_lab = "LAB" in raw_cell.upper()
                disp = f"{ucode} (LAB)" if is_lab and not ucode.endswith("LAB") else ucode
                detected_subjects.append(
                    {
                        "code": ucode,
                        "display_code": disp,
                        "is_lab": is_lab,
                        "name": ucode,
                        "faculty": "",
                        "aliases": _generate_subject_aliases(ucode, ""),
                        "slot_count": 0,
                        "slots": [],
                    }
                )

        # If no standard course code found in cell, check uppercase subject acronym or lab
        if not codes:
            lab_match = re.search(r"\b([A-Z0-9\s&]+LAB(?:ORATORY)?)\b", raw_cell, flags=re.IGNORECASE)
            if lab_match:
                lname = lab_match.group(1).strip().upper()
                if not _is_known_token(lname):
                    detected_subjects.append(
                        {
                            "code": lname,
                            "display_code": lname,
                            "is_lab": True,
                            "name": lname,
                            "faculty": "",
                            "aliases": [lname],
                            "slot_count": 0,
                            "slots": [],
                        }
                    )
            else:
                acronyms = ACRONYM_REGEX.findall(raw_cell)
                for a in acronyms:
                    ua = a.strip().upper()
                    if len(ua) >= 2 and not ua.isdigit() and not _is_known_token(ua):
                        detected_subjects.append(
                            {
                                "code": ua,
                                "display_code": ua,
                                "is_lab": False,
                                "name": ua,
                                "faculty": "",
                                "aliases": [ua],
                                "slot_count": 0,
                                "slots": [],
                            }
                        )

    def _alias_matches(aliases_upper: List[str], cell_up: str) -> bool:
        for a in aliases_upper:
            if not a:
                continue
            if re.search(r"\b" + re.escape(a) + r"\b", cell_up):
                return True
            # Only allow non-word-boundary substring match for long course codes/multi-word phrases
            if len(a) >= 6 and a in cell_up:
                return True
        return False

    # 4. Tag every slot with matched subjects
    for s in all_slots:
        raw_upper = s["raw_cell"].upper()
        matched = [
            ds for ds in detected_subjects if _alias_matches([a.upper() for a in ds["aliases"]], raw_upper)
        ]

        primary = matched[0] if matched else None
        s["subject_code"] = primary["code"] if primary else ""
        s["subject_name"] = primary["name"] if primary else ""
        s["faculty_name"] = primary["faculty"] if primary else ""
        s["all_matched_codes"] = [m["code"] for m in matched]

    # 5. Populate specific slots for each detected subject
    for ds in detected_subjects:
        aliases_upper = [a.upper() for a in ds["aliases"]]
        subj_slots = []
        for s in all_slots:
            cell_up = s["raw_cell"].upper()
            matches_alias = _alias_matches(aliases_upper, cell_up)

            if matches_alias:
                cell_is_lab = "LAB" in cell_up
                if ds.get("is_lab"):
                    if cell_is_lab:
                        subj_slots.append(s)
                else:
                    has_sister_lab = any(
                        other != ds and other["code"] == ds["code"] and other.get("is_lab")
                        for other in detected_subjects
                    )
                    if cell_is_lab:
                        # A theory subject only matches a LAB cell if its exact code is explicitly present
                        # and there is no sister lab entry with the same code
                        code_up = ds["code"].upper()
                        clipped_up = code_up[1:] if len(code_up) >= 5 else code_up
                        if not has_sister_lab and (code_up in cell_up or clipped_up in cell_up):
                            subj_slots.append(s)
                    else:
                        subj_slots.append(s)

        ds["slot_count"] = len(subj_slots)
        ds["slots"] = subj_slots

    # 6. Apply subject filter
    filter_matched = True
    matched_slots: List[Dict[str, Any]] = []

    if subject_filter and subject_filter.strip():
        clean_target = subject_filter.strip().upper()
        matching_subj = next(
            (
                ds
                for ds in detected_subjects
                if ds["code"].upper() == clean_target
                or ds.get("display_code", "").upper() == clean_target
                or any(a.upper() == clean_target for a in ds["aliases"])
                or clean_target in ds["name"].upper()
            ),
            None,
        )
        if matching_subj and matching_subj.get("slots"):
            matched_slots = matching_subj["slots"]
        else:
            target_aliases = get_subject_aliases(subject_filter, raw_text)
            for s in all_slots:
                cell_up = s["raw_cell"].upper()
                if any(a in cell_up for a in target_aliases):
                    matched_slots.append(s)

        if not matched_slots:
            filter_matched = False
            matched_slots = all_slots
    else:
        matched_slots = all_slots

    return {
        "status": "ok",
        "slots": matched_slots,
        "all_slots": all_slots,
        "detected_subjects": detected_subjects,
        "total_extracted": len(matched_slots),
        "filter_matched": filter_matched,
        "subject_filter": subject_filter or "",
        "raw_text": raw_text,
    }


def parse_timetable_text(
    raw_text: str,
    *,
    subject_filter: Optional[str] = None,
    term_start: Optional[date] = None,
    term_end: Optional[date] = None,
) -> Dict[str, Any]:
    """Parse raw OCR or PDF timetable text into structured timetable slots across any layout."""
    lines = [clean_ocr_typos(line.strip()) for line in raw_text.splitlines() if line.strip()]
    slots: List[Dict[str, Any]] = []

    clean_filter = subject_filter.strip().upper() if subject_filter and subject_filter.strip() else None
    aliases = get_subject_aliases(subject_filter, raw_text) if subject_filter else []
    eff_from_str = term_start.isoformat() if term_start else ""
    eff_to_str = term_end.isoformat() if term_end else ""

    # Strategy 1A: Times in Header, Days in Rows (Standard Grid)
    time_headers: List[Tuple[time, time, str]] = []
    header_line_idx = -1
    for idx, line in enumerate(lines[:10]):
        extracted = extract_time_ranges_from_line(line)
        if len(extracted) >= 2:
            time_headers = extracted
            header_line_idx = idx
            break

    if time_headers:
        for idx in range(header_line_idx + 1, len(lines)):
            line = lines[idx]
            day_num = match_weekday(line)
            if day_num is None:
                continue

            delimiters = ["\t", "|", "  "]
            cells = []
            for d in delimiters:
                if d in line:
                    cells = [c.strip() for c in line.split(d) if c.strip()]
                    break
            if not cells:
                cells = line.split()

            content_cells = [c for c in cells if match_weekday(c) is None]

            for slot_idx, (st, et, time_str) in enumerate(time_headers):
                cell_text = content_cells[slot_idx] if slot_idx < len(content_cells) else ""
                if clean_filter:
                    if not any(a in cell_text.upper() for a in aliases):
                        continue
                elif not cell_text or any(
                    ign in cell_text.upper() for ign in ["LUNCH", "BREAK", "TEA", "RECESS"]
                ):
                    continue

                slots.append(
                    {
                        "weekday": WEEKDAY_NAMES[day_num],
                        "period": str(slot_idx + 1),
                        "start_time": st.strftime("%H:%M"),
                        "end_time": et.strftime("%H:%M"),
                        "effective_from": eff_from_str,
                        "effective_to": eff_to_str,
                        "raw_cell": cell_text or f"Slot {slot_idx + 1}",
                    }
                )

    # Strategy 1B: Days in Header, Times/Periods in Rows (Inverted Grid)
    if not slots:
        day_headers: List[Tuple[int, str]] = []
        header_row_idx = -1
        for idx, line in enumerate(lines[:6]):
            tokens = [t.strip() for t in (line.split("\t") if "\t" in line else line.split("|") if "|" in line else line.split()) if t.strip()]
            detected_day_cols = []
            for c_idx, token in enumerate(tokens):
                d_num = match_weekday(token)
                if d_num is not None:
                    detected_day_cols.append((c_idx, WEEKDAY_NAMES[d_num]))
            if len(detected_day_cols) >= 3:
                header_row_idx = idx
                day_headers = detected_day_cols
                break

        if day_headers:
            period_counter = 1
            for idx in range(header_row_idx + 1, len(lines)):
                line = lines[idx]
                tokens = [t.strip() for t in (line.split("\t") if "\t" in line else line.split("|") if "|" in line else line.split()) if t.strip()]
                time_ranges = extract_time_ranges_from_line(line)
                st = time_ranges[0][0].strftime("%H:%M") if time_ranges else f"{8 + period_counter:02d}:00"
                et = time_ranges[0][1].strftime("%H:%M") if time_ranges else f"{9 + period_counter:02d}:00"

                p_match = PERIOD_REGEX.search(line)
                p_val = p_match.group(1) if p_match else str(period_counter)

                for col_idx, d_name in day_headers:
                    if col_idx < len(tokens):
                        cell_val = tokens[col_idx]
                        if cell_val and match_weekday(cell_val) is None and not any(ign in cell_val.upper() for ign in ["LUNCH", "BREAK", "TEA", "RECESS", "FREE"]):
                            if clean_filter and not any(a in cell_val.upper() for a in aliases):
                                continue
                            slots.append(
                                {
                                    "weekday": d_name,
                                    "period": p_val,
                                    "start_time": st,
                                    "end_time": et,
                                    "effective_from": eff_from_str,
                                    "effective_to": eff_to_str,
                                    "raw_cell": cell_val,
                                }
                            )
                period_counter += 1

    # Strategy 2: Line-by-Line / Tabular extraction
    if not slots:
        for line_num, line in enumerate(lines, 1):
            day_num = match_weekday(line)
            time_ranges = extract_time_ranges_from_line(line)
            period_match = PERIOD_REGEX.search(line)
            period_val = period_match.group(1) if period_match else "1"

            if day_num is not None and time_ranges:
                st, et, _ = time_ranges[0]
                if clean_filter and not any(a in line.upper() for a in aliases):
                    continue
                slots.append(
                    {
                        "weekday": WEEKDAY_NAMES[day_num],
                        "period": period_val,
                        "start_time": st.strftime("%H:%M"),
                        "end_time": et.strftime("%H:%M"),
                        "effective_from": eff_from_str,
                        "effective_to": eff_to_str,
                        "raw_cell": line,
                    }
                )
            elif "\t" in line or "," in line:
                parts = [
                    p.strip()
                    for p in (line.split("\t") if "\t" in line else line.split(","))
                    if p.strip()
                ]
                if len(parts) >= 4:
                    row_day = match_weekday(parts[0])
                    if row_day is not None:
                        try:
                            st_match = extract_time_ranges_from_line(f"{parts[2]} - {parts[3]}")
                            if st_match:
                                st, et, _ = st_match[0]
                                slots.append(
                                    {
                                        "weekday": WEEKDAY_NAMES[row_day],
                                        "period": parts[1],
                                        "start_time": st.strftime("%H:%M"),
                                        "end_time": et.strftime("%H:%M"),
                                        "effective_from": eff_from_str,
                                        "effective_to": eff_to_str,
                                        "raw_cell": " ".join(parts[4:]) if len(parts) > 4 else parts[1],
                                    }
                                )
                        except Exception:
                            pass

    # Deduplicate slots by (weekday, period, start_time)
    seen_keys = set()
    unique_slots = []
    for s in slots:
        k = (s["weekday"], s["period"], s["start_time"])
        if k not in seen_keys:
            seen_keys.add(k)
            unique_slots.append(s)

    day_order = {name: i for i, name in enumerate(WEEKDAY_NAMES)}
    unique_slots.sort(key=lambda s: (day_order.get(s["weekday"], 9), s["start_time"]))

    # Synthesize detected subjects from parsed slots
    detected_subjects: List[Dict[str, Any]] = []
    found_codes = set()
    for s in unique_slots:
        cell_text = s.get("raw_cell", "")
        codes = COURSE_CODE_REGEX.findall(cell_text)
        for code in codes:
            ucode = code.upper()
            if ucode not in IGNORE_CELL_WORDS and ucode not in found_codes:
                found_codes.add(ucode)
                is_lab = "LAB" in cell_text.upper()
                detected_subjects.append(
                    {
                        "code": ucode,
                        "display_code": f"{ucode} (LAB)" if is_lab and not ucode.endswith("LAB") else ucode,
                        "is_lab": is_lab,
                        "name": ucode,
                        "faculty": "",
                        "aliases": [ucode],
                        "slot_count": 0,
                        "slots": [],
                    }
                )

    for ds in detected_subjects:
        ds_slots = [s for s in unique_slots if ds["code"].upper() in s["raw_cell"].upper()]
        ds["slot_count"] = len(ds_slots)
        ds["slots"] = ds_slots

    return {
        "status": "ok",
        "slots": unique_slots,
        "all_slots": unique_slots,
        "detected_subjects": detected_subjects,
        "total_extracted": len(unique_slots),
        "raw_text": raw_text,
    }
