import json
import queue
import threading
import time
import uuid
import shutil
import tempfile
import traceback
from pathlib import Path

from flask import Flask, render_template, request, jsonify, send_file, Response
from werkzeug.utils import secure_filename

from core.validator import validate_inputs
from core.candidate_loader import load_candidates
from core.openai_ocr import extract_name_openai
from core.coversheet_ocr import extract_coversheet_fields
from core.db import (
    init_db, save_candidates, load_saved_candidates, candidates_count,
    save_processed_results, get_processed_history, clear_processed_history,
    get_setting, set_setting, get_all_settings,
)
from core.pdf_processor import (
    page_count,
)
from core.page_classifier import assign_pages_to_candidates
from core.script_detector import detect_scripts_from_assignments, detect_student_scripts
from core.name_extractor import extract_name
from core.matcher import match_scripts_to_candidates
from core.filename_gen import generate_filenames
from core.zip_builder import build_zip

# ── Configuration ─────────────────────────────────────────────────────────────

JOBS_FOLDER = Path(tempfile.gettempdir()) / 'examscanner_jobs'
JOBS_FOLDER.mkdir(parents=True, exist_ok=True)

app = Flask(__name__)
app.config['MAX_CONTENT_LENGTH'] = 200 * 1024 * 1024  # 200 MB
# Initialise DB on startup
init_db()

# ── Job store ─────────────────────────────────────────────────────────────────
# Each job is: {'q': Queue, 'status': 'running'|'done'|'error'}
_jobs: dict = {}
_jobs_lock = threading.Lock()

# ── PDF preview cache ─────────────────────────────────────────────────────────
# token -> {'path': str, 'total': int}  (PDF saved to temp, served page-by-page)
_preview_cache: dict = {}
_preview_lock = threading.Lock()


def _new_job(job_id: str) -> queue.Queue:
    q: queue.Queue = queue.Queue()
    with _jobs_lock:
        _jobs[job_id] = {'q': q, 'status': 'running'}
    return q


def _put(q: queue.Queue, event: str, data) -> None:
    """Push one SSE message onto the job queue."""
    q.put({'event': event, 'data': data})


def _make_logger(q: queue.Queue):
    """Return a callable that appends a log line to the SSE stream."""
    def log(msg: str, level: str = 'info'):
        _put(q, 'log', {'msg': msg, 'level': level})
    return log


# ── Routes ────────────────────────────────────────────────────────────────────

@app.route('/')
def index():
    return render_template('index.html')


@app.route('/stitch')
def stitch_page():
    return render_template('stitch.html')


@app.route('/stitch', methods=['POST'])
def stitch_pdfs():
    """Receive ordered PDF uploads, merge them with PyMuPDF, return combined PDF."""
    import fitz  # PyMuPDF
    import io

    uploaded = request.files.getlist('pdfs')
    if not uploaded:
        return jsonify({'error': 'No PDF files received.'}), 400

    out_name = secure_filename(
        (request.form.get('output_name') or 'stitched.pdf').strip()
    ) or 'stitched.pdf'
    if not out_name.lower().endswith('.pdf'):
        out_name += '.pdf'

    try:
        merged = fitz.open()
        for upload in uploaded:
            raw = upload.read()
            src = fitz.open(stream=raw, filetype='pdf')
            merged.insert_pdf(src)
            src.close()

        buf = io.BytesIO()
        merged.save(buf)
        merged.close()
        buf.seek(0)

        return send_file(
            buf,
            mimetype='application/pdf',
            as_attachment=True,
            download_name=out_name,
        )
    except Exception as exc:
        return jsonify({'error': f'Failed to stitch PDFs: {exc}'}), 500


@app.route('/api/detect_coversheets', methods=['POST'])
def api_detect_coversheets():
    """
    Scan a PDF for pages that look like cover sheets using keyword matching.
    No AI — uses PyMuPDF text extraction only.
    Returns 1-indexed page numbers where >= 1 of the supplied keywords are found
    AND the page has a meaningful amount of text (>= 30 chars).

    If the PDF has no extractable text layer (scanned images), returns a clear
    diagnostic instead of silently returning zero results.
    """
    import fitz as _fitz

    pdf_upload = request.files.get('pdf_file')
    if not pdf_upload:
        return jsonify({'error': 'No PDF file provided.'}), 400

    raw_keywords = request.form.get('keywords', '').strip()
    if raw_keywords:
        keywords = [k.strip().lower() for k in raw_keywords.split(',') if k.strip()]
    else:
        # Broad default set: covers common UK exam cover sheet label variations
        keywords = [
            # Standard OCR cover sheet labels
            'surname', 'forename', 'first name', 'full first names',
            'candidate number', 'candidate no', 'candidate name',
            'centre number', 'centre no', 'school code',
            'form', 'teacher name', 'duration',
            # Condensed / abbreviated forms sometimes printed
            'cand no', 'cand. no', 'cand number',
        ]

    try:
        pdf_bytes = pdf_upload.read()
        doc = _fitz.open(stream=pdf_bytes, filetype='pdf')
        total_pages = len(doc)

        # ── Check whether the PDF has a text layer at all ─────────────────
        sample_size   = min(total_pages, 5)   # check first 5 pages
        total_chars   = 0
        sample_texts  = []
        for pi in range(sample_size):
            t = doc[pi].get_text('text').strip()
            total_chars += len(t)
            sample_texts.append(t)

        avg_chars = total_chars / sample_size if sample_size else 0

        if avg_chars < 20:
            # PDF appears to be scanned images with no text layer
            doc.close()
            return jsonify({
                'pages': [],
                'total_pages': total_pages,
                'scanned': True,
                'warning': (
                    'This PDF appears to be scanned (no selectable text found). '
                    'Auto-detect requires a PDF with a text layer. '
                    'Please enter cover sheet page numbers manually, '
                    'or use a digitally-created PDF.'
                ),
            })

        # ── Keyword search ────────────────────────────────────────────────
        matched_pages = []
        for page_idx in range(total_pages):
            page_text = doc[page_idx].get_text('text').lower()
            if len(page_text.strip()) < 30:
                continue   # skip near-blank pages
            matched_kws = [kw for kw in keywords if kw in page_text]
            if matched_kws:                          # threshold = 1 keyword
                matched_pages.append({
                    'page':    page_idx + 1,         # 1-indexed for display
                    'matched': matched_kws,
                    'score':   len(matched_kws),
                })

        doc.close()

        # If still nothing, return a snippet of what we did find so the user
        # can update their keyword list accordingly.
        hint = None
        if not matched_pages and sample_texts:
            snippet = ' | '.join(
                t.replace('\n', ' ')[:120].strip()
                for t in sample_texts if t
            )[:300]
            if snippet:
                hint = (f'No keywords matched. Text found on first pages: "{snippet}" — '
                        f'try updating the keywords field to match labels in this PDF.')

        return jsonify({
            'pages':       matched_pages,
            'total_pages': total_pages,
            'scanned':     False,
            'hint':        hint,
        })

    except Exception as exc:
        return jsonify({'error': f'Failed to scan PDF: {exc}'}), 500


@app.route('/api/pdf_preview_upload', methods=['POST'])
def api_pdf_preview_upload():
    """
    Accept a PDF upload and store it temporarily so the viewer can fetch
    individual pages.  Returns {token, total_pages}.
    Keeps at most 10 previews in memory; oldest are evicted.
    """
    import fitz as _fitz

    pdf_upload = request.files.get('pdf_file')
    if not pdf_upload:
        return jsonify({'error': 'No PDF file provided.'}), 400

    token = uuid.uuid4().hex
    tmp_path = str(Path(tempfile.gettempdir()) / f'examscanner_preview_{token}.pdf')

    try:
        pdf_upload.save(tmp_path)
        doc = _fitz.open(tmp_path)
        total = doc.page_count
        doc.close()
    except Exception as exc:
        try:
            Path(tmp_path).unlink(missing_ok=True)
        except OSError:
            pass
        return jsonify({'error': f'Could not open PDF: {exc}'}), 500

    with _preview_lock:
        # Evict oldest entries if cache is getting large
        if len(_preview_cache) >= 10:
            oldest_token = next(iter(_preview_cache))
            try:
                Path(_preview_cache[oldest_token]['path']).unlink(missing_ok=True)
            except OSError:
                pass
            del _preview_cache[oldest_token]
        _preview_cache[token] = {'path': tmp_path, 'total': total}

    return jsonify({'token': token, 'total_pages': total})


@app.route('/api/pdf_preview_page/<token>/<int:page>')
def api_pdf_preview_page(token, page):
    """
    Render a single 0-indexed page of a previously uploaded preview PDF.
    Returns the page as a PNG image.
    """
    import fitz as _fitz

    with _preview_lock:
        entry = _preview_cache.get(token)
    if not entry:
        return '', 404
    if page < 0 or page >= entry['total']:
        return '', 400

    try:
        doc = _fitz.open(entry['path'])
        pg = doc[page]
        # 1.8× zoom gives ~130 dpi equivalent — sharp enough to read, not huge
        mat = _fitz.Matrix(1.8, 1.8)
        pix = pg.get_pixmap(matrix=mat)
        png_bytes = pix.tobytes('png')
        doc.close()
    except Exception as exc:
        return jsonify({'error': str(exc)}), 500

    return Response(png_bytes, mimetype='image/png',
                    headers={'Cache-Control': 'private, max-age=300'})


