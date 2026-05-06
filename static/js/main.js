/* -- Drop-zone behaviour -------------------------------------------------- */
function setupDropZone(dropZoneId, inputId, displayId) {
  const zone  = document.getElementById(dropZoneId);
  const input = document.getElementById(inputId);
  const label = document.getElementById(displayId);
  if (!zone || !input) return;
  zone.addEventListener('click', () => input.click());
  zone.addEventListener('keydown', (e) => {
    if (e.key === 'Enter' || e.key === ' ') { e.preventDefault(); input.click(); }
  });
  input.addEventListener('change', () => showFile(input, zone, label));
  zone.addEventListener('dragover', (e) => { e.preventDefault(); zone.classList.add('drag-over'); });
  zone.addEventListener('dragleave', () => zone.classList.remove('drag-over'));
  zone.addEventListener('drop', (e) => {
    e.preventDefault();
    zone.classList.remove('drag-over');
    if (e.dataTransfer.files.length) {
      const dt = new DataTransfer();
      dt.items.add(e.dataTransfer.files[0]);
      input.files = dt.files;
      showFile(input, zone, label);
    }
  });
}

function showFile(input, zone, label) {
  const file = input.files[0];
  if (!file) return;
  zone.classList.add('has-file');
  if (label) label.textContent = file.name;
}

/* -- Panel helpers --------------------------------------------------------- */
function showPanel(id) {
  ['upload-form', 'panel-processing', 'panel-results', 'panel-errors'].forEach((pid) => {
    const el = document.getElementById(pid);
    if (el) el.classList.toggle('hidden', pid !== id);
  });
}

/* -- Log helpers ----------------------------------------------------------- */
function appendLog(msg, level) {
  const container = document.getElementById('log-lines');
  if (!container) return;
  const line = document.createElement('div');
  line.className = 'log-line ' + (level || 'info');
  const now = new Date();
  const ts  = String(now.getMinutes()).padStart(2,'0') + ':' + String(now.getSeconds()).padStart(2,'0');
  line.textContent = '[' + ts + '] ' + msg;
  container.appendChild(line);
  const box = document.getElementById('log-box');
  if (box) box.scrollTop = box.scrollHeight;
}

function copyLog() {
  const src = document.getElementById('result-log-lines') || document.getElementById('log-lines');
  if (!src) return;
  const text = Array.from(src.querySelectorAll('.log-line'))
    .map(el => el.textContent).join('\n');
  navigator.clipboard.writeText(text).then(() => {
    // Brief visual feedback on whichever copy button was clicked
    document.querySelectorAll('[onclick="copyLog()"]').forEach(btn => {
      const orig = btn.textContent;
      btn.textContent = 'Copied!';
      btn.style.color = '#16a34a';
      setTimeout(() => { btn.textContent = orig; btn.style.color = ''; }, 1500);
    });
  }).catch(() => {
    // Fallback: select text in a textarea
    const ta = document.createElement('textarea');
    ta.value = text;
    ta.style.position = 'fixed'; ta.style.opacity = '0';
    document.body.appendChild(ta); ta.select();
    document.execCommand('copy');
    document.body.removeChild(ta);
  });
}

function setProgress(done, total) {
  const wrap  = document.getElementById('progress-wrap');
  const bar   = document.getElementById('progress-bar');
  const label = document.getElementById('progress-label');
  if (!wrap || !bar || !label) return;
  wrap.classList.remove('hidden');
  const pct = total > 0 ? Math.round((done / total) * 100) : 0;
  bar.style.setProperty('--progress', pct + '%');
  label.textContent = done + ' / ' + total + ' pages';
}

/* -- API key persistence --------------------------------------------------- */
const KEY_STORAGE = 'openai_api_key';

function loadSavedKey() {
  const saved = localStorage.getItem(KEY_STORAGE);
  const input = document.getElementById('openai_key');
  const hint  = document.getElementById('key-saved-hint');
  if (!input || !hint) return;
  if (saved) { input.value = saved; hint.style.display = ''; }
  else        { hint.style.display = 'none'; }
}

