"""Cross-platform OCR helpers for timetable and holiday image parsers."""

import os
import shutil
import subprocess
import tempfile
from typing import Any, Dict, List, Optional, Tuple


class ServerOcrUnavailableError(RuntimeError):
    """Raised when no server-side OCR engine (winocr or tesseract) is available."""


def run_tesseract_tsv(pil_img: Any) -> Optional[Tuple[str, List[Dict[str, Any]]]]:
    """Run tesseract CLI with TSV output if installed on the host.

    Returns ``(raw_text, words_data)`` or ``None`` if tesseract is not installed.
    """
    tesseract_bin = shutil.which("tesseract")
    if not tesseract_bin:
        return None

    tmp_path = None
    try:
        with tempfile.NamedTemporaryFile(suffix=".png", delete=False) as tmp:
            tmp_path = tmp.name
        pil_img.save(tmp_path, format="PNG")
        proc = subprocess.run(
            [tesseract_bin, tmp_path, "stdout", "--psm", "6", "tsv"],
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
        if proc.returncode != 0:
            return None

        words_data: List[Dict[str, Any]] = []
        lines_map: Dict[Tuple[str, str, str], List[str]] = {}
        for idx, row in enumerate(proc.stdout.splitlines()):
            if idx == 0:
                continue
            cols = row.split("\t")
            if len(cols) < 12:
                continue
            text = cols[11].strip()
            if not text:
                continue
            try:
                x = float(cols[6])
                y = float(cols[7])
                w = float(cols[8])
                h = float(cols[9])
            except ValueError:
                continue
            words_data.append({"text": text, "x": x, "y": y, "w": w, "h": h})
            line_key = (cols[2], cols[3], cols[4])
            lines_map.setdefault(line_key, []).append(text)

        raw_text = "\n".join(" ".join(tokens) for tokens in lines_map.values())
        return raw_text, words_data
    finally:
        if tmp_path and os.path.exists(tmp_path):
            try:
                os.remove(tmp_path)
            except OSError:
                pass