# ── Data / persistence API ────────────────────────────────────────────────────

@app.route('/api/candidates', methods=['GET'])
def api_get_candidates():
    """Return saved candidate list + meta."""
    candidates, meta = load_saved_candidates()
    return jsonify({'candidates': candidates, 'meta': meta})


@app.route('/api/candidates', methods=['POST'])
def api_save_candidates():
    """Upload a new candidate file and persist it to the DB."""
    f = request.files.get('candidate_file')
    if not f or not f.filename:
        return jsonify({'error': 'No file provided.'}), 400
    import tempfile, os
    suffix = Path(f.filename).suffix
    tmp = tempfile.NamedTemporaryFile(delete=False, suffix=suffix)
    try:
        f.save(tmp.name)
        tmp.close()
        candidates, warnings = load_candidates(tmp.name)
    finally:
        os.unlink(tmp.name)
    if not candidates:
        return jsonify({'error': 'Could not parse candidate file.', 'warnings': warnings}), 400
    save_candidates(candidates, f.filename)
    return jsonify({'success': True, 'count': len(candidates), 'warnings': warnings})


@app.route('/api/history', methods=['GET'])
def api_get_history():
    rows = get_processed_history(limit=500)
    return jsonify({'history': rows})


@app.route('/api/history', methods=['DELETE'])
def api_clear_history():
    clear_processed_history()
    return jsonify({'success': True})


@app.route('/api/settings', methods=['GET'])
def api_get_settings():
    return jsonify(get_all_settings())


@app.route('/api/settings', methods=['POST'])
def api_save_settings():
    data = request.get_json(force=True, silent=True) or {}
    for key, value in data.items():
        set_setting(key, value)
    return jsonify({'success': True})


@app.route('/process', methods=['POST'])
def process():
    pdf_file          = request.files.get('pdf_file')
    candidate_file    = request.files.get('candidate_file')
    filename_template = request.form.get('filename_template', '').strip()
    matching_mode     = request.form.get('matching_mode', 'name_fallback_order')
    coversheet_pages: list = []
    _cm_raw = request.form.get('coversheet_mode', '0')
    coversheet_mode = _cm_raw in ('1', '2')
    lined_paper_mode = (_cm_raw == '3')
    if _cm_raw == '2':
        for _p in request.form.get('coversheet_pages', '').split(','):
            _p = _p.strip()
            if _p.isdigit() and int(_p) >= 1:
                coversheet_pages.append(int(_p) - 1)  # convert to 0-indexed
        coversheet_pages = sorted(set(coversheet_pages))
    use_saved_cands   = request.form.get('use_saved_candidates', '') == '1'
    normalise_names   = request.form.get('normalise_names', '') == '1'

    # Exam metadata fields (used in filename template + saved to settings)
    exam_unit        = request.form.get('exam_unit', '').strip()
    exam_tier        = request.form.get('exam_tier', '').strip()
    exam_centre      = request.form.get('exam_centre', '').strip()

    try:
        name_region_pct = float(request.form.get('name_region_pct', '0.20'))
        name_region_pct = max(0.10, min(1.0, name_region_pct))
    except (TypeError, ValueError):
        name_region_pct = 0.20

    openai_key = request.form.get('openai_key', '').strip()
    try:
        pages_per_paper = int(request.form.get('pages_per_paper', '0'))
        pages_per_paper = max(0, pages_per_paper)
    except (TypeError, ValueError):
        pages_per_paper = 0
    try:
        forward_limit = int(request.form.get('forward_limit', '8'))
        forward_limit = max(1, min(50, forward_limit))
    except (TypeError, ValueError):
        forward_limit = 8

    # Decide which candidate list to use: uploaded file takes precedence
    resolved_cand_file = candidate_file if (candidate_file and candidate_file.filename) else None

    errors, warnings = validate_inputs(
        pdf_file,
        resolved_cand_file if not use_saved_cands else None,
        filename_template,
        matching_mode,
    )
    if errors:
        return jsonify({'success': False, 'errors': errors, 'warnings': warnings}), 400

    # Save exam settings for next time
    if exam_unit or exam_tier or exam_centre:
        if exam_unit:   set_setting('exam_unit',   exam_unit)
        if exam_tier:   set_setting('exam_tier',   exam_tier)
        if exam_centre: set_setting('exam_centre', exam_centre)

    job_id  = str(uuid.uuid4())
    job_dir = JOBS_FOLDER / job_id
    job_dir.mkdir(parents=True, exist_ok=True)

    # Save uploaded files synchronously before handing off to the thread
    pdf_filename = secure_filename(pdf_file.filename)
    pdf_path     = str(job_dir / pdf_filename)
    pdf_file.save(pdf_path)

    cand_path = None
    if resolved_cand_file and resolved_cand_file.filename:
        cand_filename = secure_filename(resolved_cand_file.filename)
        cand_path = str(job_dir / cand_filename)
        resolved_cand_file.save(cand_path)
        # Also persist to DB for future reuse
        try:
            cands_tmp, _ = load_candidates(cand_path)
            if cands_tmp:
                save_candidates(cands_tmp, resolved_cand_file.filename)
        except Exception:
            pass

    q = _new_job(job_id)

    # Launch processing in a background thread so we can stream logs immediately
    t = threading.Thread(
        target=_run_job,
        args=(job_id, job_dir, pdf_path, cand_path,
              filename_template, matching_mode, name_region_pct,
              pages_per_paper, forward_limit, openai_key,
              coversheet_mode, use_saved_cands,
              exam_unit, exam_tier, exam_centre,
              normalise_names, pdf_filename, list(warnings), q,
              coversheet_pages, lined_paper_mode),
        daemon=True,
    )
    t.start()

    return jsonify({'success': True, 'job_id': job_id})


@app.route('/stream/<job_id>')
def stream(job_id: str):
    """Server-Sent Events endpoint — streams progress log to the browser."""
    try:
        uuid.UUID(job_id)
    except ValueError:
        return jsonify({'error': 'Invalid job ID.'}), 400

    with _jobs_lock:
        job = _jobs.get(job_id)
    if not job:
        return jsonify({'error': 'Unknown job.'}), 404

    def generate():
        q = job['q']
        # Keep-alive comment every 15 s so proxies don't close the connection
        deadline = time.time() + 600  # 10-minute hard cap
        while time.time() < deadline:
            try:
                item = q.get(timeout=15)
            except queue.Empty:
                yield ': keep-alive\n\n'
                continue

            if item is None:   # sentinel — job finished
                break

            event = item.get('event', 'log')
            data  = json.dumps(item.get('data', {}))
            yield f'event: {event}\ndata: {data}\n\n'

            if event in ('complete', 'error'):
                break

    return Response(
        generate(),
        mimetype='text/event-stream',
        headers={
            'Cache-Control':    'no-cache',
            'X-Accel-Buffering': 'no',
        },
    )


# ── Background job runner ─────────────────────────────────────────────────────