function saveKey(value) {
  if (value) localStorage.setItem(KEY_STORAGE, value);
  else        localStorage.removeItem(KEY_STORAGE);
  loadSavedKey();
}

/* -- Exam settings persistence (/api/settings) ----------------------------- */
const EXAM_SETTING_KEYS = ['exam_unit', 'exam_tier', 'exam_centre'];

async function loadExamSettings() {
  try {
    const resp = await fetch('/api/settings');
    if (!resp.ok) return;
    const data = await resp.json();
    EXAM_SETTING_KEYS.forEach((k) => {
      const el = document.getElementById(k);
      if (el && data[k] != null) el.value = data[k];
    });
  } catch { /* non-critical */ }
}

async function saveExamSettings() {
  const payload = {};
  EXAM_SETTING_KEYS.forEach((k) => {
    const el = document.getElementById(k);
    if (el) payload[k] = el.value.trim();
  });
  try {
    await fetch('/api/settings', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(payload),
    });
  } catch { /* non-critical */ }
}

/* -- Saved candidates status ----------------------------------------------- */
async function loadSavedCandidates() {
  try {
    const resp = await fetch('/api/candidates');
    if (!resp.ok) return;
    const data = await resp.json();
    if (data.candidates && data.candidates.length > 0) {
      const banner = document.getElementById('saved-cand-banner');
      const label  = document.getElementById('saved-cand-label');
      const area   = document.getElementById('candidate-upload-area');
      const hidden = document.getElementById('use_saved_candidates');
      if (!banner) return;
      const meta = data.meta || {};
      const src  = meta.source_filename || 'saved list';
      label.textContent = data.candidates.length + ' candidates from "' + src + '" (saved)';
      banner.classList.remove('hidden');
      area.classList.add('hidden');
      if (hidden) hidden.value = '1';
    }
  } catch { /* non-critical */ }
}

async function replaceCandidates() {
  const banner = document.getElementById('saved-cand-banner');
  const area   = document.getElementById('candidate-upload-area');
  const hidden = document.getElementById('use_saved_candidates');
  if (banner) banner.classList.add('hidden');
  if (area)   area.classList.remove('hidden');
  if (hidden) hidden.value = '0';
}

async function uploadCandidatesFile(file) {
  const fd = new FormData();
  fd.append('candidate_file', file);
  try {
    const resp = await fetch('/api/candidates', { method: 'POST', body: fd });
    const data = await resp.json();
    if (data.success) await loadSavedCandidates();
  } catch { /* non-critical */ }
}

/* -- History --------------------------------------------------------------- */
const STATUS_CLASS = {
  'OK':                         'status-ok',
  'REVIEW_LOW_CONFIDENCE':      'status-warn',
  'REVIEW_REQUIRED':            'status-warn',
  'REVIEW_NAME_EXTENDED':       'status-warn',
  'REVIEW_OCR_CORRECTION':      'status-warn',
  'REVIEW_COVERSHEET_MISMATCH': 'status-error',
};

async function loadHistory() {
  try {
    const resp = await fetch('/api/history');
    if (!resp.ok) return;
    const data = await resp.json();
    renderHistory(data.history || []);
  } catch { /* non-critical */ }
}

function renderHistory(rows) {
  const emptyEl = document.getElementById('history-empty');
  const wrapEl  = document.getElementById('history-table-wrap');
  const tbody   = document.getElementById('history-tbody');
  if (!emptyEl || !wrapEl || !tbody) return;
  if (!rows.length) {
    emptyEl.classList.remove('hidden');
    wrapEl.classList.add('hidden');
    return;
  }
  emptyEl.classList.add('hidden');
  wrapEl.classList.remove('hidden');
  tbody.innerHTML = rows.map((r) => {
    const cls = STATUS_CLASS[r.status] || 'status-warn';
    const mismatch = r.status === 'REVIEW_COVERSHEET_MISMATCH';
    const name = r.surname ? r.surname + ', ' + r.forename : (r.detected_name || '\u2014');
    return '<tr class="' + (mismatch ? 'row-mismatch' : '') + '">'
      + '<td>' + escHtml(r.processed_at || '') + '</td>'
      + '<td>' + escHtml(r.pdf_filename || '') + '</td>'
      + '<td>' + escHtml(name) + '</td>'
      + '<td>' + escHtml(r.detected_name || '\u2014') + '</td>'
      + '<td>' + escHtml(r.matched_name || r.surname || '\u2014') + '</td>'
      + '<td>' + escHtml(r.candidate_number || '\u2014') + '</td>'
      + '<td><code>' + escHtml(r.output_filename || '\u2014') + '</code></td>'
      + '<td>' + escHtml((r.end_page != null && r.start_page != null) ? String(r.end_page - r.start_page + 1) : '\u2014') + '</td>'
      + '<td><span class="status-badge ' + cls + '">' + escHtml(r.status || '?') + (mismatch ? ' \u26a0 Check PDF' : '') + '</span></td>'
      + '</tr>';
  }).join('');
}

