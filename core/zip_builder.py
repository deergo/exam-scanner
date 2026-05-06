import io
import zipfile
from pathlib import Path
from typing import List, Dict

import fitz  # PyMuPDF
import pandas as pd
from openpyxl import Workbook
from openpyxl.styles import Font, PatternFill, Alignment, Border, Side
from openpyxl.utils import get_column_letter


def _extract_page_range(pdf_path: str, start_page: int, end_page: int) -> bytes:
    """
    Copy a page range from *pdf_path* and return the new PDF as bytes.

    Both *start_page* and *end_page* are 0-indexed and inclusive.
    """
    src = fitz.open(pdf_path)
    dst = fitz.open()
    dst.insert_pdf(src, from_page=start_page, to_page=end_page)
    data = dst.tobytes()
    dst.close()
    src.close()
    return data


def _extract_page_list(pdf_path: str, page_numbers: list) -> bytes:
    """
    Build a PDF from an arbitrary (possibly non-contiguous) list of 0-indexed
    page numbers.  Pages are appended in the order given.
    """
    src = fitz.open(pdf_path)
    dst = fitz.open()
    for p in page_numbers:
        if 0 <= p < len(src):
            dst.insert_pdf(src, from_page=p, to_page=p)
    data = dst.tobytes()
    dst.close()
    src.close()
    return data


def _build_xlsx(matches: List[Dict]) -> bytes:
    """
    Build the index workbook with clickable name hyperlinks.

    The xlsx lives at the root of the ZIP; PDFs are in student_pdfs/ or
    review_needed/, so relative paths work once the ZIP is extracted.
    """
    wb = Workbook()
    ws = wb.active
    ws.title = 'Index'

    # ── Styles ────────────────────────────────────────────────────────────
    header_font   = Font(name='Calibri', bold=True, size=11, color='FFFFFF')
    header_fill   = PatternFill('solid', fgColor='1F4E79')
    header_align  = Alignment(horizontal='center', vertical='center', wrap_text=True)
    thin_border   = Border(
        bottom=Side(style='thin', color='BFBFBF'),
        right=Side(style='thin',  color='BFBFBF'),
    )
    link_font     = Font(name='Calibri', size=11, color='0563C1', underline='single')
    normal_font   = Font(name='Calibri', size=11)
    alt_fill      = PatternFill('solid', fgColor='EBF3FB')
    review_fill   = PatternFill('solid', fgColor='FFF2CC')
    mismatch_fill = PatternFill('solid', fgColor='FCE4D6')

    # ── Headers ───────────────────────────────────────────────────────────
    COLS = [
        ('#',             8),
        ('Name ↗',       28),
        ('Forename',     16),
        ('Surname',      16),
        ('Candidate #',  14),
        ('Form',          8),
        ('Filename',     30),
        ('Pages',        10),
        ('Confidence',   12),
        ('Status',       24),
    ]
    for col_idx, (header, width) in enumerate(COLS, 1):
        cell = ws.cell(row=1, column=col_idx, value=header)
        cell.font   = header_font
        cell.fill   = header_fill
        cell.alignment = header_align
        cell.border = thin_border
        ws.column_dimensions[get_column_letter(col_idx)].width = width

    ws.row_dimensions[1].height = 22
    ws.freeze_panes = 'A2'

    # ── Data rows ─────────────────────────────────────────────────────────
    for row_idx, m in enumerate(matches, 2):
        in_review   = m.get('review_folder', False)
        cs_mismatch = m.get('cs_mismatch', False)
        status      = m.get('status', '')
        filename    = m.get('output_filename', '')

        # Relative path from xlsx root to the PDF
        if in_review:
            pdf_rel = f'review_needed/{filename}'
        else:
            pdf_rel = f'student_pdfs/{filename}'

        forename    = m.get('matched_forename', '')
        surname     = m.get('matched_surname', '')
        full_name   = m.get('full_name', '') or f'{forename} {surname}'.strip()
        si          = m.get('student_index', '')
        num_label   = (si + 1) if isinstance(si, int) else si
        start       = (m.get('start_page') or 0) + 1
        end         = (m.get('end_page')   or 0) + 1
        conf        = m.get('match_confidence', '')
        conf_str    = f'{conf:.0f}%' if isinstance(conf, (int, float)) else str(conf)

        row_data = [
            num_label,
            full_name,
            forename,
            surname,
            m.get('candidate_number', ''),
            m.get('form', ''),
            filename,
            f'p{start}–p{end}',
            conf_str,
            status,
        ]

        # Row background
        if cs_mismatch or status == 'REVIEW_COVERSHEET_MISMATCH':
            row_fill = mismatch_fill
        elif in_review:
            row_fill = review_fill
        elif row_idx % 2 == 0:
            row_fill = alt_fill
        else:
            row_fill = None

        for col_idx, value in enumerate(row_data, 1):
            cell = ws.cell(row=row_idx, column=col_idx, value=value)
            cell.font   = normal_font
            cell.border = thin_border
            if row_fill:
                cell.fill = row_fill

            # Name column → hyperlink
            if col_idx == 2 and filename:
                cell.hyperlink = pdf_rel
                cell.font = link_font

    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()


