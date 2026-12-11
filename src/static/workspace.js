/**
 * workspace.js — CHaRM-AI "Belgelerim / My Documents"
 *
 * Users and guests ask questions about their own documents only. Here they upload PDF/DOCX
 * files or add one from a link, follow their processing, see the space they use and delete documents.
 *
 * Loaded only for users and guests (index.html), after app.js, whose helpers it uses:
 * t(), apiFetch(), readErrorMessage(), openConfirm(), showToast(), i18n, currentLang.
 * Document names come from users, so they are only ever written with textContent.
 */
(() => {
  'use strict';

  const overlay = document.getElementById('ws-overlay');
  if (!overlay) return;

  const $ = id => document.getElementById(id);
  const openBtn = $('ws-btn');
  const closeBtn = $('ws-close');
  const dropZone = $('ws-drop-zone');
  const fileInput = $('ws-file-input');
  const pickBtn = $('ws-file-pick-btn');
  const limitsEl = $('ws-limits');
  const uploadBox = $('ws-upload-progress');
  const uploadLabel = $('ws-upload-label');
  const uploadBar = $('ws-upload-bar');
  const linkForm = $('ws-link-form');
  const linkInput = $('ws-link-input');
  const linkBtn = $('ws-link-btn');
  const messagesEl = $('ws-messages');
  const storageText = $('ws-storage-text');
  const storageBar = $('ws-storage-bar');
  const chunksText = $('ws-chunks-text');
  const chunksBar = $('ws-chunks-bar');
  const docList = $('ws-doc-list');
  const docCount = $('ws-doc-count');
  const welcomeCard = $('ws-welcome');
  const welcomeDesc = $('ws-welcome-desc');
  const welcomeBtn = $('ws-welcome-btn');
  const confirmOverlay = $('confirm-overlay');

  const ALLOWED = ['.pdf', '.docx'];
  // How often the list is refreshed while documents are being processed
  const POLL_OPEN_MS = 1500;      // the window is open
  const POLL_CLOSED_MS = 4000;    // the window is closed: only to say when a document is ready
  const POLL_HIDDEN_MS = 15000;   // the browser tab is in the background

  let state = null;               // the last answer of GET /api/my-documents
  let lastStatus = new Map();     // document id -> status, to notice when one becomes ready or fails
  let pollTimer = null;
  let uploading = false;          // a file upload or a link download is running

  /* ── Helpers ─────────────────────────────────── */
  function fmt(key, values = {}) {
    return t(key).replace(/\{(\w+)\}/g, (match, name) => (name in values ? values[name] : match));
  }

  function locale() {
    return currentLang === 'en' ? 'en-US' : 'tr-TR';
  }

  function formatNumber(n) {
    return Number(n || 0).toLocaleString(locale());
  }

  function formatSize(bytes) {
    for (const [unit, size] of [['GB', 1024 ** 3], ['MB', 1024 ** 2], ['KB', 1024]]) {
      if (bytes >= size) {
        return `${(bytes / size).toLocaleString(locale(), { maximumFractionDigits: 1 })} ${unit}`;
      }
    }
    return bytes > 0 ? '1 KB' : '0 MB';
  }

  // Text for an error code from the server (or found here before uploading)
  function codeText(code, fallback) {
    return code && i18n[currentLang].dynamic[code] ? t(code) : (fallback || t('upload_failed'));
  }

  function el(tag, className, text) {
    const node = document.createElement(tag);
    if (className) node.className = className;
    if (text !== undefined) node.textContent = text;
    return node;
  }

  function icon(name) {
    const node = document.createElement('i');
    node.setAttribute('data-lucide', name);
    return node;
  }

  function refreshIcons() {
    if (window.lucide) lucide.createIcons();
  }

  function waiting(documents) {
    return documents.filter(d => d.status === 'queued' || d.status === 'processing');
  }

  /* ── Loading ─────────────────────────────────── */
  async function refresh() {
    clearTimeout(pollTimer);
    try {
      const resp = await apiFetch('/api/my-documents');
      if (resp.ok) {
        const data = await resp.json();
        announceChanges(data.documents);
        state = data;
        render();
      }
    } catch { /* tried again at the next poll */ }
    schedulePoll();
  }

  function schedulePoll() {
    clearTimeout(pollTimer);
    if (!state || waiting(state.documents).length === 0) return;
    const delay = document.hidden ? POLL_HIDDEN_MS
      : overlay.hasAttribute('hidden') ? POLL_CLOSED_MS : POLL_OPEN_MS;
    pollTimer = setTimeout(refresh, delay);
  }

  // Says when a document the user is waiting for becomes ready or fails
  function announceChanges(documents) {
    const seen = new Map();
    for (const doc of documents) {
      const before = lastStatus.get(doc.id);
      if ((before === 'queued' || before === 'processing') && before !== doc.status) {
        if (doc.status === 'ready') showToast(fmt('ws_doc_ready', { name: doc.name }), 5000);
        if (doc.status === 'failed') {
          showToast(fmt('ws_doc_failed', { name: doc.name, reason: codeText(doc.error, t('processing_failed')) }), 7000);
        }
      }
      seen.set(doc.id, doc.status);
    }
    lastStatus = seen;
  }

  /* ── Drawing ─────────────────────────────────── */
  function render() {
    renderWelcome();
    if (!state) return;
    const { documents, usage, quota } = state;

    limitsEl.textContent = fmt('ws_limits', { size: formatSize(quota.file_bytes) })
      + (quota.custom ? ` · ${t('ws_custom_quota')}` : '');
    storageText.textContent = fmt('ws_usage', { used: formatSize(usage.bytes), total: formatSize(quota.bytes) });
    chunksText.textContent = fmt('ws_usage', { used: formatNumber(usage.chunks), total: formatNumber(quota.chunks) });
    setBar(storageBar, usage.bytes / quota.bytes);
    setBar(chunksBar, usage.chunks / quota.chunks);

    docCount.textContent = fmt('ws_doc_count', { n: formatNumber(documents.length) });
    docList.replaceChildren(...(documents.length
      ? documents.map(renderDocument)
      : [el('li', 'doc-item ws-empty', t('ws_empty'))]));
    refreshIcons();
  }

  function setBar(bar, fraction) {
    const pct = Math.max(0, Math.min(1, fraction || 0)) * 100;
    bar.style.width = `${pct}%`;
    bar.classList.toggle('ws-bar-warn', pct >= 90);
  }

  function renderDocument(doc) {
    const li = el('li', `doc-item ws-doc ws-doc-${doc.status}`);
    li.appendChild(icon('file-text'));

    const main = el('div', 'ws-doc-main');
    if (doc.status === 'failed') {
      main.appendChild(el('span', 'doc-item-name', doc.name));   // its file is gone
    } else {
      const link = el('a', 'doc-item-name', doc.name);
      link.href = `/api/my-documents/${encodeURIComponent(doc.id)}/file`;
      link.target = '_blank';
      link.rel = 'noopener';
      link.title = t('ws_open');
      main.appendChild(link);
    }
    main.appendChild(el('span', 'ws-doc-meta', describe(doc)));
    li.appendChild(main);

    li.appendChild(el('span', `ws-status ws-status-${doc.status}`, statusText(doc)));

    const del = el('button', 'doc-delete-btn');
    del.type = 'button';
    del.title = t('delete_doc_btn');
    del.setAttribute('aria-label', `${t('ws_delete_title')}: ${doc.name}`);
    del.appendChild(icon('x'));
    del.addEventListener('click', e => {
      e.stopPropagation();
      confirmDelete(doc);
    });
    li.appendChild(del);
    return li;
  }

  function statusText(doc) {
    let text = t(`ws_status_${doc.status}`);
    if (doc.status === 'processing' && doc.progress && doc.progress.total) {
      text += ' ' + fmt('ws_percent', { pct: Math.floor(doc.progress.done / doc.progress.total * 100) });
    }
    return text;
  }

  function describe(doc) {
    if (doc.status === 'failed') return codeText(doc.error, t('processing_failed'));
    const parts = [formatSize(doc.size)];
    if (doc.status === 'ready') parts.push(fmt('ws_chunks', { n: formatNumber(doc.chunks) }));
    return parts.join(' · ');
  }

  // On the start page: until a document is ready, says what to do first
  function renderWelcome() {
    if (!welcomeCard) return;
    const documents = state ? state.documents : [];
    if (!state || documents.some(d => d.status === 'ready')) {
      welcomeCard.hidden = true;
      return;
    }
    welcomeDesc.textContent = waiting(documents).length ? t('ws_welcome_processing') : t('ws_welcome_empty');
    welcomeCard.hidden = false;
  }

  /* ── Window ──────────────────────────────────── */
  function open() {
    overlay.removeAttribute('hidden');
    refreshIcons();
    refresh();
  }

  function close() {
    overlay.setAttribute('hidden', '');
    schedulePoll();   // keeps checking, less often, while documents are processed
  }

  if (openBtn) openBtn.addEventListener('click', open);
  if (welcomeBtn) welcomeBtn.addEventListener('click', open);
  closeBtn.addEventListener('click', close);
  overlay.addEventListener('click', e => { if (e.target === overlay) close(); });
  document.addEventListener('keydown', e => {
    if (e.key !== 'Escape' || overlay.hasAttribute('hidden')) return;
    if (confirmOverlay && !confirmOverlay.hasAttribute('hidden')) return;   // the confirmation closes first
    close();
  });
  document.addEventListener('visibilitychange', () => { if (!document.hidden) schedulePoll(); });
  document.addEventListener('charm:language', render);

  /* ── Uploading ───────────────────────────────── */
  pickBtn.addEventListener('click', e => {
    e.stopPropagation();
    fileInput.click();
  });
  dropZone.addEventListener('click', e => {
    if (e.target !== fileInput) fileInput.click();
  });
  dropZone.addEventListener('keydown', e => {
    if (e.target === dropZone && (e.key === 'Enter' || e.key === ' ')) {
      e.preventDefault();
      fileInput.click();
    }
  });
  fileInput.addEventListener('change', () => {
    const files = [...fileInput.files];
    fileInput.value = '';   // so that the same file can be chosen again
    if (files.length) upload(files);
  });
  dropZone.addEventListener('dragover', e => {
    e.preventDefault();
    dropZone.classList.add('drag-over');
  });
  dropZone.addEventListener('dragleave', () => dropZone.classList.remove('drag-over'));
  dropZone.addEventListener('drop', e => {
    e.preventDefault();
    dropZone.classList.remove('drag-over');
    if (e.dataTransfer.files.length) upload([...e.dataTransfer.files]);
  });

  async function upload(files) {
    if (uploading) return;
    if (!state) await refresh();   // the limits are needed for the checks below

    // The same checks as the server, so that nothing is sent that would be refused anyway
    const refused = [];
    const accepted = [];
    let free = state ? state.quota.bytes - state.usage.bytes : Infinity;
    for (const file of files) {
      const dot = file.name.lastIndexOf('.');
      const ext = dot >= 0 ? file.name.slice(dot).toLowerCase() : '';
      let code = null;
      if (!ALLOWED.includes(ext)) code = 'unsupported_type';
      else if (file.size === 0) code = 'invalid_file';
      else if (state && file.size > state.quota.file_bytes) code = 'file_too_large';
      else if (file.size > free) code = 'quota_exceeded';
      if (code) {
        refused.push({ name: file.name, code });
      } else {
        accepted.push(file);
        free -= file.size;
      }
    }
    if (!accepted.length) {
      showMessages(refused);
      return;
    }

    uploading = true;
    showMessages([]);
    showUploadProgress(0);
    try {
      const { status, data } = await send(accepted);
      if (status === 401) {
        window.location.href = '/login?expired=1';
        return;
      }
      const serverRefused = Array.isArray(data.refused) ? data.refused : [];
      if (status === 201) {
        showToast(fmt('ws_uploaded', { n: data.saved.length }));
        for (const doc of data.saved) lastStatus.set(doc.id, doc.status);
      } else if (!serverRefused.length) {
        serverRefused.push({ name: accepted.length === 1 ? accepted[0].name : '', code: data.code, text: data.error });
      }
      showMessages(refused.concat(serverRefused));
    } catch {
      showMessages(refused.concat([{ name: '', code: 'upload_failed' }]));
    } finally {
      uploading = false;
      uploadBox.hidden = true;
      refresh();
    }
  }

  // XMLHttpRequest instead of fetch, for the upload's progress
  function send(files) {
    return new Promise((resolve, reject) => {
      const form = new FormData();
      files.forEach(file => form.append('file', file, file.name));
      const xhr = new XMLHttpRequest();
      xhr.open('POST', '/api/my-documents');
      xhr.responseType = 'json';
      xhr.upload.addEventListener('progress', e => {
        if (e.lengthComputable) showUploadProgress(Math.round(e.loaded / e.total * 100));
      });
      xhr.addEventListener('load', () => resolve({ status: xhr.status, data: xhr.response || {} }));
      xhr.addEventListener('error', () => reject(new Error('network error')));
      xhr.send(form);
    });
  }

  function showUploadProgress(pct) {
    uploadBox.hidden = false;
    uploadBox.classList.remove('ws-indeterminate');
    uploadLabel.textContent = fmt('ws_uploading', { pct });
    uploadBar.style.width = `${pct}%`;
  }

  function showMessages(items) {
    messagesEl.replaceChildren(...items.map(item => el('li', null, item.name
      ? fmt('ws_refused', { name: item.name, reason: codeText(item.code, item.text) })
      : codeText(item.code, item.text))));
    messagesEl.hidden = items.length === 0;
  }

  /* ── Adding from a link ──────────────────────── */
  // The server downloads the file; it refuses links to local or private network addresses.
  linkForm.addEventListener('submit', async e => {
    e.preventDefault();
    const url = linkInput.value.trim();
    if (!url || uploading) return;

    uploading = true;
    linkInput.disabled = true;
    linkBtn.disabled = true;
    showMessages([]);
    uploadBox.hidden = false;
    uploadBox.classList.add('ws-indeterminate');   // the download's size is not known here
    uploadBar.style.width = '';                    // the width a file upload left behind
    uploadLabel.textContent = t('ws_link_downloading');
    try {
      const resp = await apiFetch('/api/my-documents/link', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ url }),
      });
      const data = await resp.json().catch(() => ({}));
      if (resp.status === 201) {
        linkInput.value = '';
        showToast(t('ws_link_added'));
        for (const doc of data.saved || []) lastStatus.set(doc.id, doc.status);
      } else {
        const refused = Array.isArray(data.refused) && data.refused.length
          ? data.refused : [{ name: '', code: data.code, text: data.error }];
        showMessages(refused);
      }
    } catch {
      showMessages([{ name: '', code: 'download_failed' }]);
    } finally {
      uploading = false;
      linkInput.disabled = false;
      linkBtn.disabled = false;
      uploadBox.hidden = true;
      uploadBox.classList.remove('ws-indeterminate');
      refresh();
    }
  });

  /* ── Deleting ────────────────────────────────── */
  function confirmDelete(doc) {
    openConfirm(t('ws_delete_title'), fmt('ws_delete_confirm', { name: doc.name }), async () => {
      try {
        const resp = await apiFetch(`/api/my-documents/${encodeURIComponent(doc.id)}`, { method: 'DELETE' });
        if (resp.ok || resp.status === 404) {
          showToast(t('ws_deleted'));
        } else {
          showToast(`${t('error')}: ${await readErrorMessage(resp)}`, 5000);
        }
      } catch (err) {
        showToast(`${t('error')}: ${err.message}`, 5000);
      }
      refresh();
    }, t('delete_doc_btn'));
  }

  refresh();
})();