async function clearHistory() {
  if (!confirm('Clear all processing history? This cannot be undone.')) return;
  try {
    await fetch('/api/history', { method: 'DELETE' });
    renderHistory([]);
  } catch { /* non-critical */ }
}

/* -- Scripts summary table (shown after job completes) -------------------- */
function renderScriptsSummary(scripts) {
  const container = document.getElementById('scripts-summary');
  if (!container) return;
  if (!scripts || !scripts.length) { container.classList.add('hidden'); return; }
  const rows = scripts.map((s) => {
    const cls = STATUS_CLASS[s.status] || 'status-warn';
    const mismatch = s.status === 'REVIEW_COVERSHEET_MISMATCH' || s.cs_mismatch;
    const matched = s.full_name || (s.matched_surname ? s.matched_surname + ', ' + s.matched_forename : '\u2014');
    return '<tr class="' + (mismatch ? 'row-mismatch' : '') + '">'
      + '<td>' + escHtml(s.detected_name || '\u2014') + '</td>'
      + '<td>' + escHtml(matched) + '</td>'
      + '<td>' + escHtml(s.candidate_number || '\u2014') + '</td>'
      + '<td><code>' + escHtml(s.output_filename || '\u2014') + '</code></td>'
      + '<td>p' + (s.start_page+1) + '\u2013p' + (s.end_page+1) + '</td>'
      + '<td><span class="status-badge ' + cls + '">' + escHtml(s.status || '?') + (mismatch ? ' \u26a0' : '') + '</span></td>'
      + '</tr>';
  }).join('');
  container.innerHTML = '<h3 class="summary-title">Script Summary</h3>'
    + '<div class="history-table-wrap"><table class="history-table">'
    + '<thead><tr><th>Detected name</th><th>Matched student</th><th>Cand #</th>'
    + '<th>Output filename</th><th>Pages</th><th>Status</th></tr></thead>'
    + '<tbody>' + rows + '</tbody></table></div>';
  container.classList.remove('hidden');
}