def _run_job(
    job_id, job_dir, pdf_path, cand_path,
    filename_template, matching_mode, name_region_pct,
    pages_per_paper, forward_limit, openai_key,
    coversheet_mode, use_saved_cands,
    exam_unit, exam_tier, exam_centre,
    normalise_names, pdf_filename, warnings, q,
    coversheet_pages=None, lined_paper_mode=False,
):
    coversheet_pages = coversheet_pages or []
    log = _make_logger(q)
    try:
        log('Job started.')

        # ── Candidates ────────────────────────────────────────────────────
        candidates: list = []
        if cand_path:
            log(f'Loading candidate file: {Path(cand_path).name}')
            candidates, cand_warnings = load_candidates(cand_path)
            warnings.extend(cand_warnings)
            log(f'Loaded {len(candidates)} candidate records.')
            for w in cand_warnings:
                log(f'⚠ {w}', 'warn')
        elif use_saved_cands:
            candidates, meta = load_saved_candidates()
            if candidates:
                log(f'Using saved candidate list: {meta["source_filename"]} ({len(candidates)} records).')
            else:
                log('⚠ No saved candidate list found — proceeding without.', 'warn')
        else:
            log('No candidate file provided.')

        if openai_key:
            log('OpenAI API key provided — will use GPT-4o vision for name extraction.')
        if coversheet_mode:
            log('Cover sheet mode enabled — extracting name + candidate number from full cover page.')
        if pages_per_paper > 0:
            log(f'Pages per paper: {pages_per_paper} (smart cover-page scan enabled, forward limit: +{forward_limit}).')

        # ── Page count ────────────────────────────────────────────────────
        n_pages = page_count(pdf_path)
        if n_pages == 0:
            raise ValueError('The PDF has no pages or could not be read.')
        log(f'PDF opened: {n_pages} page(s) detected.')
        _put(q, 'progress', {'pages_total': n_pages})

        # ── Choose path ───────────────────────────────────────────────────
        use_name_path = (
            bool(candidates)
            and matching_mode in ('name', 'name_fallback_order')
        )

        if lined_paper_mode:
            if not openai_key:
                raise ValueError(
                    'Lined-paper mode requires an OpenAI API key for name extraction.'
                )
            scripts, matches, warnings = _process_lined_paper_path(
                pdf_path, candidates,
                pages_per_paper, forward_limit, openai_key,
                filename_template, exam_unit, exam_tier, exam_centre,
                normalise_names, warnings, log, q,
            )
        elif use_name_path:
            scripts, matches, warnings = _process_name_path(
                pdf_path, candidates,
                name_region_pct, pages_per_paper, forward_limit, openai_key,
                coversheet_mode, matching_mode, filename_template,
                exam_unit, exam_tier, exam_centre,
                normalise_names, warnings, log, q,
                coversheet_pages=coversheet_pages,
            )
        else:
            scripts, matches, warnings = _process_order_path(
                pdf_path, candidates,
                matching_mode, filename_template,
                exam_unit, exam_tier, exam_centre,
                openai_key, normalise_names, warnings, log, q,
            )

        # ── Build ZIP ─────────────────────────────────────────────────────
        log('Building output ZIP…')
        output_dir = Path(job_dir) / 'output'
        output_dir.mkdir(exist_ok=True)
        build_zip(pdf_path, scripts, matches, str(output_dir))
        log(f'ZIP created with {len(scripts)} student PDF(s).')

        # ── Save state for review page ─────────────────────────────────────
        try:
            (Path(job_dir) / 'state.json').write_text(json.dumps({
                'pdf_path':          str(pdf_path),
                'scripts':           scripts,
                'matches':           matches,
                'filename_template': filename_template,
                'exam_unit':         exam_unit,
                'exam_tier':         exam_tier,
                'exam_centre':       exam_centre,
                'normalise_names':   normalise_names,
            }, indent=2, default=str))
        except Exception:
            pass

        review_count = sum(1 for m in matches if m.get('review_folder'))
        if review_count:
            log(f'⚠ {review_count} script(s) placed in review_needed/ folder.', 'warn')

        for w in warnings:
            log(f'⚠ {w}', 'warn')

        # ── Persist history ───────────────────────────────────────────────
        try:
            save_processed_results(job_id, pdf_filename, matches)
        except Exception:
            pass

        log('Done ✓')

        # Build per-script summary for the results table
        scripts_summary = []
        for m in matches:
            scripts_summary.append({
                'student_index':    m.get('student_index', ''),
                'detected_name':    m.get('detected_name', ''),
                'full_name':        m.get('full_name', ''),
                'candidate_number': m.get('candidate_number', ''),
                'output_filename':  m.get('output_filename', ''),
                'status':           m.get('status', ''),
                'match_confidence': m.get('match_confidence', 0),
                'start_page':       m.get('start_page', 0),
                'end_page':         m.get('end_page', 0),
                'review_folder':    m.get('review_folder', False),
                'cs_mismatch':      m.get('cs_mismatch', False),
            })

        _put(q, 'complete', {
            'job_id':          job_id,
            'script_count':    len(scripts),
            'review_count':    review_count,
            'warnings':        warnings,
            'scripts_summary': scripts_summary,
        })

        with _jobs_lock:
            _jobs[job_id]['status'] = 'done'

    except Exception as exc:
        app.logger.error(traceback.format_exc())
        msg = str(exc) or 'An unexpected error occurred. Check the server log.'
        log(f'ERROR: {msg}', 'error')
        _put(q, 'error', {'errors': [msg]})
        shutil.rmtree(str(job_dir), ignore_errors=True)
        with _jobs_lock:
            _jobs[job_id]['status'] = 'error'
    finally:
        q.put(None)  # sentinel — close the SSE stream


# ── Processing paths ──────────────────────────────────────────────────────────

