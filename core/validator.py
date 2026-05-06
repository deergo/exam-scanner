from typing import List, Tuple

from core.filename_gen import validate_template, AVAILABLE_FIELDS

_ALLOWED_PDF_EXT = {'pdf'}
_ALLOWED_SPREADSHEET_EXT = {'csv', 'xlsx', 'xls'}
_VALID_MODES = {'name', 'order', 'name_fallback_order'}


def _extension(filename: str) -> str:
    if '.' not in filename:
        return ''
    return filename.rsplit('.', 1)[1].lower()


def validate_inputs(
    pdf_file,
    candidate_file,
    filename_template: str,
    matching_mode: str,
) -> Tuple[List[str], List[str]]:
    """
    Validate all user-supplied inputs before processing begins.

    Returns:
        (errors, warnings)
        Errors block processing; warnings are informational.
    """
    errors: List[str] = []
    warnings: List[str] = []

    # ── PDF ──────────────────────────────────────────────────────────────
    if not pdf_file or not getattr(pdf_file, 'filename', ''):
        errors.append('No PDF file uploaded. Please select a scanned exam PDF.')
        return errors, warnings

    pdf_ext = _extension(pdf_file.filename)
    if pdf_ext not in _ALLOWED_PDF_EXT:
        errors.append(
            f'Invalid file type ".{pdf_ext}". Please upload a PDF file.'
        )

    # ── Candidate spreadsheet ────────────────────────────────────────────
    if candidate_file and getattr(candidate_file, 'filename', ''):
        cand_ext = _extension(candidate_file.filename)
        if cand_ext not in _ALLOWED_SPREADSHEET_EXT:
            errors.append(
                f'Invalid candidate file type ".{cand_ext}". '
                'Please upload a CSV or Excel (.xlsx / .xls) file.'
            )

    # ── Matching mode ────────────────────────────────────────────────────
    if matching_mode not in _VALID_MODES:
        errors.append(f'Unknown matching mode: "{matching_mode}".')

    # ── Filename template ────────────────────────────────────────────────
    if filename_template:
        bad_fields = validate_template(filename_template)
        if bad_fields:
            errors.append(
                f'Filename template contains unknown fields: '
                f'{", ".join(bad_fields)}. '
                f'Available fields: {", ".join(sorted(AVAILABLE_FIELDS))}.'
            )

    return errors, warnings
