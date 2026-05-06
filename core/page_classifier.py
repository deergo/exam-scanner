"""
page_classifier.py

Per-page candidate assignment.

For each page we:
  1. Extract a detected name from the header OCR text (looking for
     "Name: ..." or similar patterns).
  2. Fuzzy-match that name (and the raw header text) against every
     candidate in the loaded candidate list.
  3. Only accept a match when:
     - Confidence ≥ STRONG_THRESHOLD (90), OR
     - Confidence ≥ WEAK_THRESHOLD (75) AND the page contains an
       explicit "Name:" field label.
  4. Pages that don't meet these criteria are left unassigned (None)
     so they are treated as continuations of the previous student.

This ensures only names from the candidate CSV are ever recognised.
"""
import re
from typing import List, Dict, Optional, Tuple

from rapidfuzz import fuzz

from core.candidate_loader import normalise_name

# ── Thresholds ──────────────────────────────────────────────────────────────
STRONG_THRESHOLD = 85   # ≥ this → accept without requiring a name-field label
WEAK_THRESHOLD   = 65   # ≥ this AND page has "Name:" label → accept

# ── Name extraction patterns ─────────────────────────────────────────────────
# Ordered by reliability; first match wins.
_NAME_PATTERNS = [
    # "Candidate Name: John Smith" / "Student Name: ..."  (colon optional)
    re.compile(
        r'(?:candidate|student)\s+name\s*[:\-]?\s*([A-Za-z][A-Za-z \-\'\.]{1,50})',
        re.IGNORECASE,
    ),
    # "Name: John Smith" — most common on exam cover pages
    re.compile(
        r'(?<!\w)name\s*[:\-]\s*([A-Za-z][A-Za-z \-\'\.]{1,50})',
        re.IGNORECASE,
    ),
    # "Name John Smith" — colon/dash missed by OCR (very common with handwriting)
    re.compile(
        r'(?<!\w)na[mn]e\s+([A-Za-z][A-Za-z \-\'\.]{2,50})',
        re.IGNORECASE,
    ),
    # "John Smith  Form: 11D"  — name followed by Form label
    re.compile(
        r'^([A-Za-z][A-Za-z \-\'\.]{2,40}?)\s{2,}form\s*[:\-]',
        re.IGNORECASE | re.MULTILINE,
    ),
    # "John Smith Form 11D" — colon missed after Form label
    re.compile(
        r'^([A-Za-z][A-Za-z \-\'\.]{2,40}?)\s+form\s+\d',
        re.IGNORECASE | re.MULTILINE,
    ),
]

_HAS_NAME_FIELD_RE = re.compile(
    r'(?:candidate\s+|student\s+)?name\s*[:\-]', re.IGNORECASE
)
_GARBAGE_RE = re.compile(r'[^A-Za-z\s\-\'\.]')


def _extract_name_from_header(text: str) -> Optional[str]:
    """
    Try to extract a student name string from page header OCR text.
    Returns cleaned name or None.
    """
    if not text:
        return None

    for pattern in _NAME_PATTERNS:
        m = pattern.search(text)
        if not m:
            continue
        name = _GARBAGE_RE.sub('', m.group(1)).strip()
        if len(name.replace(' ', '')) >= 2:
            return name

    return None


def _score_against_candidate(
    norm_name: str,
    norm_header: str,
    cand_fn: str,
    cand_rn: str,
) -> float:
    """Return the best fuzzy score between the detected text and one candidate."""
    scores: List[float] = []

    # Strip hyphens for a secondary comparison (OCR often drops them)
    norm_name_nohyphen = norm_name.replace('-', ' ').replace('  ', ' ') if norm_name else ''

    if norm_name:
        for cand in (cand_fn, cand_rn):
            if not cand:
                continue
            cand_nohyphen = cand.replace('-', ' ').replace('  ', ' ')
            scores.append(fuzz.token_set_ratio(norm_name, cand))
            scores.append(fuzz.token_sort_ratio(norm_name, cand))
            if norm_name_nohyphen != norm_name:
                scores.append(fuzz.token_set_ratio(norm_name_nohyphen, cand_nohyphen))

    # Also search for the candidate name embedded in the raw header text
    if norm_header:
        for cand in (cand_fn, cand_rn):
            if cand and len(cand) > 3:
                scores.append(fuzz.partial_ratio(cand, norm_header))
                # Try without hyphens too
                cand_nohyphen = cand.replace('-', ' ')
                if cand_nohyphen != cand:
                    scores.append(fuzz.partial_ratio(cand_nohyphen, norm_header))

    return max(scores) if scores else 0.0


def _best_candidate(
    detected_name: Optional[str],
    header_text: str,
    candidates: List[Dict],
) -> Tuple[Optional[int], float]:
    """Return (candidate_index, confidence) for the best-matching candidate."""
    if not candidates:
        return None, 0.0

    norm_name   = normalise_name(detected_name) if detected_name else ''
    norm_header = normalise_name(header_text)   if header_text   else ''

    best_idx:   Optional[int] = None
    best_score: float         = 0.0

    for i, cand in enumerate(candidates):
        score = _score_against_candidate(
            norm_name, norm_header,
            cand.get('full_name_norm', ''),
            cand.get('reversed_name_norm', ''),
        )
        if score > best_score:
            best_score = score
            best_idx   = i

    return best_idx, best_score


def assign_pages_to_candidates(
    header_pages: List[Dict],
    candidates:   List[Dict],
) -> List[Dict]:
    """
    Assign each page to a candidate (or None if no confident match).

    Args:
        header_pages: output of ``process_pdf_headers()`` —
                      list of ``{page_number, header_text, is_scanned}``.
        candidates:   list of candidate dicts from ``load_candidates()``.

    Returns:
        List of dicts (one per page)::

            {
                'page_number':    int,
                'candidate_idx':  int | None,
                'confidence':     float,
                'detected_name':  str | None,
                'has_name_field': bool,
            }
    """
    assignments: List[Dict] = []

    for page in header_pages:
        header_text = page.get('header_text', '')
        page_num    = page['page_number']

        detected_name  = _extract_name_from_header(header_text)
        has_name_field = bool(_HAS_NAME_FIELD_RE.search(header_text))

        if candidates:
            cand_idx, confidence = _best_candidate(
                detected_name, header_text, candidates
            )
        else:
            cand_idx, confidence = None, 0.0

        # Decide whether to commit this assignment
        if cand_idx is not None:
            if confidence >= STRONG_THRESHOLD:
                assignment = cand_idx
            elif confidence >= WEAK_THRESHOLD and has_name_field:
                assignment = cand_idx          # weaker match but explicit label
            else:
                assignment = None              # below threshold → unassigned
                cand_idx   = None
                confidence = 0.0
        else:
            assignment = None

        assignments.append({
            'page_number':    page_num,
            'candidate_idx':  assignment,
            'confidence':     round(confidence, 1),
            'detected_name':  detected_name,
            'has_name_field': has_name_field,
            'header_text':    header_text,
        })

    return assignments