def _process_name_path(
    pdf_path, candidates,
    name_region_pct, pages_per_paper, forward_limit, openai_key,
    coversheet_mode, matching_mode, filename_template,
    exam_unit, exam_tier, exam_centre,
    normalise_names, warnings, log, q,
    coversheet_pages=None,
):
    coversheet_pages = coversheet_pages or []
    ai_counter = [0]  # mutable counter shared across all AI calls this path
    n_cands = len(candidates)
    log(f'Mode: name-based detection  |  {n_cands} candidates loaded')

    # ── Variable-length coversheet path ──────────────────────────────────────
    # User has provided explicit 1-indexed page numbers (converted to 0-indexed)
    # for each cover sheet.  Script i spans from coversheet_pages[i] up to
    # coversheet_pages[i+1]-1 (or end of PDF for the last script).
    if coversheet_mode and coversheet_pages and openai_key:
        import fitz as _fitz
        _doc = _fitz.open(pdf_path)
        n_pages = len(_doc)
        _doc.close()

        scripts = []
        for i, cs_page in enumerate(coversheet_pages):
            start = cs_page
            end   = (coversheet_pages[i + 1] - 1) if i + 1 < len(coversheet_pages) else n_pages - 1
            scripts.append({
                'student_index':           i,
                'start_page':              start,
                'end_page':                end,
                'page_numbers':            list(range(start, end + 1)),
                'detected_name':           None,
                'assigned_candidate_idx':  None,
                'assignment_confidence':   0.0,
            })

        log(f'Step 1/1 — Variable cover sheet mode: {len(scripts)} script(s) '
            f'at specified page(s) {[p + 1 for p in coversheet_pages]} — '
            f'extracting cover sheet fields…')
        _put(q, 'progress', {'page_done': 0, 'pages_total': len(scripts)})
        _extract_coversheet_for_scripts(
            scripts, pdf_path, openai_key, candidates, log, warnings, ai_counter, q
        )
        matches = _build_matches_from_assignments(scripts, candidates)
        generate_filenames(matches, filename_template, exam_unit, exam_tier, exam_centre, normalise_names)
        return scripts, matches, warnings
    # ─────────────────────────────────────────────────────────────────────────

    # ── Direct coversheet path ────────────────────────────────────────────────
    # When coversheet mode is on and pages-per-paper is known, we use GPT-4o
    # to confirm each boundary.  If a student has written their name on an
    # extra lined sheet that falls at the expected boundary, we detect this
    # (same candidate number as previous script) and scan forward to find the
    # real next cover sheet.
    if coversheet_mode and pages_per_paper > 0 and openai_key:
        import fitz as _fitz
        from core.coversheet_ocr import extract_coversheet_fields as _ecf
        from core.pdf_processor import _render_page as _rp

        _doc = _fitz.open(pdf_path)
        n_pages = len(_doc)
        log(f'[Adaptive] cover sheet mode active — {n_pages} pages, '
            f'{pages_per_paper} pages/paper, slack={max(3, min(forward_limit, 10))}')

        def _peek_fields(page_idx):
            """Render page and call GPT-4o; returns fields dict."""
            try:
                _img = _rp(_doc[page_idx], 200)
                _flds = _ecf(_img, openai_key)
                ai_counter[0] += 1
                _put(q, 'ai_call', {'total': ai_counter[0]})
                log(f'  [Adaptive] peek page {page_idx+1}: '
                    f'cnum={_flds.get("candidate_number","?")!r} '
                    f'name={_flds.get("forename","?")!r} {_flds.get("surname","?")!r}')
                return _flds
            except Exception:
                return {}

        def _norm_cnum(s):
            return ''.join(ch for ch in (s or '') if ch.isdigit())

        def _norm_name(flds):
            return f"{flds.get('forename', '')} {flds.get('surname', '')}".strip().lower()

        from rapidfuzz import fuzz as _rfuzz

        # How many pages ahead to search when a bad boundary is detected.
        # At least 3, capped at forward_limit (user-configured, default 8).
        _slack = max(3, min(forward_limit, 10))

        # Each entry: (start_page, prefetched_fields)
        boundaries = []
        expected   = 0
        prev_cnum  = None   # digits-only candidate number of last confirmed script
        prev_cname = None   # normalised name of last confirmed script

        while expected < n_pages:
            fields = _peek_fields(expected)
            cnum   = _norm_cnum(fields.get('candidate_number', ''))
            cname  = _norm_name(fields)

            # Primary check: number must be non-empty and different from previous.
            diff_cnum = bool(cnum and (prev_cnum is None or cnum != prev_cnum))

            # Secondary check: even if the number differs, reject this boundary if
            # the name strongly matches the previous student.  This catches spare
            # answer sheets where the student wrote their name + a slightly wrong
            # candidate number (e.g. 4610 → OCR reads 4620 on the spare sheet).
            same_name_as_prev = bool(
                diff_cnum and prev_cname and cname and
                _rfuzz.token_set_ratio(cname, prev_cname) >= 80
            )

            is_new_cover = diff_cnum and not same_name_as_prev

            if not is_new_cover and boundaries:
                if not cnum:
                    reason = 'no candidate number extracted (spare/blank sheet)'
                elif cnum == prev_cnum:
                    reason = f'same candidate number ({cnum}) as previous script'
                else:
                    reason = (f'candidate {cnum} rejected — name "{cname}" '
                              f'matches previous student "{prev_cname}"')
                log(f'  ⚠ Page {expected+1}: {reason} — '
                    f'scanning up to {_slack} pages ahead for real cover sheet…', 'warn')

                found_page   = None
                found_fields = {}
                for _offset in range(1, _slack + 1):
                    _pi = expected + _offset
                    if _pi >= n_pages:
                        break
                    _f2 = _peek_fields(_pi)
                    _c2 = _norm_cnum(_f2.get('candidate_number', ''))
                    _n2 = _norm_name(_f2)
                    _diff_num      = bool(_c2 and _c2 != prev_cnum)
                    _same_name_fwd = bool(
                        prev_cname and _n2 and
                        _rfuzz.token_set_ratio(_n2, prev_cname) >= 80
                    )
                    if _diff_num and not _same_name_fwd:
                        found_page   = _pi
                        found_fields = _f2
                        log(f'  → Real cover sheet at page {_pi+1} '
                            f'(candidate {_c2}).', 'warn')
                        break

                if found_page is not None:
                    boundaries.append((found_page, found_fields))
                    prev_cnum  = _norm_cnum(found_fields.get('candidate_number', '')) or prev_cnum
                    prev_cname = _norm_name(found_fields) or prev_cname
                    expected   = found_page + pages_per_paper
                else:
                    log(f'  ⚠ No new candidate found within {_slack} pages of '
                        f'page {expected+1}; using arithmetic boundary.', 'warn')
                    boundaries.append((expected, fields))
                    prev_cnum  = cnum  or prev_cnum
                    prev_cname = cname or prev_cname
                    expected  += pages_per_paper
            else:
                # Valid new cover sheet (or very first script).
                boundaries.append((expected, fields))
                prev_cnum  = cnum  if cnum  else prev_cnum
                prev_cname = cname if cname else prev_cname
                expected  += pages_per_paper

        _doc.close()

        # Build contiguous script dicts from the boundary list.
        scripts = []
        for idx, (start, prefetched) in enumerate(boundaries):
            real_end = (boundaries[idx + 1][0] - 1) if idx + 1 < len(boundaries) else n_pages - 1
            scripts.append({
                'student_index':           idx,
                'start_page':              start,
                'end_page':                real_end,
                'page_numbers':            list(range(start, real_end + 1)),
                'detected_name':           None,
                'assigned_candidate_idx':  None,
                'assignment_confidence':   0.0,
                '_prefetched_cs_fields':   prefetched,   # reused in extraction step
            })

        log(f'Step 1/1 — Cover sheet mode: {len(scripts)} script(s) detected '
            f'(adaptive boundaries) — extracting cover sheet fields…')
        _put(q, 'progress', {'page_done': 0, 'pages_total': len(scripts)})
        _extract_coversheet_for_scripts(
            scripts, pdf_path, openai_key, candidates, log, warnings, ai_counter, q
        )

        matches = _build_matches_from_assignments(scripts, candidates)
        generate_filenames(matches, filename_template, exam_unit, exam_tier, exam_centre, normalise_names)
        return scripts, matches, warnings
    # ─────────────────────────────────────────────────────────────────────────

    if pages_per_paper > 0:
        log(f'Step 1/4 — Smart scan: checking expected cover pages only (every {pages_per_paper} pages)…')
    else:
        log(f'Step 1/4 — OCR top {int(name_region_pct * 100)}% of each page…')

    header_pages = _header_ocr_with_progress(
        pdf_path,
        header_pct=name_region_pct,
        pages_per_paper=pages_per_paper,
        forward_limit=forward_limit,
        openai_key=openai_key,
        candidates=candidates,
        ai_counter=ai_counter,
        log=log, q=q,
    )

    log(f'Step 2/4 — Matching page headers to candidate list…')
    assignments = assign_pages_to_candidates(header_pages, candidates)

    assigned_count = sum(1 for a in assignments if a['candidate_idx'] is not None)
    log(f'  {assigned_count}/{len(header_pages)} pages matched to a candidate.')

    for a in assignments:
        if a['candidate_idx'] is not None:
            cand = candidates[a['candidate_idx']]
            log(
                f'  Page {a["page_number"]+1}: '
                f'{a["detected_name"] or "(name in text)"} → '
                f'{cand["full_name"]} ({a["confidence"]}%)'
            )
        else:
            log(f'  Page {a["page_number"]+1}: no match (continuation page)')

    if assigned_count == 0:
        # Before falling back to full-page OCR, retry with 50% crop
        if name_region_pct < 0.50:
            log(f'⚠ No matches with {int(name_region_pct*100)}% crop — retrying with 50%…', 'warn')
            header_pages   = _header_ocr_with_progress(
                pdf_path,
                header_pct=0.50,
                pages_per_paper=pages_per_paper,
                forward_limit=forward_limit,
                openai_key=openai_key,
                candidates=candidates,
                ai_counter=ai_counter,
                log=log, q=q,
            )
            assignments    = assign_pages_to_candidates(header_pages, candidates)
            assigned_count = sum(1 for a in assignments if a['candidate_idx'] is not None)

    if assigned_count == 0:
        if pages_per_paper > 0:
            # Boundaries are fixed — split arithmetically and flag all for review
            n_pages_fb = page_count(pdf_path)
            det_lookup = {a['page_number']: a.get('detected_name', '')
                          for a in assignments if a.get('detected_name')}
            scripts_fb = []
            for idx, start in enumerate(range(0, n_pages_fb, pages_per_paper)):
                end = min(start + pages_per_paper - 1, n_pages_fb - 1)
                scripts_fb.append({
                    'student_index':          idx,
                    'start_page':             start,
                    'end_page':               end,
                    'page_numbers':           list(range(start, end + 1)),
                    'detected_name':          det_lookup.get(start, ''),
                    'assigned_candidate_idx': None,
                    'assignment_confidence':  0.0,
                })
            w = (f'Name matching failed — {len(scripts_fb)} scripts split at fixed '
                 f'{pages_per_paper}-page boundaries. Use the Review button to assign candidates.')
            warnings.append(w)
            log(f'⚠ {w}', 'warn')
            matches_fb = _build_matches_from_assignments(scripts_fb, candidates)
            generate_filenames(matches_fb, filename_template, exam_unit, exam_tier, exam_centre, normalise_names)
            return scripts_fb, matches_fb, warnings

        w = (f'No names matched candidates in the top {int(name_region_pct*100)}% '
             f'(or 50%) of any page — falling back to keyword detection.')
        warnings.append(w)
        log(f'⚠ {w}', 'warn')
        return _process_order_path(
            pdf_path, candidates, matching_mode, filename_template,
            exam_unit, exam_tier, exam_centre, openai_key, normalise_names, warnings, log, q
        )

    log('Step 3/4 — Detecting script boundaries from name changes…')
    scripts, det_warnings = detect_scripts_from_assignments(assignments)
    warnings.extend(det_warnings)
    for w in det_warnings:
        log(f'⚠ {w}', 'warn')

    if not scripts:
        warnings.append('Name detection produced no scripts; falling back.')
        log('⚠ No scripts detected; falling back to keyword detection.', 'warn')
        return _process_order_path(
            pdf_path, candidates, matching_mode, filename_template,
            exam_unit, exam_tier, exam_centre, openai_key, normalise_names, warnings, log, q
        )

    log(f'  Found {len(scripts)} student script(s).')
    for s in scripts:
        log(
            f'  Script {s["student_index"]+1}: '
            f'pages {s["start_page"]+1}–{(s["end_page"] or 0)+1}  '
            f'detected as "{s.get("detected_name") or "unknown"} "'
        )

    for i, script in enumerate(scripts):
        if not script.get('detected_name') and openai_key:
            import fitz
            from core.pdf_processor import _render_page
            try:
                _doc = fitz.open(pdf_path)
                _img = _render_page(_doc[script['start_page']], 200)
                _doc.close()
                ai_name = extract_name_openai(_img, openai_key)
                ai_counter[0] += 1
                _put(q, 'ai_call', {'total': ai_counter[0]})
                if ai_name:
                    script['detected_name'] = ai_name
            except Exception:
                pass

    # ── Coversheet mode: extract candidate number from full cover page ───
    if coversheet_mode and openai_key:
        log('Step 4/4 — Extracting cover sheet fields (name + candidate number)…')
        _extract_coversheet_for_scripts(scripts, pdf_path, openai_key, candidates, log, warnings, ai_counter, q)
        matches = _build_matches_from_assignments(scripts, candidates)
    else:
        log(f'Step 4/4 — Matching {len(scripts)} script(s) to candidates (mode: {matching_mode})…')
        matches = match_scripts_to_candidates(scripts, candidates, matching_mode)
        for m in matches:
            log(f'  Script {m["student_index"]+1}: '
                f'{m.get("full_name") or m.get("detected_name") or "Unknown"}  '
                f'[{m.get("status", "")}]')

    generate_filenames(matches, filename_template, exam_unit, exam_tier, exam_centre, normalise_names)
    return scripts, matches, warnings


