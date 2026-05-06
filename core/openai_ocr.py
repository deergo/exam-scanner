"""
openai_ocr.py

Sends a page-header crop image to the OpenAI GPT-4o vision API and asks
the model to extract the handwritten student name.  Using a large language
model removes all the fragility of local OCR for handwriting — the model
understands context ("the thing written after the 'Name:' label").

Only urllib from the standard library is needed; no extra pip packages.
"""

import base64
import io
import json
import re
import urllib.error
import urllib.request
from typing import Optional

from PIL import Image

# Prompt carefully tuned for exam cover pages:
# - Tells the model exactly what to look for
# - Asks for ONLY the name (stops the model adding explanation)
# - Handles Arabic names, hyphens, apostrophes, double-barrelled names
_PROMPT = (
    "This image shows the header area of a student exam paper. "
    "Locate the printed label that says 'Name' (or 'Name:') and read the "
    "handwritten student name written next to or below it. "
    "Return ONLY the student's full name exactly as written — preserve "
    "hyphens, apostrophes and capitalisation. "
    "Do not add any explanation, punctuation or extra words. "
    "If you cannot find a name, return exactly: NONE"
)

_STRIP_PREFIX_RE = re.compile(r'^\s*na[mn]e\s*[:\-]?\s*', re.IGNORECASE)


def extract_name_openai(
    image: Image.Image,
    api_key: str,
    model: str = 'gpt-4o',
) -> Optional[str]:
    """
    Send *image* to OpenAI vision and return the extracted student name,
    or ``None`` if the model says no name is visible or an error occurs.

    Args:
        image:   PIL Image of the page header crop.
        api_key: OpenAI API key (sk-...).
        model:   Model to use — gpt-4o is strongly recommended.
    """
    if not api_key:
        return None

    # Encode image as a compact PNG (resize to ≤1024px wide for cost efficiency)
    img = image.convert('RGB')
    w, h = img.size
    if w > 1024:
        img = img.resize((1024, int(h * 1024 / w)), Image.LANCZOS)
    buf = io.BytesIO()
    img.save(buf, format='PNG', optimize=True)
    b64 = base64.b64encode(buf.getvalue()).decode('utf-8')

    payload = {
        'model': model,
        'max_tokens': 60,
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
    except urllib.error.HTTPError as exc:
        body = exc.read().decode('utf-8', errors='replace')
        raise RuntimeError(f'OpenAI API error {exc.code}: {body[:300]}') from exc

    raw  = result['choices'][0]['message']['content'].strip()
    name = _STRIP_PREFIX_RE.sub('', raw).strip()

    if not name or name.upper() == 'NONE':
        return None
    return name
