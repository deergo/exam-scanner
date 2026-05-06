import re
from typing import List, Dict, Optional, Tuple

from rapidfuzz import fuzz

STRONG_THRESHOLD = 90   # ≥ this → confirmed name match
REVIEW_THRESHOLD = 80   # ≥ this → possible match, flag for review
# below REVIEW_THRESHOLD → low-confidence / order fallback


def _normalise(text: str) -> str:
    if not isinstance(text, str):
        return ''
    text = text.lower()
    text = re.sub(r'[^a-z0-9\s]', '', text)
    return re.sub(r'\s+', ' ', text).strip()


def _best_name_match(
    ocr_name: str,
    ocr_full_text: str,
    candidates: List[Dict],
    used_indices: set,
) -> Tuple[Optional[int], float]:
    """
    Find the best matching candidate for a given script.

    Compares:
    - extracted name (if any) against candidate full_name / reversed_name
    - full OCR text of the first page against candidate full_name / reversed_name
      using partial_ratio (catches names embedded in running text)

    Returns (candidate_index, confidence_score).
    """
    norm_name = _normalise(ocr_name) if ocr_name else ''
    norm_text = _normalise(ocr_full_text) if ocr_full_text else ''

    best_idx: Optional[int] = None
    best_score = 0.0

    for i, cand in enumerate(candidates):
        if i in used_indices:
            continue

        fn = cand.get('full_name_norm', '')
        rn = cand.get('reversed_name_norm', '')

        scores = []

        if norm_name and fn:
            scores.append(fuzz.token_set_ratio(norm_name, fn))
        if norm_name and rn:
            scores.append(fuzz.token_set_ratio(norm_name, rn))
        if norm_text and fn:
            scores.append(fuzz.partial_ratio(fn, norm_text))
        if norm_text and rn:
            scores.append(fuzz.partial_ratio(rn, norm_text))

        score = max(scores) if scores else 0.0

        if score > best_score:
            best_score = score
            best_idx = i

    return best_idx, best_score


def _next_unused(candidates: List[Dict], used_indices: set) -> Optional[int]:
    """Return the index of the first candidate not in used_indices."""
    for i in range(len(candidates)):
        if i not in used_indices:
            return i
    return None


def _apply_candidate(match: Dict, cand: Dict) -> None:
    match['matched_forename'] = cand.get('forename', '')
    match['matched_surname'] = cand.get('surname', '')
    match['full_name'] = cand.get('full_name', '')
    match['candidate_number'] = cand.get('candidate_number', '')
    match['school_code'] = cand.get('school_code', '')
    match['uci'] = cand.get('uci', '')
    match['form'] = cand.get('form', '')
    match['year_group'] = cand.get('year_group', '')


def _blank_match(script: Dict) -> Dict:
    return {
        'student_index': script['student_index'],
        'start_page': script['start_page'],
        'end_page': script['end_page'],
        'page_numbers': script.get('page_numbers', []),
        'detected_name': script.get('detected_name') or '',
        'matched_forename': '',
        'matched_surname': '',
        'full_name': '',
        'candidate_number': '',
        'school_code': '',
        'uci': '',
        'form': '',
        'year_group': '',
        'output_filename': '',
        'match_method': 'unmatched',
        'match_confidence': 0.0,
        'status': 'REVIEW_REQUIRED',
    }


def match_scripts_to_candidates(
    scripts: List[Dict],
    candidates: List[Dict],
    mode: str,
) -> List[Dict]:
    """
    Match each script to a candidate record.

    Modes
    -----
    ``name``
        Name matching only.
    ``order``
        Sequential positional assignment.
    ``name_fallback_order``
        Name matching first; fall back to positional if confidence is low.

    Returns a list of match-result dicts (one per script).
    """
    matches: List[Dict] = []
    used: set = set()
    order_ptr = 0  # pointer for order-based assignment

    for script in scripts:
        ocr_name = script.get('detected_name') or ''
        ocr_text = script.get('ocr_text', '')

        match = _blank_match(script)

        if not candidates:
            match['status'] = 'NO_CANDIDATE_FILE'
            matches.append(match)
            continue

        # ── order mode ──────────────────────────────────────────────────
        if mode == 'order':
            idx = _next_unused(candidates, used)
            if idx is not None:
                _apply_candidate(match, candidates[idx])
                match['match_method'] = 'order'
                match['match_confidence'] = 100.0
                match['status'] = 'OK'
                used.add(idx)
            else:
                match['status'] = 'UNMATCHED_NO_CANDIDATE_ROW'
            matches.append(match)
            continue

        # ── name mode ───────────────────────────────────────────────────
        if mode == 'name':
            cand_idx, confidence = _best_name_match(ocr_name, ocr_text, candidates, used)
            _resolve_name(match, candidates, cand_idx, confidence, used)
            matches.append(match)
            continue

        # ── name_fallback_order (default) ───────────────────────────────
        cand_idx, confidence = _best_name_match(ocr_name, ocr_text, candidates, used)

        if cand_idx is not None and confidence >= STRONG_THRESHOLD:
            _apply_candidate(match, candidates[cand_idx])
            match['match_method'] = 'name'
            match['match_confidence'] = confidence
            match['status'] = 'OK'
            used.add(cand_idx)

        elif cand_idx is not None and confidence >= REVIEW_THRESHOLD:
            _apply_candidate(match, candidates[cand_idx])
            match['match_method'] = 'name_low_confidence'
            match['match_confidence'] = confidence
            match['status'] = 'REVIEW_LOW_CONFIDENCE'
            used.add(cand_idx)

        else:
            # Fallback: assign the next unused candidate by position
            fallback_idx = _next_unused(candidates, used)
            if fallback_idx is not None:
                _apply_candidate(match, candidates[fallback_idx])
                match['match_method'] = 'order_fallback'
                match['match_confidence'] = confidence
                match['status'] = 'ORDER_FALLBACK'
                used.add(fallback_idx)
            else:
                match['status'] = 'UNMATCHED'

        matches.append(match)

    return matches


def _resolve_name(
    match: Dict,
    candidates: List[Dict],
    cand_idx: Optional[int],
    confidence: float,
    used: set,
) -> None:
    if cand_idx is not None and confidence >= STRONG_THRESHOLD:
        _apply_candidate(match, candidates[cand_idx])
        match['match_method'] = 'name'
        match['match_confidence'] = confidence
        match['status'] = 'OK'
        used.add(cand_idx)
    elif cand_idx is not None and confidence >= REVIEW_THRESHOLD:
        _apply_candidate(match, candidates[cand_idx])
        match['match_method'] = 'name_low_confidence'
        match['match_confidence'] = confidence
        match['status'] = 'REVIEW_LOW_CONFIDENCE'
        used.add(cand_idx)
    else:
        match['match_method'] = 'name_no_match'
        match['match_confidence'] = confidence
        match['status'] = 'REVIEW_REQUIRED'
