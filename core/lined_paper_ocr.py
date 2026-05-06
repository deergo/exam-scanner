"""
lined_paper_ocr.py

Extracts a student name (and optional 4-digit candidate number) from the top
of a plain lined answer sheet that has NO printed labels.  The student simply
wrote their name at the top — left, centre or right — sometimes followed by a
4-digit candidate number.

Uses GPT-4o vision with a purpose-built prompt that does NOT expect any
"Name:" label.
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
    "This is a scan of the top portion of a student's exam answer sheet. "
    "There are no printed form labels. The student has handwritten their "
    "name somewhere near the top of the page (top-left, top-centre, or "
    "top-right). They may also have written a 4-digit candidate number "
    "near their name.\n\n"
    "Your task:\n"
    "1. Find the handwritten student name at the top of the page.\n"
    "2. Find any 4-digit number written near the top (this is the candidate number).\n\n"
    "Rules:\n"
    "- The name may be the ONLY text at the top, with no label before it.\n"
    "- Ignore printed headings, page numbers, subject titles or dates.\n"
    "- If there are multiple words at the top, take the one that looks like a "
    "  person's full name (first name + surname).\n"
    "- Do NOT invent a name if none is visible.\n\n"
    "Return ONLY a JSON object with exactly two keys:\n"
    "  \"name\": the full name as written (or \"\" if not found)\n"
    "  \"candidate_number\": the 4-digit number as a string (or \"\" if not found)\n"
    "No explanation, no markdown fences."
)

_JSON_RE = re.compile(r'\{[^}]*\}', re.DOTALL)


def extract_name_from_lined_top(
    image: Image.Image,
    api_key: str,
    model: str = 'gpt-4o',
    top_fraction: float = 0.18,
) -> dict:
    """
    Send the top portion of a lined-paper page to GPT-4o and return a dict::

        {'name': str, 'candidate_number': str}

    Both values are empty strings on failure or when nothing is found.

    Args:
        image:         Full-page PIL Image.
        api_key:       OpenAI API key.
        model:         Vision model (gpt-4o recommended).
        top_fraction:  Fraction of page height to crop (default 18 % — enough
                       to capture a name written on the first 1-2 lines).
    """
    empty = {'name': '', 'candidate_number': ''}
    if not api_key:
        return empty

    try:
        img = image.convert('RGB')
        w, h = img.size

        # Crop to top fraction and resize to ≤1024px wide
        crop_h = max(60, int(h * top_fraction))
        img = img.crop((0, 0, w, crop_h))
        if w > 1024:
            img = img.resize((1024, int(crop_h * 1024 / w)), Image.LANCZOS)

        buf = io.BytesIO()
        img.save(buf, format='PNG', optimize=True)
        b64 = base64.b64encode(buf.getvalue()).decode('utf-8')
    except Exception:
        return empty

    payload = {
        'model': model,
        'max_tokens': 80,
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

    req = urllib.request.Request(
        'https://api.openai.com/v1/chat/completions',
        data=json.dumps(payload).encode('utf-8'),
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

    try:
        raw = result['choices'][0]['message']['content'].strip()
    except (KeyError, IndexError):
        return empty

    # Parse JSON — tolerate minor formatting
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

    name   = str(parsed.get('name', '')).strip()
    cnum   = ''.join(ch for ch in str(parsed.get('candidate_number', '')) if ch.isdigit())[:4]
    return {'name': name, 'candidate_number': cnum}
