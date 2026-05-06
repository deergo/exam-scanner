import re
from typing import List, Dict

DEFAULT_TEMPLATE = '{unit}_{tier}_{centre}_{candidate_number}_{surname}_{first_initial}'

# Fields the user can reference in a custom template
AVAILABLE_FIELDS = {
    'school_code',
    'centre',
    'candidate_number',
    'surname',
    'forename',
    'first_initial',
    'full_name',
    'uci',
    'form',
    'year_group',
    'component',
    'unit',
    'tier',
}

_REVIEW_STATUSES = {
    'REVIEW_REQUIRED',
    'UNMATCHED',
    'NO_CANDIDATE_FILE',
    'UNMATCHED_NO_CANDIDATE_ROW',
}

_FLAG_STATUSES = {
    'REVIEW_LOW_CONFIDENCE',
    'ORDER_FALLBACK',
    'REVIEW_NAME_EXTENDED',
    'REVIEW_OCR_CORRECTION',
}


def validate_template(template: str) -> List[str]:
    """Return a list of field names used in *template* that are not available."""
    fields = re.findall(r'\{(\w+)\}', template)
    return [f for f in fields if f not in AVAILABLE_FIELDS]


def _sanitise(value: str, strip_separators: bool = False) -> str:
    value = str(value).strip()
    if strip_separators:
        # For names: collapse spaces/hyphens/apostrophes into nothing (AlHarthy, not Al_Harthy)
        value = re.sub(r"[ \-']", '', value)
        value = re.sub(r'[^\w]', '', value)
        return value or 'UNKNOWN'
    value = value.replace(' ', '_')
    value = re.sub(r'[^\w\-]', '', value)
    value = re.sub(r'_+', '_', value)
    return value.strip('_') or 'UNKNOWN'


def generate_filenames(
    matches: List[Dict],
    template: str = '',
    exam_unit: str = '',
    exam_tier: str = '',
    exam_centre: str = '',
    normalise_names: bool = False,
) -> None:
    """
    Set ``output_filename`` and ``review_folder`` on every match dict in-place.

    Duplicate base names are resolved by appending ``_2``, ``_3``, etc.
    """
    raw_template = template.strip() if template else DEFAULT_TEMPLATE
    # Strip a trailing .pdf the user may have typed
    raw_template = re.sub(r'\.pdf$', '', raw_template, flags=re.IGNORECASE)

    seen: Dict[str, int] = {}
    unknown_counter = 0

    for match in matches:
        status = match.get('status', '')

        if status in _REVIEW_STATUSES:
            unknown_counter += 1
            base = f'UNKNOWN_{unknown_counter:03d}'
            match['output_filename'] = base + '.pdf'
            match['review_folder'] = True
            continue

        forename = match.get('matched_forename', '')
        sn = lambda v: _sanitise(v, strip_separators=normalise_names)
        fields = {
            'school_code':      _sanitise(match.get('school_code', '')),
            'centre':           _sanitise(exam_centre or match.get('school_code', '')),
            'candidate_number': _sanitise(match.get('candidate_number', '')),
            'surname':          sn(match.get('matched_surname', '')),
            'forename':         sn(forename),
            'first_initial':    sn(forename[:1].upper()) if forename else 'X',
            'full_name':        sn(match.get('full_name', '')),
            'uci':              _sanitise(match.get('uci', '')),
            'form':             _sanitise(match.get('form', '')),
            'year_group':       _sanitise(match.get('year_group', '')),
            'component':        '',
            'unit':             _sanitise(exam_unit or 'mock'),
            'tier':             _sanitise(exam_tier or ''),
        }

        try:
            base = raw_template.format(**fields)
        except KeyError:
            base = DEFAULT_TEMPLATE.format(**fields)

        base = re.sub(r'_+', '_', base).strip('_')
        if not base:
            base = f'script_{match["student_index"]:03d}'

        # De-duplicate
        if base in seen:
            seen[base] += 1
            final_base = f'{base}_{seen[base]}'
        else:
            seen[base] = 1
            final_base = base

        match['output_filename'] = final_base + '.pdf'
        match['review_folder'] = status in _FLAG_STATUSES
