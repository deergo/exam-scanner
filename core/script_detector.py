import re
from typing import List, Dict, Tuple

# Each entry is (pattern, weight).
# weight 2 = strong indicator of a cover / header page
# weight 1 = weaker indicator
_KEYWORD_RULES = [
    (re.compile(r'\bcandidate\s+(name|number|no\.?)\s*:', re.IGNORECASE), 2),
    (re.compile(r'\bstudent\s+name\s*:', re.IGNORECASE), 2),
    (re.compile(r'\bcentre\s+(number|no\.?|#)\s*:', re.IGNORECASE), 2),
    (re.compile(r'\bschool\s+code\s*:', re.IGNORECASE), 2),
    (re.compile(r'\bforename\s*:', re.IGNORECASE), 2),
    (re.compile(r'\bsurname\s*:', re.IGNORECASE), 2),
    (re.compile(r'(?<!\w)name\s*:', re.IGNORECASE), 2),
    (re.compile(r'\bscore\s*:', re.IGNORECASE), 1),
    (re.compile(r'\bmark\s*:', re.IGNORECASE), 1),
    (re.compile(r'\btotal\s*:', re.IGNORECASE), 1),
]

_START_THRESHOLD = 2  # minimum cumulative weight to declare a start page


def is_start_page(ocr_text: str) -> bool:
    """Return True if the page looks like the start of a new student script."""
    if not ocr_text:
        return False
    score = 0
    for pattern, weight in _KEYWORD_RULES:
        if pattern.search(ocr_text):
            score += weight
        if score >= _START_THRESHOLD:
            return True
    return False


def detect_student_scripts(pages: List[Dict]) -> List[Dict]:
    """
    Keyword-based fallback: group pages into student scripts.

    Used when no candidate file is provided or when order matching is selected.

    Args:
        pages: list of dicts with keys ``page_number`` and ``ocr_text``.

    Returns:
        list of script dicts, or empty list if no start pages detected.
    """
    if not pages:
        return []

    start_flags = [is_start_page(p['ocr_text']) for p in pages]

    if not any(start_flags):
        return []

    # Force page 0 to be a start page so nothing is orphaned before the first
    # detected cover.
    if not start_flags[0]:
        start_flags[0] = True

    scripts: List[Dict] = []
    student_index = 0

    for i, (page, is_start) in enumerate(zip(pages, start_flags)):
        if is_start:
            # Close the previous script if there is one
            if scripts:
                scripts[-1]['end_page'] = i - 1
                scripts[-1]['page_numbers'] = list(
                    range(scripts[-1]['start_page'], i)
                )

            scripts.append({
                'student_index': student_index,
                'start_page': i,
                'end_page': None,
                'page_numbers': [],
                'ocr_text': page['ocr_text'],
                'detected_name': None,
            })
            student_index += 1

    # Close the final script
    if scripts:
        last = scripts[-1]
        last['end_page'] = len(pages) - 1
        last['page_numbers'] = list(range(last['start_page'], len(pages)))

    return scripts


# ── Primary detection method: candidate-name-change ──────────────────────────

def detect_scripts_from_assignments(
    assignments: List[Dict],
) -> Tuple[List[Dict], List[str]]:
    """
    Detect student script boundaries by tracking when the assigned candidate
    changes across consecutive pages.

    Rules
    -----
    * A page whose ``candidate_idx`` is not None AND differs from the current
      script's candidate starts a new script.
    * Pages with ``candidate_idx = None`` are treated as continuation pages
      belonging to the current (previous) student.
    * If the very first page has no assignment, we look forward until we find
      one, and warn that the leading pages are unaccounted for.

    Args:
        assignments: output of ``assign_pages_to_candidates()`` —
                     list of ``{page_number, candidate_idx, confidence,
                                detected_name, has_name_field, header_text}``.

    Returns:
        (scripts, warnings)

        Each script dict::

            {
                'student_index':          int,
                'start_page':             int,   # 0-based
                'end_page':               int,   # 0-based, inclusive
                'page_numbers':           list,
                'ocr_text':               str,   # header text of start page
                'detected_name':          str | None,
                'assigned_candidate_idx': int,
                'assignment_confidence':  float,
            }
    """
    warnings_out: List[str] = []

    if not assignments:
        return [], ['No page assignments to process.']

    # Find the first page with a confirmed candidate assignment
    first_assigned = next(
        (i for i, a in enumerate(assignments) if a['candidate_idx'] is not None),
        None,
    )

    if first_assigned is None:
        return [], [
            'No candidate names were detected in any page header. '
            'Check the name region setting and ensure a candidate CSV is uploaded.'
        ]

    if first_assigned > 0:
        warnings_out.append(
            f'Pages 1–{first_assigned} had no detectable student name '
            f'and have been attributed to the first detected student.'
        )

    scripts: List[Dict] = []
    current_cand: int = assignments[first_assigned]['candidate_idx']
    script_start: int = 0   # include any leading un-assigned pages in first script

    scripts.append({
        'student_index':          0,
        'start_page':             script_start,
        'end_page':               None,
        'page_numbers':           [],
        'ocr_text':               assignments[first_assigned].get('header_text', ''),
        'detected_name':          assignments[first_assigned].get('detected_name'),
        'assigned_candidate_idx': current_cand,
        'assignment_confidence':  assignments[first_assigned].get('confidence', 0.0),
    })

    for i in range(first_assigned + 1, len(assignments)):
        asgn = assignments[i]
        new_cand = asgn['candidate_idx']

        # A new student starts only when a different candidate is identified
        if new_cand is not None and new_cand != current_cand:
            # Close current script
            scripts[-1]['end_page'] = i - 1
            scripts[-1]['page_numbers'] = list(
                range(scripts[-1]['start_page'], i)
            )

            # Start new script
            current_cand = new_cand
            scripts.append({
                'student_index':          len(scripts),
                'start_page':             i,
                'end_page':               None,
                'page_numbers':           [],
                'ocr_text':               asgn.get('header_text', ''),
                'detected_name':          asgn.get('detected_name'),
                'assigned_candidate_idx': new_cand,
                'assignment_confidence':  asgn.get('confidence', 0.0),
            })
        # else: None assignment or same candidate → continuation page

    # Close the final script
    if scripts:
        last = scripts[-1]
        last['end_page'] = len(assignments) - 1
        last['page_numbers'] = list(range(last['start_page'], len(assignments)))

    return scripts, warnings_out

