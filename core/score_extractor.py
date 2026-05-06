import re
from typing import Dict

# Patterns tried in order; first match wins.
# Groups: (score, max_score_or_None)
_PATTERNS = [
    # "Score: 23/50", "Mark: 23/50", "Total: 23/50"
    re.compile(
        r'(?:score|mark|total)\s*[:\-]\s*(\d+)\s*/\s*(\d+)',
        re.IGNORECASE,
    ),
    # "Score: 23", "Mark: 23", "Total: 23"
    re.compile(
        r'(?:score|mark|total)\s*[:\-]\s*(\d+)',
        re.IGNORECASE,
    ),
    # Standalone "23 / 50" — only accept numbers that look like scores (≤ 3 digits)
    re.compile(r'\b(\d{1,3})\s*/\s*(\d{1,3})\b'),
]


def extract_score(ocr_text: str) -> Dict:
    """
    Extract score information from OCR text.

    Returns a dict with keys:
        score, max_score, raw_score_text, score_status
    """
    empty: Dict = {
        'score': '',
        'max_score': '',
        'raw_score_text': '',
        'score_status': 'score not detected',
    }

    if not ocr_text:
        return empty

    for pattern in _PATTERNS:
        match = pattern.search(ocr_text)
        if not match:
            continue

        groups = match.groups()
        score_val = groups[0]
        max_val = groups[1] if len(groups) >= 2 and groups[1] else ''

        # Sanity-check: score should not exceed max_score
        if max_val:
            try:
                if int(score_val) > int(max_val):
                    continue
            except ValueError:
                pass

        return {
            'score': score_val,
            'max_score': max_val,
            'raw_score_text': match.group(0).strip(),
            'score_status': 'detected',
        }

    return empty
