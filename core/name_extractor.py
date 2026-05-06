import re
from typing import Optional

# Ordered list of patterns; first match wins.
# Group 1 must capture the name value.
_FIELD_PATTERNS = [
    re.compile(
        r'(?:candidate\s+name|student\s+name)\s*[:\-]\s*'
        r'([A-Za-z][A-Za-z\s\-\'\.]{1,50})',
        re.IGNORECASE,
    ),
    re.compile(
        r'(?<!\w)name\s*[:\-]\s*([A-Za-z][A-Za-z\s\-\'\.]{1,50})',
        re.IGNORECASE,
    ),
    # "Forename: X  Surname: Y" — combine into a single name string
    re.compile(
        r'forename\s*[:\-]\s*([A-Za-z][A-Za-z\-\'\.]*)'
        r'(?:.*?surname\s*[:\-]\s*([A-Za-z][A-Za-z\-\'\.]*))?' ,
        re.IGNORECASE | re.DOTALL,
    ),
]

_GARBAGE_RE = re.compile(r'[^A-Za-z\s\-\'\.]')


def extract_name(ocr_text: str) -> Optional[str]:
    """
    Attempt to extract a student name from OCR text using field-label patterns.

    Returns the name string or ``None`` if nothing is found.
    """
    if not ocr_text:
        return None

    for pattern in _FIELD_PATTERNS:
        match = pattern.search(ocr_text)
        if not match:
            continue

        groups = match.groups()
        if len(groups) >= 2 and groups[1]:
            # forename + surname pattern
            name = f'{groups[0].strip()} {groups[1].strip()}'
        else:
            name = groups[0].strip()

        name = _GARBAGE_RE.sub('', name).strip()
        # Discard very short or all-whitespace results
        if len(name.replace(' ', '')) >= 2:
            return name

    return None