def build_zip(
    pdf_path: str,
    scripts: List[Dict],   # not used directly; info comes from matches
    matches: List[Dict],
    output_dir: str,
) -> str:
    """
    Build ``scanned_exam_output.zip`` and write it to *output_dir*.

    ZIP layout::

        scanned_exam_output.zip
        ├── student_pdfs/
        │   └── <filename>.pdf          # all matched PDFs
        ├── index.csv
        ├── index.xlsx
        └── review_needed/
            └── <filename>.pdf          # unknown + flagged PDFs

    Returns the absolute path to the created ZIP file.
    """
    output_path = Path(output_dir) / 'scanned_exam_output.zip'

    # ── Build index ──────────────────────────────────────────────────────
    index_rows = []
    for m in matches:
        index_rows.append({
            'student_index': m.get('student_index', ''),
            'detected_name': m.get('detected_name', ''),
            'matched_forename': m.get('matched_forename', ''),
            'matched_surname': m.get('matched_surname', ''),
            'full_name': m.get('full_name', ''),
            'candidate_number': m.get('candidate_number', ''),
            'school_code': m.get('school_code', ''),
            'uci': m.get('uci', ''),
            'form': m.get('form', ''),
            'year_group': m.get('year_group', ''),
            'output_filename': m.get('output_filename', ''),
            'start_page': (m.get('start_page') or 0) + 1,  # 1-indexed for users
            'end_page':   (m.get('end_page')   or 0) + 1,  # 1-indexed for users
            'match_method': m.get('match_method', ''),
            'match_confidence': m.get('match_confidence', ''),
            'status': m.get('status', ''),
        })

    df = pd.DataFrame(index_rows)
    csv_bytes = df.to_csv(index=False).encode('utf-8-sig')

    xlsx_bytes = _build_xlsx(matches)

    # ── Assemble ZIP ─────────────────────────────────────────────────────
    with zipfile.ZipFile(str(output_path), 'w', zipfile.ZIP_DEFLATED) as zf:
        zf.writestr('index.csv', csv_bytes)
        zf.writestr('index.xlsx', xlsx_bytes)

        for m in matches:
            start = m.get('start_page', 0) or 0
            end = m.get('end_page', 0) or 0
            page_list = m.get('page_numbers')
            filename = m.get('output_filename', 'UNKNOWN.pdf')
            in_review = m.get('review_folder', False)

            try:
                if page_list:
                    pdf_bytes = _extract_page_list(pdf_path, page_list)
                else:
                    pdf_bytes = _extract_page_range(pdf_path, start, end)
            except Exception:
                pdf_bytes = b''

            if in_review:
                # Unknown / flagged files go to review_needed/
                zf.writestr(f'review_needed/{filename}', pdf_bytes)

            # Every matched file (including flagged ones) goes into student_pdfs/
            status = m.get('status', '')
            if status not in ('REVIEW_REQUIRED', 'UNMATCHED',
                              'NO_CANDIDATE_FILE', 'UNMATCHED_NO_CANDIDATE_ROW'):
                zf.writestr(f'student_pdfs/{filename}', pdf_bytes)
            elif not in_review:
                # Fully unmatched that somehow missed review_folder flag
                zf.writestr(f'review_needed/{filename}', pdf_bytes)

    return str(output_path)