/* -- Form submission ------------------------------------------------------- */
async function handleSubmit(e) {
  e.preventDefault();
  const form     = document.getElementById('upload-form');
  const pdfInput = document.getElementById('pdf_file');
  if (!pdfInput.files.length) {
    alert('Please select a scanned exam PDF before submitting.');
    return;
  }
  const logLines = document.getElementById('log-lines');
  if (logLines) logLines.innerHTML = '';
  const progressWrap = document.getElementById('progress-wrap');
  if (progressWrap) progressWrap.classList.add('hidden');

  const keyInput = document.getElementById('openai_key');
  if (keyInput) saveKey(keyInput.value.trim());
  await saveExamSettings();

  const candInput = document.getElementById('candidate_file');
  if (candInput && candInput.files.length) {
    await uploadCandidatesFile(candInput.files[0]);
  }

  // Reset AI call counter
  const aiCount = document.getElementById('ai-call-count');
  const aiPlural = document.getElementById('ai-call-plural');
  if (aiCount) aiCount.textContent = '0';
  if (aiPlural) aiPlural.textContent = '';

  showPanel('panel-processing');

  let jobId;
  try {
    const resp = await fetch('/process', { method: 'POST', body: new FormData(form) });
    const data = await resp.json();
    if (!resp.ok || !data.success) {
      showErrors(data.errors || ['Submission failed.'], data.warnings);
      return;
    }
    jobId = data.job_id;
  } catch {
    showErrors(['Network error - could not reach the server. Please try again.']);
    return;
  }

  appendLog('Job started (id: ' + jobId.slice(0,8) + '...)');

  const es = new EventSource('/stream/' + encodeURIComponent(jobId));

  es.addEventListener('log', (ev) => {
    try { const d = JSON.parse(ev.data); appendLog(d.msg, d.level || 'info'); }
    catch { appendLog(ev.data); }
  });

  es.addEventListener('ai_call', (ev) => {
    const countEl  = document.getElementById('ai-call-count');
    const pluralEl = document.getElementById('ai-call-plural');
    if (!countEl) return;
    try {
      const d = JSON.parse(ev.data);
      const n = d.total || 0;
      countEl.textContent  = n;
      if (pluralEl) pluralEl.textContent = n === 1 ? '' : 's';
    } catch { /* ignore */ }
  });

  es.addEventListener('progress', (ev) => {
    try { const d = JSON.parse(ev.data); if (d.pages_total) setProgress(d.page_done || 0, d.pages_total); }
    catch { /* ignore */ }
  });

  es.addEventListener('complete', (ev) => {
    es.close();
    try {
      const d = JSON.parse(ev.data);
      appendLog('Processing complete.', 'info');
      // Copy live log into the results panel log box before switching panels
      const srcLines  = document.getElementById('log-lines');
      const destLines = document.getElementById('result-log-lines');
      if (srcLines && destLines) destLines.innerHTML = srcLines.innerHTML;
      showResults(Object.assign({}, d, { job_id: jobId }));
      loadHistory();
    } catch {
      showErrors(['Processing finished but the result could not be parsed.']);
    }
  });

  es.addEventListener('error', (ev) => {
    es.close();
    let errors = ['Processing failed. See the log above for details.'];
    try { const d = JSON.parse(ev.data); if (d.errors) errors = d.errors; } catch { /* use default */ }
    appendLog('ERROR: ' + errors[0], 'error');
    showErrors(errors);
  });

  es.onerror = () => {
    if (es.readyState === EventSource.CLOSED) appendLog('Connection closed unexpectedly.', 'error');
  };
}

/* -- Results / errors ----------------------------------------------------- */
function showErrors(errors) {
  const list = document.getElementById('errors-list');
  list.innerHTML = errors.map((e) => '<li>' + escHtml(e) + '</li>').join('');
  showPanel('panel-errors');
}

function showResults(data) {
  const statsEl = document.getElementById('result-stats');
  let stats = 'Detected <strong>' + data.script_count + '</strong> student script(s).';
  if (data.review_count > 0) stats += ' <strong>' + data.review_count + '</strong> flagged for review.';
  if (data.ocr_engine && data.ocr_engine !== 'none') stats += ' OCR engine: <strong>' + escHtml(data.ocr_engine) + '</strong>.';
  statsEl.innerHTML = stats;

  const warningsBlock = document.getElementById('warnings-block');
  const warningsList  = document.getElementById('warnings-list');
  if (data.warnings && data.warnings.length) {
    warningsList.innerHTML = data.warnings.map((w) => '<li>' + escHtml(w) + '</li>').join('');
    warningsBlock.classList.remove('hidden');
  } else {
    warningsBlock.classList.add('hidden');
  }

  renderScriptsSummary(data.scripts_summary || []);
  document.getElementById('download-link').href = '/download/' + encodeURIComponent(data.job_id);
  document.getElementById('review-link').href    = '/review/'   + encodeURIComponent(data.job_id);
  showPanel('panel-results');
}

function resetForm() {
  document.getElementById('upload-form').reset();
  document.querySelectorAll('.drop-zone').forEach((z) => z.classList.remove('has-file', 'drag-over'));
  ['pdf-name', 'candidate-name'].forEach((id) => {
    const el = document.getElementById(id);
    if (el) el.textContent = '';
  });
  showPanel('upload-form');
}