def _extract_coversheet_for_scripts(scripts, pdf_path, openai_key, candidates, log, warnings, ai_counter, q):
    """
    For each script's cover page, call GPT-4o to extract the full cover sheet.
    Writes extracted fields back onto the script dict and validates candidate number.
    """
    from core.coversheet_ocr import extract_coversheet_fields
    from core.pdf_processor import _render_page
    import fitz
    from rapidfuzz import fuzz as _fuzz

    # Build candidate number lookups (exact and digits-only normalised)
    cand_by_number = {}
    cand_by_number_norm = {}
    for c in candidates:
        num = str(c.get('candidate_number', '')).strip()
        if num:
            cand_by_number[num] = c
            num_norm = ''.join(ch for ch in num if ch.isdigit())
            if num_norm:
                cand_by_number_norm[num_norm] = c

    try:
        doc = fitz.open(pdf_path)
    except Exception:
        log('⚠ Could not open PDF for coversheet extraction.', 'warn')
        return

    for script in scripts:
        page_num = script['start_page']
        log(f'  Coversheet script {script["student_index"]+1} (page {page_num+1})…')
        # Re-use fields already fetched during adaptive boundary detection (avoids
        # a duplicate API call when the boundary loop already visited this page).
        if '_prefetched_cs_fields' in script:
            fields = script.pop('_prefetched_cs_fields')
        else:
            try:
                page  = doc[page_num]
                image = _render_page(page, 200)
                fields = extract_coversheet_fields(image, openai_key)
                ai_counter[0] += 1
                _put(q, 'ai_call', {'total': ai_counter[0]})
            except Exception as exc:
                log(f'    ⚠ Coversheet extraction failed: {exc}', 'warn')
                continue

        forename  = fields.get('forename', '')
        surname   = fields.get('surname', '')
        cand_num  = fields.get('candidate_number', '')
        form      = fields.get('form', '')

        log(f'    Extracted: "{forename} {surname}" | Cand#: {cand_num} | Form: {form}')

        # Store on script for later use in match building
        script['cs_forename']         = forename
        script['cs_surname']          = surname
        script['cs_candidate_number'] = cand_num
        script['cs_form']             = form

        # Match candidate: exact number → normalised digits → name fallback
        cand_num_norm = ''.join(ch for ch in cand_num if ch.isdigit())
        matched_cand = None
        if cand_num:
            if cand_num in cand_by_number:
                matched_cand = cand_by_number[cand_num]
            elif cand_num_norm and cand_num_norm in cand_by_number_norm:
                matched_cand = cand_by_number_norm[cand_num_norm]
                log(f'    (number normalised for lookup: "{cand_num}" → "{cand_num_norm}")')

        # Name-based fallback when number is absent or unrecognised
        if matched_cand is None and (forename or surname):
            _det = f'{forename} {surname}'.lower().strip()
            best_score, best_cand = 0, None
            for _c in candidates:
                _s = max(
                    _fuzz.token_set_ratio(_det, _c.get('full_name_norm', '')),
                    _fuzz.token_set_ratio(_det, _c.get('reversed_name_norm', '')),
                )
                if _s > best_score:
                    best_score, best_cand = _s, _c
            if best_score >= 75:
                matched_cand = best_cand
                log(f'    Name fallback: "{forename} {surname}" → '
                    f'"{best_cand.get("full_name", "")}" ({best_score}%)')

        if matched_cand is not None:
            c = matched_cand
            corrected_cand = None  # will be set if OCR digit correction succeeds
            # Cross-check names
            expected = f"{c.get('forename', '')} {c.get('surname', '')}".lower()
            detected = f"{forename} {surname}".lower()
            name_score = _fuzz.token_set_ratio(expected, detected)
            if name_score >= 60:
                log(f'    ✓ Candidate #{c.get("candidate_number", "")} matches '
                    f'"{c.get("full_name", "")}" ✓')
                script['cs_mismatch'] = False
                script['assignment_confidence'] = 100.0
            else:
                # Extended-name check: list has short name, cover sheet has compound name
                fn_lower = c.get('forename', '').lower()
                sn_lower = c.get('surname', '').lower()
                det_tokens = detected.split()
                sn_match = sn_lower and any(
                    _fuzz.ratio(sn_lower, t) >= 80 for t in det_tokens
                )
                if fn_lower and fn_lower in detected and sn_match:
                    script['cs_name_extended'] = True
                    script['cs_mismatch'] = False
                    script['assignment_confidence'] = 100.0
                    msg = (f'    ⚠ Extended name (page {page_num + 1}): '
                           f'cover sheet "{forename} {surname}" accepted as full '
                           f'form of "{c.get("full_name", "")}" — flagged for review.')
                    log(msg, 'warn')
                    warnings.append(msg.strip())
                else:
                    # ── OCR digit-correction attempt ───────────────────────
                    # Common single-digit OCR confusions (bidirectional)
                    _OCR_SUBS = [
                        ('0', '8'), ('0', '6'), ('1', '7'), ('1', '4'),
                        ('2', '7'), ('2', '3'), ('3', '8'), ('4', '9'),
                        ('5', '6'), ('5', '8'), ('6', '8'), ('6', '9'),
                        ('7', '9'), ('0', '9'), ('1', '9'),
                    ]
                    corrected_cand = None
                    corrected_num  = None
                    if cand_num_norm:
                        for i, digit in enumerate(cand_num_norm):
                            for a, b in _OCR_SUBS:
                                replacement = b if digit == a else (a if digit == b else None)
                                if replacement is None:
                                    continue
                                candidate_num = cand_num_norm[:i] + replacement + cand_num_norm[i+1:]
                                trial = cand_by_number_norm.get(candidate_num)
                                if trial is None:
                                    continue
                                trial_name = f"{trial.get('forename','')} {trial.get('surname','')}".lower()
                                trial_score = _fuzz.token_set_ratio(detected, trial_name)
                                if trial_score >= 70:
                                    corrected_cand = trial
                                    corrected_num  = candidate_num
                                    break
                            if corrected_cand:
                                break

                    if corrected_cand:
                        c = corrected_cand
                        script['assigned_candidate_idx'] = candidates.index(c)
                        script['cs_mismatch'] = False
                        script['assignment_confidence'] = 85.0
                        msg = (f'    ⚠ OCR digit correction (page {page_num + 1}): '
                               f'"{cand_num_norm}" → "{corrected_num}" '
                               f'("{c.get("full_name", "")}") — '
                               f'please verify the original PDF.')
                        log(msg, 'warn')
                        warnings.append(msg.strip())
                        # Update stored number to the corrected value
                        script['cs_candidate_number'] = corrected_num
                    else:
                        script['cs_mismatch']    = True
                        script['cs_needs_review'] = True
                        script['assignment_confidence'] = 50.0
                        msg = (f'    ⚠ MISMATCH (page {page_num + 1}): candidate '
                               f'#{c.get("candidate_number", "")} is '
                               f'"{c.get("full_name", "")}" in list but cover sheet '
                               f'says "{forename} {surname}" — flagged for manual review.')
                        log(msg, 'error')
                        warnings.append(msg.strip())
            if corrected_cand is None:
                script['assigned_candidate_idx'] = candidates.index(c)
        else:
            if cand_num:
                msg = (f'    ⚠ UNKNOWN CANDIDATE (page {page_num + 1}): '
                       f'"{cand_num}" not in candidate list — check PDF manually.')
            else:
                msg = (f'    ⚠ NO MATCH (page {page_num + 1}): no candidate '
                       f'number found and name "{forename} {surname}" did not '
                       f'match any entry in the list.')
            log(msg, 'error')
            warnings.append(msg.strip())
            script['cs_mismatch'] = True

    doc.close()


# ── Lined-paper path (mode 3) ─────────────────────────────────────────────────
# Students have written their name (and sometimes a 4-digit candidate number)
# at the top of plain lined pages with no printed labels.

