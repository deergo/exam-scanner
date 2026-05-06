import re
import pandas as pd
from pathlib import Path

COLUMN_ALIASES = {
    'candidate_number': [
        'candidate #', 'candidate number', 'candidate no.', 'candidate no',
        'candidate', 'cand #', 'cand number', 'cand no',
    ],
    'school_code': [
        'school code', 'centre number', 'centre #', 'centre no.', 'centre no',
        'centre', 'center number', 'center #', 'center', 'school',
    ],
    'surname': [
        'surname', 'last name', 'family name', 'last', 'family',
    ],
    'forename': [
        'forename', 'first name', 'given name', 'first', 'given', 'firstname',
    ],
    'year_group': [
        'year group', 'year', 'yeargroup',
    ],
    'form': [
        'form', 'class', 'group', 'teaching group', 'teachinggroup', 'tutor group',
    ],
    'uci': [
        'uci', 'unique candidate identifier', 'unique candidate id',
    ],
    'gender': ['gender', 'sex'],
    'dob': ['dob', 'date of birth', 'dateofbirth'],
    'email': ['student email address', 'email', 'email address'],
}


def _normalise_col(col: str) -> str:
    return re.sub(r'\s+', ' ', col.strip().lower())


def _map_columns(df: pd.DataFrame) -> dict:
    norm_to_actual = {_normalise_col(c): c for c in df.columns}
    mapping = {}
    for canonical, aliases in COLUMN_ALIASES.items():
        for alias in aliases:
            if alias in norm_to_actual:
                mapping[canonical] = norm_to_actual[alias]
                break
    return mapping


def normalise_name(name: str) -> str:
    if not isinstance(name, str):
        return ''
    name = name.lower()
    name = re.sub(r'[^a-z0-9\s]', '', name)
    name = re.sub(r'\s+', ' ', name).strip()
    return name


def load_candidates(filepath: str) -> tuple:
    """
    Load a CSV or Excel candidate file.

    Returns:
        (candidates, warnings)
        candidates: list of dicts with normalised candidate data
        warnings: list of warning strings
    """
    warnings = []
    path = Path(filepath)
    suffix = path.suffix.lower()

    try:
        if suffix == '.csv':
            df = pd.read_csv(filepath, dtype=str, encoding='utf-8-sig')
        elif suffix in ('.xlsx', '.xls'):
            df = pd.read_excel(filepath, dtype=str)
        else:
            return [], [f'Unsupported candidate file format: {suffix}']
    except Exception as exc:
        return [], [f'Could not read candidate file: {exc}']

    df = df.fillna('')
    col_map = _map_columns(df)

    if 'surname' not in col_map and 'forename' not in col_map:
        warnings.append(
            'Candidate file: could not detect Surname or Forename columns. '
            'Name matching will be unavailable.'
        )

    candidates = []
    for _, row in df.iterrows():
        def get(field, default=''):
            col = col_map.get(field)
            return str(row[col]).strip() if col else default

        forename = get('forename')
        surname = get('surname')
        full_name = f'{forename} {surname}'.strip()
        reversed_name = f'{surname} {forename}'.strip()

        candidates.append({
            'candidate_number': get('candidate_number'),
            'school_code': get('school_code'),
            'surname': surname,
            'forename': forename,
            'year_group': get('year_group'),
            'form': get('form'),
            'uci': get('uci'),
            'gender': get('gender'),
            'dob': get('dob'),
            'email': get('email'),
            'full_name': full_name,
            'reversed_name': reversed_name,
            'full_name_norm': normalise_name(full_name),
            'reversed_name_norm': normalise_name(reversed_name),
        })

    return candidates, warnings