function escHtml(str) {
  return String(str)
    .replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;')
    .replace(/"/g, '&quot;').replace(/'/g, '&#39;');
}

document.addEventListener('DOMContentLoaded', () => {
  setupDropZone('pdf-drop-zone',       'pdf_file',       'pdf-name');
  setupDropZone('candidate-drop-zone', 'candidate_file', 'candidate-name');
  document.getElementById('upload-form').addEventListener('submit', handleSubmit);
  document.getElementById('btn-try-again').addEventListener('click', resetForm);
  document.getElementById('btn-process-another').addEventListener('click', resetForm);

  // Rotate the ▶ arrow when the log details panel is toggled
  const logDetails = document.getElementById('result-log-details');
  const logArrow   = document.getElementById('result-log-arrow');
  if (logDetails && logArrow) {
    logDetails.addEventListener('toggle', () => {
      logArrow.style.transform = logDetails.open ? 'rotate(90deg)' : '';
      if (logDetails.open) {
        const box = document.getElementById('result-log-box');
        if (box) box.scrollTop = box.scrollHeight;
      }
    });
  }

  // Auto-set name region when coversheet mode changes; show/hide varcs-panel
  document.querySelectorAll('input[name="coversheet_mode"]').forEach((radio) => {
    radio.addEventListener('change', () => {
      const sel = document.getElementById('name_region_pct');
      const varcsPanel = document.getElementById('varcs-panel');
      if (radio.value === '2' && radio.checked) {
        if (sel) sel.value = '0.70';
        if (varcsPanel) varcsPanel.style.display = 'block';
      } else {
        if (varcsPanel) varcsPanel.style.display = 'none';
        if (radio.value === '1' && radio.checked) {
          if (sel) sel.value = '0.70';
        } else if (radio.value === '3' && radio.checked) {
          // Lined paper: 20% header scan is fine; no special panel needed
          if (sel) sel.value = '0.20';
        } else if (radio.value === '0' && radio.checked) {
          if (sel) sel.value = '0.20';
        }
      }
    });
  });

  loadSavedKey();
  loadExamSettings();
  loadSavedCandidates();
  loadHistory();

  // Restore results panel when returning from /review page
  const urlParams = new URLSearchParams(window.location.search);
  const restoreJob = urlParams.get('job');
  if (restoreJob) {
    fetch('/job/' + encodeURIComponent(restoreJob) + '/summary')
      .then(r => r.ok ? r.json() : null)
      .then(data => {
        if (data && data.job_id) {
          showResults(data);
          // Clean the URL without reloading
          history.replaceState(null, '', '/');
        }
      })
      .catch(() => {});
  }

  const clearLink = document.getElementById('clear-saved-key');
  if (clearLink) {
    clearLink.addEventListener('click', (e) => {
      e.preventDefault();
      saveKey('');
      const input = document.getElementById('openai_key');
      if (input) { input.value = ''; input.focus(); }
    });
  }

  const replaceBtn = document.getElementById('btn-replace-candidates');
  if (replaceBtn) replaceBtn.addEventListener('click', replaceCandidates);

  const clearHistBtn = document.getElementById('btn-clear-history');
  if (clearHistBtn) clearHistBtn.addEventListener('click', clearHistory);
});

async function detectCoversheets() {
  const pdfInput = document.getElementById('pdf_file');
  if (!pdfInput || !pdfInput.files.length) {
    alert('Please select the exam PDF first (Step 2 above).');
    return;
  }
  const btn = document.getElementById('btn-detect-cs');
  const res = document.getElementById('varcs-detect-result');
  const keywords = (document.getElementById('varcs-keywords') || {}).value || '';
  btn.disabled = true;
  btn.textContent = 'Scanning…';
  res.style.display = 'block';
  res.textContent = 'Scanning PDF for cover sheet pages…';
  res.style.color = '#374151';
  const form = new FormData();
  form.append('pdf_file', pdfInput.files[0]);
  form.append('keywords', keywords);
  try {
    const resp = await fetch('/api/detect_coversheets', { method: 'POST', body: form });
    const data = await resp.json();
    if (!resp.ok || data.error) {
      res.textContent = 'Error: ' + (data.error || 'Unknown error');
      res.style.color = '#b91c1c';
      return;
    }
    const pages = data.pages || [];
    if (data.scanned) {
      res.textContent = data.warning || 'PDF is scanned — auto-detect requires a text layer.';
      res.style.color = '#92400e';  // amber
      // Offer to open the page viewer so the user can identify pages visually
      openPdfViewer();
    } else if (!pages.length) {
      res.textContent = data.hint
        || 'No pages found matching those keywords. Try updating the keywords field, then retry.';
      res.style.color = '#374151';
    } else {
      const nums = pages.map(p => p.page).join(', ');
      const csInput = document.getElementById('coversheet_pages');
      if (csInput) csInput.value = nums;
      res.textContent = `Found ${pages.length} cover sheet(s) on page(s): ${nums} `
                      + `(of ${data.total_pages} total). Edit if needed before processing.`;
      res.style.color = '#166534';
    }
  } catch (err) {
    res.textContent = 'Network error: ' + err.message;
    res.style.color = '#b91c1c';
  } finally {
    btn.disabled = false;
    btn.textContent = 'Auto-detect from PDF';
  }
}

// ─────────────────────────────────────────────────────────────────────────────
// PDF Page Viewer
// ─────────────────────────────────────────────────────────────────────────────
(function () {
  // State
  let _token      = null;
  let _totalPages = 0;
  let _curPage    = 0;   // 0-indexed
  let _marked     = new Set();
  let _loading    = false;

  // Element shortcuts (resolved lazily so the modal exists when called)
  const el = id => document.getElementById(id);

  function _updateMarkBtn() {
    const btn = el('pv-mark-btn');
    if (!btn) return;
    const p1 = _curPage + 1;
    if (_marked.has(p1)) {
      btn.textContent = `✓ Unmark page ${p1}`;
      btn.style.background = '#dcfce7';
      btn.style.borderColor = '#16a34a';
      btn.style.color = '#166534';
    } else {
      btn.textContent = `Mark page ${p1} as cover sheet start`;
      btn.style.background = '';
      btn.style.borderColor = '';
      btn.style.color = '';
    }
  }

  function _updateMarkedList() {
    const span = el('pv-marked-list');
    if (!span) return;
    const sorted = Array.from(_marked).sort((a, b) => a - b);
    span.innerHTML = sorted.length
      ? `Marked pages: <strong>${sorted.join(', ')}</strong>`
      : 'Marked pages: <em>none</em>';
  }

  function _updateNav() {
    const info = el('pv-page-info');
    if (info) info.textContent = _totalPages ? `Page ${_curPage + 1} of ${_totalPages}` : '—';
    const prev = el('pv-prev'); if (prev) prev.disabled = _curPage <= 0;
    const next = el('pv-next'); if (next) next.disabled = _curPage >= _totalPages - 1;
    const inp  = el('pv-goto'); if (inp)  inp.value = _curPage + 1;
  }

  async function _loadPage(idx) {
    if (!_token || _loading) return;
    if (idx < 0 || idx >= _totalPages) return;
    _curPage = idx;
    _loading = true;
    const ld = el('pv-loading'); if (ld) ld.style.display = 'inline';
    _updateNav();
    _updateMarkBtn();

    const img = el('pv-img');
    // Use a cache-busting token embedded in the URL path (the token itself is unique per upload)
    if (img) {
      img.style.opacity = '0.4';
      img.src = `/api/pdf_preview_page/${_token}/${idx}`;
      img.onload  = () => { img.style.opacity = '1'; _loading = false; if (ld) ld.style.display = 'none'; };
      img.onerror = () => { img.style.opacity = '1'; _loading = false; if (ld) ld.style.display = 'none'; };
    } else {
      _loading = false;
      if (ld) ld.style.display = 'none';
    }
  }

  function _open() {
    const overlay = el('pdf-viewer-overlay');
    if (!overlay) return;
    overlay.style.display = 'flex';
    document.body.style.overflow = 'hidden';
    el('pv-goto') && (el('pv-goto').max = _totalPages);
    _updateNav();
    _updateMarkBtn();
    _updateMarkedList();
  }

  function _close() {
    const overlay = el('pdf-viewer-overlay');
    if (overlay) overlay.style.display = 'none';
    document.body.style.overflow = '';
  }

  // Bind static button handlers once DOM is ready
  document.addEventListener('DOMContentLoaded', () => {
    el('pv-close')      ?.addEventListener('click', _close);
    el('pv-prev')       ?.addEventListener('click', () => _loadPage(_curPage - 1));
    el('pv-next')       ?.addEventListener('click', () => _loadPage(_curPage + 1));
    el('pv-goto-btn')   ?.addEventListener('click', () => {
      const v = parseInt(el('pv-goto')?.value, 10);
      if (!isNaN(v)) _loadPage(v - 1);
    });
    el('pv-goto')       ?.addEventListener('keydown', e => { if (e.key === 'Enter') { const v = parseInt(e.target.value, 10); if (!isNaN(v)) _loadPage(v - 1); } });
    el('pv-mark-btn')   ?.addEventListener('click', () => {
      const p1 = _curPage + 1;
      if (_marked.has(p1)) _marked.delete(p1); else _marked.add(p1);
      _updateMarkBtn();
      _updateMarkedList();
    });
    el('pv-clear-marks')?.addEventListener('click', () => { _marked.clear(); _updateMarkBtn(); _updateMarkedList(); });
    el('pv-apply-btn')  ?.addEventListener('click', () => {
      const sorted = Array.from(_marked).sort((a, b) => a - b);
      const inp = document.getElementById('coversheet_pages');
      if (inp) inp.value = sorted.join(', ');
      _close();
      // scroll coversheet_pages field into view so the user can confirm
      inp?.scrollIntoView({ behavior: 'smooth', block: 'center' });
    });

    // Close on overlay backdrop click
    el('pdf-viewer-overlay')?.addEventListener('click', e => {
      if (e.target === el('pdf-viewer-overlay')) _close();
    });

    // Keyboard: ← → navigate, Escape close
    document.addEventListener('keydown', e => {
      if (!el('pdf-viewer-overlay') || el('pdf-viewer-overlay').style.display === 'none') return;
      if (e.key === 'Escape')      { _close(); }
      else if (e.key === 'ArrowLeft')  { _loadPage(_curPage - 1); }
      else if (e.key === 'ArrowRight') { _loadPage(_curPage + 1); }
    });
  });

  // Expose the opener so the button in the form and detectCoversheets() can call it
  window.openPdfViewer = async function () {
    const pdfInput = document.getElementById('pdf_file');
    if (!pdfInput || !pdfInput.files.length) {
      alert('Please select the exam PDF first (Step 2 above).');
      return;
    }

    // If same file already uploaded, just re-open
    const currentFile = pdfInput.files[0];
    if (_token && _currentFileName === currentFile.name && _currentFileSize === currentFile.size) {
      _open();
      return;
    }

    // Upload the PDF to the server for page rendering
    _token = null;
    const btn = document.getElementById('btn-open-viewer');
    if (btn) { btn.disabled = true; btn.textContent = 'Uploading…'; }

    const form = new FormData();
    form.append('pdf_file', currentFile);

    try {
      const resp = await fetch('/api/pdf_preview_upload', { method: 'POST', body: form });
      const data = await resp.json();
      if (!resp.ok || data.error) {
        alert('Could not open viewer: ' + (data.error || 'Unknown error'));
        return;
      }
      _token       = data.token;
      _totalPages  = data.total_pages;
      _curPage     = 0;
      _marked      = new Set();
      window._currentFileName = currentFile.name;
      window._currentFileSize = currentFile.size;
      _open();
      _loadPage(0);
    } catch (err) {
      alert('Network error opening viewer: ' + err.message);
    } finally {
      if (btn) { btn.disabled = false; btn.textContent = '🔍 Browse Pages'; }
    }
  };

  // Internal tracking for same-file detection
  window._currentFileName = null;
  window._currentFileSize = null;
})();