def _process_lined_paper_path(
    pdf_path, candidates,
    pages_per_paper, forward_limit, openai_key,
    filename_template, exam_unit, exam_tier, exam_centre,
    normalise_names, warnings, log, q,
):
    """
    Detect script boundaries and match candidates using handwritten names/numbers
    from the top of lined answer sheets (no printed form labels).

    Strategy
    --------
    * If ``pages_per_paper > 0``: inspect the expected boundary page for each
      script (same adaptive window logic as coversheet mode 1).
    * If ``pages_per_paper == 0``: scan EVERY page and group runs of pages that
      share the same detected name into a single script.
    * Match each detected name + optional candidate number to the candidate list.
    """
    from core.lined_paper_ocr import extract_name_from_lined_top
    from core.pdf_processor import _render_page
    from core.matcher import match_scripts_to_candidates
    from core.filename_gen import generate_filenames
    from rapidfuzz import fuzz as _rfuzz
    from core.candidate_loader import normalise_name as _nn
    import fitz

    ai_counter = [0]
    n_cands = len(candidates)
    log(f'Mode: lined-paper name detection  |  {n_cands} candidates loaded')

    # Build candidate number → candidate lookup
    cand_by_num = {}
    for c in candidates:
        num = ''.join(ch for ch in str(c.get('candidate_number', '')) if ch.isdigit())
        if num:
            cand_by_num[num] = c

    def _peek(page_idx, doc):
        """Render top of page and extract name/number via GPT-4o."""
        try:
            img = _render_page(doc[page_idx], 200)
            result = extract_name_from_lined_top(img, openai_key)
            ai_counter[0] += 1
            _put(q, 'ai_call', {'total': ai_counter[0]})
            log(f'  [Lined] page {page_idx+1}: '
                f'name={result["name"]!r} cnum={result["candidate_number"]!r}')
            return result
        except Exception:
            return {'name': '', 'candidate_number': ''}

    def _match_candidate(name, cnum):
        """Return (candidate_dict | None, score) for a name + optional cnum."""
        # 1. Exact candidate number match
        if cnum and cnum in cand_by_num:
            return cand_by_num[cnum], 100.0
        # 2. Name-based fuzzy match
        if name:
            norm = _nn(name)
            best_score, best_cand = 0.0, None
            for c in candidates:
                s = max(
                    _rfuzz.token_set_ratio(norm, c.get('full_name_norm', '')),
                    _rfuzz.token_set_ratio(norm, c.get('reversed_name_norm', '')),
                )
                if s > best_score:
                    best_score, best_cand = s, c
            if best_score >= 75:
                return best_cand, best_score
        return None, 0.0

    def _is_same_student(r1, r2):
        """Return True if two peek results look like the same person."""
        c1 = r1.get('candidate_number', '')
        c2 = r2.get('candidate_number', '')
        if c1 and c2:
            return c1 == c2
        n1 = _nn(r1.get('name', ''))
        n2 = _nn(r2.get('name', ''))
        if n1 and n2:
            return _rfuzz.token_set_ratio(n1, n2) >= 80
        return False

    doc = fitz.open(pdf_path)
    n_pages = len(doc)
    _slack = max(3, min(forward_limit, 10))

    # ── Build boundaries ─────────────────────────────────────────────────────
    if pages_per_paper > 0:
        log(f'[Lined] adaptive boundary scan every {pages_per_paper} pages, '
            f'slack={_slack}…')
        boundaries = []   # list of (start_page, peek_result)
        expected   = 0
        prev_result = None

        while expected < n_pages:
            r = _peek(expected, doc)
            is_new = (
                prev_result is None or
                (not _is_same_student(r, prev_result) and
                 (r['name'] or r['candidate_number']))
            )

            if not is_new and boundaries:
                reason = 'same student or blank' if (r['name'] or r['candidate_number']) \
                         else 'nothing extracted (blank/spare sheet)'
                log(f'  ⚠ Page {expected+1}: {reason} — '
                    f'scanning up to {_slack} pages ahead…', 'warn')
                found_page, found_result = None, {}
                for _off in range(1, _slack + 1):
                    _pi = expected + _off
                    if _pi >= n_pages:
                        break
                    _r2 = _peek(_pi, doc)
                    if (_r2['name'] or _r2['candidate_number']) and \
                       not _is_same_student(_r2, prev_result):
                        found_page, found_result = _pi, _r2
                        log(f'  → New student at page {_pi+1} '
                            f'(name={_r2["name"]!r}).', 'warn')
                        break

                if found_page is not None:
                    boundaries.append((found_page, found_result))
                    prev_result = found_result
                    expected    = found_page + pages_per_paper
                else:
                    log(f'  ⚠ Could not find new student within {_slack} pages of '
                        f'page {expected+1}; using arithmetic boundary.', 'warn')
                    boundaries.append((expected, r))
                    prev_result = r if (r['name'] or r['candidate_number']) else prev_result
                    expected   += pages_per_paper
            else:
                boundaries.append((expected, r))
                prev_result = r if (r['name'] or r['candidate_number']) else prev_result
                expected   += pages_per_paper

        scripts = []
        for idx, (start, peek_r) in enumerate(boundaries):
            real_end = (boundaries[idx + 1][0] - 1) if idx + 1 < len(boundaries) else n_pages - 1
            scripts.append({
                'student_index':           idx,
                'start_page':              start,
                'end_page':                real_end,
                'page_numbers':            list(range(start, real_end + 1)),
                'detected_name':           peek_r.get('name') or None,
                'detected_cnum':           peek_r.get('candidate_number') or None,
                'assigned_candidate_idx':  None,
                'assignment_confidence':   0.0,
            })

    else:
        # ── Full scan: every page ─────────────────────────────────────────
        log(f'[Lined] full-page scan ({n_pages} pages)…')
        _put(q, 'progress', {'page_done': 0, 'pages_total': n_pages})
        page_results = []
        for pi in range(n_pages):
            page_results.append(_peek(pi, doc))
            _put(q, 'progress', {'page_done': pi + 1, 'pages_total': n_pages})

        # Group consecutive pages by student
        scripts = []
        for pi, r in enumerate(page_results):
            has_id = bool(r['name'] or r['candidate_number'])
            starts_new = has_id and (
                not scripts or not _is_same_student(r, {
                    'name':             scripts[-1].get('detected_name', ''),
                    'candidate_number': scripts[-1].get('detected_cnum', ''),
                })
            )
            if starts_new or not scripts:
                scripts.append({
                    'student_index':           len(scripts),
                    'start_page':              pi,
                    'end_page':                pi,
                    'page_numbers':            [pi],
                    'detected_name':           r['name'] or None,
                    'detected_cnum':           r['candidate_number'] or None,
                    'assigned_candidate_idx':  None,
                    'assignment_confidence':   0.0,
                })
            else:
                scripts[-1]['end_page'] = pi
                scripts[-1]['page_numbers'].append(pi)
                # Fill in name/cnum if the first page of this script had nothing
                if not scripts[-1]['detected_name'] and r['name']:
                    scripts[-1]['detected_name'] = r['name']
                if not scripts[-1]['detected_cnum'] and r['candidate_number']:
                    scripts[-1]['detected_cnum'] = r['candidate_number']

    doc.close()

    if not scripts:
        w = 'No scripts detected from lined-paper scan.'
        warnings.append(w)
        log(f'⚠ {w}', 'warn')
        return [], [], warnings

    log(f'[Lined] {len(scripts)} script(s) detected — matching to candidates…')

    # ── Match each script to a candidate ─────────────────────────────────────
    matches = []
    for s in scripts:
        name  = s.get('detected_name') or ''
        cnum  = s.get('detected_cnum') or ''
        cand, score = _match_candidate(name, cnum)
        log(f'  Script {s["student_index"]+1} (page {s["start_page"]+1}): '
            f'name={name!r} cnum={cnum!r} → '
            f'{cand["full_name"] if cand else "NO MATCH"} ({score:.0f}%)')

        if cand:
            s['assigned_candidate_idx'] = candidates.index(cand)
            s['assignment_confidence']  = score
            status = 'OK'
            cs_mismatch = False
        else:
            status = 'REVIEW_REQUIRED'
            cs_mismatch = True
            msg = (f'⚠ NO MATCH (page {s["start_page"]+1}): '
                   f'name "{name}" / cnum "{cnum}" did not match any candidate.')
            log(msg, 'error')
            warnings.append(msg)

        match = {
            'student_index':          s['student_index'],
            'start_page':             s['start_page'],
            'end_page':               s['end_page'],
            'page_numbers':           s['page_numbers'],
            'detected_name':          name,
            'full_name':              cand['full_name'] if cand else '',
            'matched_forename':       cand.get('forename', '') if cand else '',
            'matched_surname':        cand.get('surname', '') if cand else '',
            'candidate_number':       cand.get('candidate_number', '') if cand else cnum,
            'school_code':            cand.get('school_code', '') if cand else '',
            'form':                   cand.get('form', '') if cand else '',
            'match_confidence':       round(score, 1),
            'status':                 status,
            'cs_mismatch':            cs_mismatch,
            'review_folder':          status == 'REVIEW_REQUIRED',
            'assigned_candidate_idx': s['assigned_candidate_idx'],
        }
        matches.append(match)

    generate_filenames(matches, filename_template, exam_unit, exam_tier, exam_centre, normalise_names)
    return scripts, matches, warnings


