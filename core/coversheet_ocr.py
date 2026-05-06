"""
coversheet_ocr.py

Extracts structured fields from a full exam cover sheet using GPT-4o vision.

The cover sheet (as shown in the attached image) has a printed table with
labelled rows:
    Full First names  | <handwritten>
    Surname           | <handwritten>
    Student Signature | ...
    Candidate Number  | <handwritten>
    Form              | <handwritten>
    Teacher Name      | <handwritten>

Returns a dict with keys: forename, surname, candidate_number, form.
"""

import base64
import io
import json
import re
import urllib.error
import urllib.request
from typing import Optional

from PIL import Image

_PROMPT = (
    "This image is a student exam cover sheet. "
    "It contains a printed table with labelled rows. "
    "Extract the following fields from the handwritten entries:\n"
    "  - The field labelled 'Full First names' or 'Full First Name' or 'Forename' "
    "    or 'First Name' — this is the student's given name (forename).\n"
    "  - The field labelled 'Surname' or 'Last Name' — this is the family name.\n"
    "  - The field labelled 'Candidate Number' — a numeric code (often 4 digits).\n"
    "  - The field labelled 'Form' or 'Class' or 'Group' — the class/group code, e.g. '11B'.\n\n"
    "Return your answer as a JSON object with exactly these keys: "
    "\"forename\", \"surname\", \"candidate_number\", \"form\".\n"
    "Use empty string \"\" for any field you cannot read clearly.\n"
    "Return ONLY the JSON object — no explanation, no markdown fences."
)

_JSON_RE = re.compile(r'\{[^}]+\}', re.DOTALL)


def extract_coversheet_fields(
    image: Image.Image,
    api_key: str,
    model: str = 'gpt-4o',
) -> dict:
    """
    Send the full cover page image to GPT-4o and return a dict with:
        forename, surname, candidate_number, form

    Returns empty-string values on failure (never raises).
    """
    empty = {'forename': '', 'surname': '', 'candidate_number': '', 'form': ''}

    if not api_key:
        return empty

    # Resize to ≤1024px wide
    img = image.convert('RGB')
    w, h = img.size
    if w > 1024:
        img = img.resize((1024, int(h * 1024 / w)), Image.LANCZOS)
    buf = io.BytesIO()
    img.save(buf, format='PNG', optimize=True)
    b64 = base64.b64encode(buf.getvalue()).decode('utf-8')

    payload = {
        'model': model,
        'max_tokens': 150,
        'messages': [{
            'role': 'user',
            'content': [
                {'type': 'text', 'text': _PROMPT},
                {
                    'type': 'image_url',
                    'image_url': {
                        'url':    f'data:image/png;base64,{b64}',
                        'detail': 'high',
                    },
                },
            ],
        }],
    }

    data = json.dumps(payload).encode('utf-8')
    req  = urllib.request.Request(
        'https://api.openai.com/v1/chat/completions',
        data=data,
        headers={
            'Content-Type':  'application/json',
            'Authorization': f'Bearer {api_key}',
        },
        method='POST',
    )

    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            result = json.loads(resp.read().decode('utf-8'))
    except Exception:
        return empty

    raw = result['choices'][0]['message']['content'].strip()

    # Parse JSON — tolerate minor formatting issues
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError:
        m = _JSON_RE.search(raw)
        if not m:
            return empty
        try:
            parsed = json.loads(m.group(0))
        except json.JSONDecodeError:
            return empty

    return {
        'forename':         str(parsed.get('forename', '')).strip(),
        'surname':          str(parsed.get('surname', '')).strip(),
        'candidate_number': str(parsed.get('candidate_number', '')).strip(),
        'form':             str(parsed.get('form', '')).strip(),
    }