def _process_order_path(
    pdf_path, candidates,
    matching_mode, filename_template,
    exam_unit, exam_tier, exam_centre,
    openai_key, normalise_names, warnings, log, q,
):
    log('Mode: full-page AI scan + keyword detection…')
    log('Running AI scan on every page…')
    ai_counter = [0]
    pages = _full_ocr_with_progress(pdf_path, openai_key, ai_counter, log, q)
    if not pages:
        return [], [], warnings

    log('Detecting student script boundaries by keyword…')
    scripts = detect_student_scripts(pages)

    if not scripts:
        w = 'No cover pages detected. Treating the entire PDF as one script.'
        warnings.append(w)
        log(f'⚠ {w}', 'warn')
        scripts = [{
            'student_index': 0,
            'start_page':    0,
            'end_page':      len(pages) - 1,
            'page_numbers':  list(range(len(pages))),
            'ocr_text':      pages[0]['ocr_text'],
            'detected_name': None,
        }]
    else:
        log(f'Found {len(scripts)} script(s).')

    for script in scripts:
        first_text = script.get('ocr_text', '')
        if not script.get('detected_name'):
            script['detected_name'] = extract_name(first_text)

    if candidates and matching_mode == 'order' and len(scripts) != len(candidates):
        w = (f'Script count ({len(scripts)}) ≠ candidate count ({len(candidates)}) '
             f'— results may be mis-assigned.')
        warnings.append(w)
        log(f'⚠ {w}', 'warn')

    log(f'Matching {len(scripts)} script(s) to candidates (mode: {matching_mode})…')
    matches = match_scripts_to_candidates(scripts, candidates, matching_mode)
    for m in matches:
        status = m.get('status', '')
        name   = m.get('full_name') or m.get('detected_name') or 'Unknown'
        log(f'  Script {m["student_index"]+1}: {name}  [{status}]')

    generate_filenames(matches, filename_template, exam_unit, exam_tier, exam_centre, normalise_names)
    return scripts, matches, warnings


# ── Instrumented wrappers ─────────────────────────────────────────────────────

def _header_ocr_with_progress(
    pdf_path, header_pct,
    pages_per_paper, forward_limit, openai_key, candidates, ai_counter, log, q,
):
    """
    Extract header text from PDF pages using OpenAI vision (+ PyMuPDF for
    digital/text PDFs).  No local OCR engine required.

    pages_per_paper == 0  → scan every page.
    pages_per_paper  > 0  → smart scan: only expected cover pages, with a
                            forward-only search of up to +forward_limit pages.
    """
    import fitz
    from core.pdf_processor import _MIN_PYMUPDF_TEXT, _render_page, _crop_top
    from core.page_classifier import assign_pages_to_candidates as _apc

    try:
        doc = fitz.open(pdf_path)
    except Exception as exc:
        raise ValueError(f'Could not open PDF: {exc}') from exc

    n = len(doc)

    def _ocr_one(page_num: int, fast_mode: bool = False) -> tuple:
        """
        Returns (header_text: str, is_scanned: bool).
        Uses PyMuPDF text first; falls back to OpenAI vision.
        fast_mode: if OpenAI finds nothing, trust it and skip further work.
        """
        page         = doc[page_num]
        pymupdf_text = page.get_text().strip()
        if len(pymupdf_text) >= _MIN_PYMUPDF_TEXT:
            return pymupdf_text, False

        if not openai_key:
            return '', True   # no key, no text-layer → can't read this page

        image = _render_page(page, 200)
        wider = _crop_top(image, max(header_pct, 0.35))

        try:
            ai_name = extract_name_openai(wider, openai_key)
            ai_counter[0] += 1
            _put(q, 'ai_call', {'total': ai_counter[0]})
            if ai_name:
                log(f'    [AI]  page {page_num+1}: "{ai_name}"')
                return f'Name: {ai_name}\n', True
            elif fast_mode:
                return '', True          # AI confirmed no name here
            else:
                return '', True          # no name found, treat as continuation
        except Exception as ai_exc:
            log(f'    ⚠ OpenAI error (page {page_num+1}): {ai_exc}', 'warn')
            return '', True

    def _matches_candidate(header_text: str, page_num: int) -> bool:
        if not header_text.strip():
            return False
        if not candidates:
            return True
        tmp = _apc([{'page_number': page_num, 'header_text': header_text,
                     'is_scanned': True}], candidates)
        return tmp[0]['candidate_idx'] is not None

    all_results = [
        {'page_number': p, 'header_text': '', 'is_scanned': True}
        for p in range(n)
    ]

    if pages_per_paper <= 0:
        for i in range(n):
            log(f'  AI scan — page {i+1}/{n}…')
            _put(q, 'progress', {'page_done': i + 1, 'pages_total': n})
            text, is_scanned = _ocr_one(i)
            all_results[i] = {'page_number': i, 'header_text': text,
                               'is_scanned': is_scanned}
    else:
        expected_covers = list(range(0, n, pages_per_paper))
        n_covers        = len(expected_covers)
        log(f'  Examining {n_covers} expected cover pages '
            f'(every {pages_per_paper} pages); forward-search up to +{forward_limit}.')

        for ci, exp_p in enumerate(expected_covers):
            _put(q, 'progress', {'page_done': ci + 1, 'pages_total': n_covers})
            log(f'  Cover {ci+1}/{n_covers} — expected at page {exp_p+1}…')

            search_order = [exp_p + delta for delta in range(forward_limit + 1)
                            if exp_p + delta < n]

            found = False
            for page_num in search_order:
                # If we already have text for this page from a previous iteration, use it
                if all_results[page_num]['header_text']:
                    found = True
                    break

                text, is_scanned = _ocr_one(page_num, fast_mode=True)
                all_results[page_num] = {
                    'page_number': page_num,
                    'header_text': text,
                    'is_scanned':  is_scanned,
                }

                if text.strip():
                    if page_num != exp_p:
                        log(f'    → Cover found at page {page_num+1} '
                            f'(+{page_num - exp_p} from expected {exp_p+1})', 'warn')
                    found = True
                    break

            if not found:
                log(f'  ⚠ No name detected within {forward_limit} page(s) of '
                    f'expected cover (page {exp_p+1}) — script will be split at '
                    f'fixed boundary and flagged for review.', 'warn')

        skipped = sum(1 for r in all_results if not r['header_text'])
        log(f'  Skipped {skipped}/{n} continuation pages ({ai_counter[0]} AI call(s) made).')

    doc.close()
    return all_results


def _full_ocr_with_progress(pdf_path, openai_key, ai_counter, log, q):
    """Scan every page with PyMuPDF text layer, falling back to OpenAI vision."""
    import fitz
    from core.pdf_processor import _MIN_PYMUPDF_TEXT, _render_page

    try:
        doc = fitz.open(pdf_path)
    except Exception as exc:
        raise ValueError(f'Could not open PDF: {exc}') from exc

    n = len(doc)
    pages = []
    for i in range(n):
        log(f'  AI scan — page {i+1}/{n}…')
        _put(q, 'progress', {'page_done': i + 1, 'pages_total': n})

        page         = doc[i]
        pymupdf_text = page.get_text().strip()
        if len(pymupdf_text) >= _MIN_PYMUPDF_TEXT:
            ocr_text = pymupdf_text
        else:
            # Digital text not available — use OpenAI to read the whole page
            try:
                image    = _render_page(page, 150)
                ocr_text = extract_name_openai(image, openai_key) or ''
                ai_counter[0] += 1
                _put(q, 'ai_call', {'total': ai_counter[0]})
            except Exception:
                ocr_text = ''

        pages.append({'page_number': i, 'ocr_text': ocr_text})

    doc.close()
    return pages


# ── Helpers ───────────────────────────────────────────────────────────────────

def _build_matches_from_assignments(scripts: list, candidates: list) -> list:
    """Build match records when scripts already carry candidate assignments."""
    matches = []
    for script in scripts:
        cand_idx   = script.get('assigned_candidate_idx')
        confidence = script.get('assignment_confidence', 0.0)
        cs_mismatch = script.get('cs_mismatch', False)

        base = {
            'student_index':  script['student_index'],
            'start_page':     script['start_page'],
            'end_page':       script['end_page'],
            'page_numbers':   script.get('page_numbers', []),
            'detected_name':  script.get('detected_name') or '',
            'output_filename': '',
            'review_folder':  False,
            'cs_mismatch':    cs_mismatch,
            # Raw AI-extracted coversheet fields (preserved for review page)
            'cs_forename':          script.get('cs_forename', ''),
            'cs_surname':           script.get('cs_surname', ''),
            'cs_candidate_number':  script.get('cs_candidate_number', ''),
            'cs_form':              script.get('cs_form', ''),
        }

        if cand_idx is not None and cand_idx < len(candidates):
            cand = candidates[cand_idx]
            # Always use candidate list for names (more accurate spelling).
            # Use AI coversheet fields only for candidate_number and form
            # when the candidate record doesn't have them.
            forename = cand.get('forename', '')
            surname  = cand.get('surname', '')
            cand_num = cand.get('candidate_number', '') or script.get('cs_candidate_number', '')
            form     = cand.get('form', '') or script.get('cs_form', '')
            cs_mismatch    = script.get('cs_mismatch', False)
            cs_name_ext    = script.get('cs_name_extended', False)
            cs_needs_review = script.get('cs_needs_review', False)
            if cs_needs_review:
                status = 'REVIEW_REQUIRED'   # number/name mismatch, send to review folder
            elif cs_mismatch:
                status = 'REVIEW_REQUIRED'
            elif cs_name_ext:
                status = 'REVIEW_NAME_EXTENDED'
            elif confidence == 85.0:
                status = 'REVIEW_OCR_CORRECTION'  # auto digit-fix, needs human verify
            elif confidence >= 88:
                status = 'OK'
            else:
                status = 'REVIEW_LOW_CONFIDENCE'
            base.update({
                'matched_forename': forename,
                'matched_surname':  surname,
                'full_name':        cand.get('full_name', ''),
                'candidate_number': cand_num,
                'school_code':      cand.get('school_code', ''),
                'uci':              cand.get('uci', ''),
                'form':             form,
                'year_group':       cand.get('year_group', ''),
                'match_method':     'name',
                'match_confidence': confidence,
                'status':           status,
            })
            # review_folder: hard failures + needs_review go to review_needed/
            # OCR correction + extended name stay in student_pdfs (amber row only)
            base['review_folder'] = status in ('REVIEW_REQUIRED', 'UNMATCHED',
                                               'NO_CANDIDATE_FILE', 'UNMATCHED_NO_CANDIDATE_ROW') \
                                    or script.get('cs_needs_review', False)
        else:
            base.update({
                'matched_forename': script.get('cs_forename', ''),
                'matched_surname':  script.get('cs_surname', ''),
                'full_name':        '',
                'candidate_number': script.get('cs_candidate_number', ''),
                'school_code':      '',
                'uci':              '',
                'form':             script.get('cs_form', ''),
                'year_group':       '',
                'match_method':     'unmatched',
                'match_confidence': 0.0,
                'status':           'REVIEW_REQUIRED',
                'review_folder':    True,
            })

        matches.append(base)
    return matches


# ── Review page ─────────────────────────────────────────────────────────────
@app.route('/review/<job_id>')
def review_page(job_id: str):
    try:
        uuid.UUID(job_id)
    except ValueError:
        return 'Invalid job ID.', 400

    state_path = JOBS_FOLDER / job_id / 'state.json'
    if not state_path.exists():
        return 'Review data not found. The job may have expired.', 404

    state      = json.loads(state_path.read_text())
    candidates, _ = load_saved_candidates()
    matches    = state.get('matches', [])
    review_count = sum(
        1 for m in matches
        if m.get('status') in ('REVIEW_REQUIRED', 'UNMATCHED',
                               'NO_CANDIDATE_FILE', 'UNMATCHED_NO_CANDIDATE_ROW')
    )
    return render_template(
        'review.html',
        job_id=job_id,
        matches=matches,
        candidates=candidates,
        pdf_filename=Path(state.get('pdf_path', '')).name,
        review_count=review_count,
    )


@app.route('/review/<job_id>/apply', methods=['POST'])
def review_apply(job_id: str):
    try:
        uuid.UUID(job_id)
    except ValueError:
        return jsonify({'error': 'Invalid job ID.'}), 400

    try:
        state_path = JOBS_FOLDER / job_id / 'state.json'
        if not state_path.exists():
            return jsonify({'error': 'State not found. Job may have expired.'}), 404

        state       = json.loads(state_path.read_text())
        corrections = (request.json or {}).get('corrections', [])
        merge_groups = (request.json or {}).get('merge_groups', [])
        candidates, _ = load_saved_candidates()
        cand_by_num = {str(c.get('candidate_number', '')).strip(): c for c in candidates}

        matches = state.get('matches', [])

        # ── Handle merge groups ───────────────────────────────────────────
        # merge_groups is a list of lists of student_index values, e.g. [[0, 3], [5, 7]]
        # For each group: combine all pages into the first entry, mark rest as _merge_skip.
        if merge_groups:
            match_by_idx = {m['student_index']: m for m in matches}
            for group in merge_groups:
                if len(group) < 2:
                    continue
                primary_idx = group[0]
                primary = match_by_idx.get(primary_idx)
                if primary is None:
                    continue
                # Collect pages from all group members in order
                merged_pages = list(primary.get('page_numbers') or
                                    list(range(primary.get('start_page', 0),
                                               primary.get('end_page', 0) + 1)))
                for secondary_idx in group[1:]:
                    sec = match_by_idx.get(secondary_idx)
                    if sec is None:
                        continue
                    sec_pages = list(sec.get('page_numbers') or
                                     list(range(sec.get('start_page', 0),
                                                sec.get('end_page', 0) + 1)))
                    merged_pages.extend(sec_pages)
                    sec['_skip'] = True
                primary['page_numbers'] = sorted(set(merged_pages))
                if primary['page_numbers']:
                    primary['start_page'] = primary['page_numbers'][0]
                    primary['end_page']   = primary['page_numbers'][-1]

        # Apply corrections indexed by student_index
        corr_map = {str(c['student_index']): c for c in corrections if 'student_index' in c}
        for m in matches:
            sidx = str(m.get('student_index', ''))
            if sidx not in corr_map:
                continue
            corr = corr_map[sidx]
            if corr.get('skip'):
                m['_skip'] = True
                continue
            cand_num = str(corr.get('candidate_number', '')).strip()
            if cand_num and cand_num in cand_by_num:
                c = cand_by_num[cand_num]
                m['matched_forename'] = c.get('forename', '')
                m['matched_surname']  = c.get('surname', '')
                m['full_name']        = c.get('full_name', '')
                m['candidate_number'] = cand_num
                m['school_code']      = c.get('school_code', '')
                m['form']             = c.get('form', '')
                m['status']           = 'OK'
                m['review_folder']    = False
                m['match_confidence'] = 100.0

        # Filter skipped
        active_matches = [m for m in matches if not m.get('_skip')]

        # Regenerate filenames
        generate_filenames(
            active_matches,
            state.get('filename_template', ''),
            state.get('exam_unit', ''),
            state.get('exam_tier', ''),
            state.get('exam_centre', ''),
            state.get('normalise_names', False),
        )

        # Apply custom filename overrides from review form
        for m in active_matches:
            sidx = str(m.get('student_index', ''))
            corr = corr_map.get(sidx, {})
            custom = corr.get('custom_filename', '').strip()
            if custom:
                if not custom.lower().endswith('.pdf'):
                    custom += '.pdf'
                m['output_filename'] = custom

        # Rebuild ZIP (scripts param unused by build_zip, pass active_matches only)
        output_dir = JOBS_FOLDER / job_id / 'output'
        output_dir.mkdir(exist_ok=True)
        build_zip(state['pdf_path'], [], active_matches, str(output_dir))

        return jsonify({'download_url': f'/download/{job_id}'})

    except Exception as exc:
        import traceback
        app.logger.error('review_apply error: %s', traceback.format_exc())
        return jsonify({'error': f'Server error: {exc}'}), 500


@app.route('/job/<job_id>/summary')
def job_summary(job_id: str):
    """Return the stored result summary for restoring the results panel."""
    try:
        uuid.UUID(job_id)
    except ValueError:
        return jsonify({'error': 'Invalid job ID.'}), 400

    state_path = JOBS_FOLDER / job_id / 'state.json'
    if not state_path.exists():
        return jsonify({'error': 'State not found.'}), 404

    state   = json.loads(state_path.read_text())
    matches = state.get('matches', [])
    review_count = sum(1 for m in matches if m.get('review_folder'))
    scripts_summary = [{
        'student_index':    m.get('student_index', ''),
        'detected_name':    m.get('detected_name', ''),
        'full_name':        m.get('full_name', ''),
        'candidate_number': m.get('candidate_number', ''),
        'output_filename':  m.get('output_filename', ''),
        'status':           m.get('status', ''),
        'match_confidence': m.get('match_confidence', 0),
        'start_page':       m.get('start_page', 0),
        'end_page':         m.get('end_page', 0),
        'review_folder':    m.get('review_folder', False),
        'cs_mismatch':      m.get('cs_mismatch', False),
    } for m in matches]

    return jsonify({
        'job_id':          job_id,
        'script_count':    len(matches),
        'review_count':    review_count,
        'warnings':        [],
        'scripts_summary': scripts_summary,
        'pdf_filename':    Path(state.get('pdf_path', '')).name,
    })


@app.route('/download/<job_id>')
def download(job_id: str):
    try:
        uuid.UUID(job_id)
    except ValueError:
        return jsonify({'error': 'Invalid job ID.'}), 400

    zip_path = JOBS_FOLDER / job_id / 'output' / 'scanned_exam_output.zip'
    if not zip_path.exists():
        return jsonify({'error': 'Result file not found. It may have expired.'}), 404

    return send_file(
        str(zip_path),
        as_attachment=True,
        download_name='scanned_exam_output.zip',
        mimetype='application/zip',
    )


# ── Entry point ───────────────────────────────────────────────────────────────

if __name__ == '__main__':
    # threaded=True required for concurrent SSE + upload requests
    app.run(debug=False, host='127.0.0.1', port=5000, threaded=True)
