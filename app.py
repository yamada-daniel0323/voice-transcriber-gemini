import os
import time
import subprocess
import shutil
import glob
from typing import Any, Dict
import uuid
import logging
from logging.handlers import RotatingFileHandler
import hashlib
import threading

from flask import Flask, request, redirect, url_for, render_template_string, send_file, session
from werkzeug.utils import secure_filename

from main import transcribe_with_diarization, save_output, segments_to_dialog_text
from gdocs import upload_document_from_output, upload_document_text, oauth_authorization_url, oauth_exchange_token, load_oauth_credentials, upload_document_text_with_creds, load_text_from_output
from gdocs import copy_template_document, fill_empty_tabs_with_items, create_drive_folder, append_heading_only, create_doc_and_append_heading
from googleapiclient.discovery import build
from db import init_db, get_session, Transcript, PublishHistory, compute_hash
import csv


# -----------------------------
# Main Application
# -----------------------------

def _load_env_files() -> None:
    base = os.getcwd()
    for name in [".env.local", ".env"]:
        path = os.path.join(base, name)
        if os.path.isfile(path):
            try:
                with open(path, "r", encoding="utf-8") as f:
                    for line in f:
                        s = line.strip()
                        if not s or s.startswith("#"):
                            continue
                        if "=" not in s:
                            continue
                        k, v = s.split("=", 1)
                        k = k.strip()
                        v = v.strip().strip('"').strip("'")
                        if not k or not v:
                            continue
                        if k == "GEMINI_API_KEY":
                            os.environ[k] = v
                        elif k not in os.environ:
                            os.environ[k] = v
            except Exception:
                pass

_load_env_files()

app = Flask(__name__)
app.secret_key = os.getenv("FLASK_SECRET_KEY", "dev-secret")
UPLOAD_DIR = os.path.join(os.getcwd(), "uploads")
OUTPUT_DIR = os.path.join(os.getcwd(), "outputs")
os.makedirs(UPLOAD_DIR, exist_ok=True)
os.makedirs(OUTPUT_DIR, exist_ok=True)
DEFAULT_OUTPUT_FORMAT = os.getenv("DEFAULT_OUTPUT_FORMAT", "json")

LOG_FILE_PATH = os.getenv("LOG_FILE_PATH", os.path.join(os.getcwd(), "app.log"))
logger = logging.getLogger("app")
logger.setLevel(logging.INFO)
_sh = logging.StreamHandler()
_sh.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
logger.addHandler(_sh)
try:
    _fh = RotatingFileHandler(LOG_FILE_PATH, maxBytes=2_000_000, backupCount=3, encoding="utf-8")
    _fh.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
    logger.addHandler(_fh)
except Exception:
    pass

init_db()

PROGRESS_STORE: Dict[str, Dict[str, Any]] = {}

def _load_ui_template() -> str:
    base = os.getcwd()
    candidates = [
        os.getenv("UI_TEMPLATE_PATH") or "",
        os.path.join(base, "text"),
        os.path.join(base, "text.html"),
    ]
    for p in candidates:
        if not p:
            continue
        if os.path.isfile(p):
            try:
                with open(p, "rb") as f:
                    raw = f.read()
                try:
                    return raw.decode("utf-8")
                except Exception:
                    try:
                        return raw.decode("cp932")
                    except Exception:
                        return raw.decode("utf-8", errors="replace")
            except Exception:
                continue
    return "<!doctype html><html lang=ja><head><meta charset=utf-8 /><meta name=viewport content=\"width=device-width,initial-scale=1\" /><title>UI</title></head><body><div>UIテンプレートの読み込みに失敗しました。</div></body></html>"

UI_TEMPLATE = _load_ui_template()

INTEGRATION_JS = """
var APP_TEMPLATE_ID = "{{ template_document_id or '' }}";
var APP_FOLDER_ID = "{{ default_folder_id or '' }}";

async function fetchTranscripts(includeText){
  const r = await fetch('/transcripts' + (includeText ? '?include_text=1' : ''));
  try { const j = await r.json(); return j.items || []; } catch(e){ return []; }
}

function renderTranscriptList(){
  fetchTranscripts(true).then(items => {
    const box = document.querySelector('#transcriptList');
    if (!box) return;
    box.innerHTML = '';
    items.forEach(r => {
      const disabled = r.status !== 'TRANSCRIBED';
      const div = document.createElement('div');
      div.className = 'item';
      const txt = (r.transcript_text || '');
      const snippet = txt ? (txt.length > 120 ? txt.slice(0,120) + '…' : txt) : '';
      div.innerHTML = `
        <input type="checkbox" data-id="${r.id}" ${disabled ? 'disabled' : ''} />
        <div class="meta">
          <div class="top">
            <div class="name">${r.source_name}</div>
            <div class="row">
              ${statusBadge(r.status)}
              <div class="time">${(r.created_at||'').replace('T',' ').split('.')[0]}</div>
            </div>
          </div>
          <div class="preview">${snippet}</div>
        </div>
      `;
      box.appendChild(div);
    });
    box.addEventListener('change', () => updateSelectionCount());
    
    // Add click event for preview
    box.querySelectorAll('.preview').forEach(el => {
        el.style.cursor = 'pointer';
        el.title = 'クリックして全文を表示';
        el.addEventListener('click', (e) => {
            const item = e.target.closest('.item');
            if(!item) return;
            const input = item.querySelector('input[type="checkbox"]');
            const id = input ? input.getAttribute('data-id') : null;
            if(!id) return;
            showDetailModal(id);
        });
    });
  });
}

async function showDetailModal(id){
    const modal = document.getElementById('detailModal');
    const titleEl = document.getElementById('detailTitle');
    const bodyEl = document.getElementById('detailBody');
    if(!modal || !bodyEl) return;
    
    // Reset content
    titleEl.textContent = '読み込み中...';
    bodyEl.textContent = '';
    modal.classList.add('active');
    
    // Fetch detail
    try {
        const r = await fetch('/transcripts?include_text=1'); // Currently we fetch all, can be optimized later
        const j = await r.json();
        const item = (j.items || []).find(x => x.id === id);
        if(item){
            titleEl.textContent = item.source_name;
            bodyEl.textContent = item.transcript_text || '(文字起こし結果がありません)';
        } else {
            titleEl.textContent = 'エラー';
            bodyEl.textContent = 'データが見つかりませんでした';
        }
    } catch(e){
        titleEl.textContent = 'エラー';
        bodyEl.textContent = '読み込みエラー: ' + e;
    }
}

async function uploadSequential(files){
  const list = document.getElementById('progressList');
  for (let i=0; i<files.length; i++){
    const f = files[i];
    const el = (list && list.children && list.children[i]) ? list.children[i] : null;
    if (el){ el.querySelector('.badge').innerHTML = '<span class="dot warn"></span>INIT...'; }
    const fd = new FormData();
    fd.append('file', f, f.name);
    const modelEl = document.querySelector('select[name="model"]');
    if(modelEl) fd.append('model', modelEl.value);
    const spEl = document.querySelector('input[name="speaker_count"]');
    if(spEl && spEl.value) fd.append('expected_speakers', spEl.value);
    
    try {
      const res = await fetch('/api/transcribe', { method: 'POST', body: fd });
      if (res.ok){
        const j = await res.json();
        if (j.task_id) {
            await pollProgress(j.task_id, el);
        } else {
            if (el){ el.querySelector('.badge').innerHTML = '<span class="dot ok"></span>TRANSCRIBED'; }
            const pv = el ? el.querySelector('.preview') : null;
            if (pv){ pv.textContent = 'content_hash: ' + (j.content_hash || ''); }
        }
      } else {
        if (el){ el.querySelector('.badge').innerHTML = '<span class="dot bad"></span>FAILED'; }
      }
    } catch(e){ if (el){ el.querySelector('.badge').innerHTML = '<span class="dot bad"></span>FAILED'; } }
  }
  renderTranscriptList();
}

async function pollProgress(taskId, el){
    return new Promise((resolve) => {
        const timer = setInterval(async () => {
            try {
                const r = await fetch('/api/progress/' + taskId);
                const j = await r.json();
                if(el){
                    const badge = el.querySelector('.badge');
                    const pv = el.querySelector('.preview');
                    if(j.status === 'processing'){
                        badge.innerHTML = `<span class="dot warn"></span>${j.progress}%`;
                        if(j.message) pv.textContent = j.message;
                    } else if(j.status === 'completed'){
                        clearInterval(timer);
                        badge.innerHTML = '<span class="dot ok"></span>DONE';
                        if(j.result && j.result.content_hash) pv.textContent = 'Hash: ' + j.result.content_hash;
                        resolve(true);
                    } else if(j.status === 'failed'){
                        clearInterval(timer);
                        badge.innerHTML = '<span class="dot bad"></span>ERR';
                        pv.textContent = j.error || 'Unknown error';
                        resolve(false);
                    }
                } else {
                    // Element missing, just wait for completion
                    if(j.status === 'completed' || j.status === 'failed') {
                        clearInterval(timer);
                        resolve(true);
                    }
                }
            } catch(e){
                clearInterval(timer);
                resolve(false);
            }
        }, 1000);
    });
}

document.addEventListener('DOMContentLoaded', function(){
  // Detail Modal Close Events
  const detailModal = document.getElementById('detailModal');
  const detailClose = document.getElementById('detailClose');
  if(detailClose && detailModal){
    detailClose.addEventListener('click', () => {
        detailModal.classList.remove('active');
    });
    detailModal.addEventListener('click', (e) => {
        if(e.target === detailModal){
            detailModal.classList.remove('active');
        }
    });
  }

  const btnStart = document.getElementById('btnStart');
  if (btnStart){
    btnStart.addEventListener('click', function(){
      const input = document.getElementById('fileInput');
      const files = Array.from((input && input.files) ? input.files : []);
      if (!files.length) return;
      renderProgress(files);
      uploadSequential(files);
    });
  }
  const btnSelectAll = document.getElementById('btnSelectAll');
  const btnClear = document.getElementById('btnClear');
  if (btnSelectAll){ btnSelectAll.addEventListener('click', function(){
    document.querySelectorAll('#transcriptList input[type="checkbox"]').forEach(x => { if (!x.disabled) x.checked = true; });
    updateSelectionCount();
  }); }
  if (btnClear){ btnClear.addEventListener('click', function(){
    document.querySelectorAll('#transcriptList input[type="checkbox"]').forEach(x => { x.checked = false; });
    updateSelectionCount();
  }); }
  const btnPublish = document.getElementById('btnPublish');
  if (btnPublish){ btnPublish.addEventListener('click', function(){
    const selected = updateSelectionCount();
    openModal();
    const ap = document.getElementById('assignmentPreview');
    if (ap){ ap.value = selected.map((id,i)=>`Tab${String(i+1).padStart(2,'0')}: ${id}`).join('\n'); }
    const warn = document.getElementById('capacityWarn');
    if (warn){
      if (selected.length > 10){ warn.style.display = 'block'; warn.textContent = `選択${selected.length}件、空きタブ上限10です`; }
      else { warn.style.display = 'none'; warn.textContent = ''; }
    }
  }); }
  const btnRunPublish = document.getElementById('btnRunPublish');
  if (btnRunPublish){ btnRunPublish.addEventListener('click', async function(){
    const selected = updateSelectionCount();
    const titleEl = document.getElementById('docTitle');
    const title = (titleEl && titleEl.value) ? titleEl.value : (`transcripts_${Date.now()}`);
    const payload = { transcript_ids: selected, template_document_id: APP_TEMPLATE_ID, folder_id: APP_FOLDER_ID, title };
    try {
      const res = await fetch('/api/publish_to_docs', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(payload) });
      if (res.ok){ const j = await res.json(); closeModal(); alert('Docsへ反映しました: ' + (j.document_url || '')); }
      else { const t = await res.text(); alert('エラー: ' + t); }
    } catch(e){ alert('エラー'); }
  }); }

  const btnDelete = document.getElementById('btnDelete');
  if (btnDelete){ btnDelete.addEventListener('click', async function(){
    const selected = updateSelectionCount();
    if (!selected.length) return;
    if (!confirm(selected.length + '件の履歴を削除しますか？')) return;
    try {
      const res = await fetch('/api/delete_transcripts', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ transcript_ids: selected }) });
      if (res.ok){ renderTranscriptList(); updateSelectionCount(); }
      else { const t = await res.text(); alert('削除エラー: ' + t); }
    } catch(e){ alert('削除エラー'); }
  }); }
  
  renderTranscriptList();
});
"""


TEMPLATE = """
<!doctype html>
<html lang="ja">
  <head>
    <meta charset="utf-8" />
    <meta name="viewport" content="width=device-width, initial-scale=1" />
    <title>Gemini 話者分離式 文字起こし</title>
    <style>
      :root {
        --bg: #0f1220;
        --card: #151931;
        --muted: #8a90ad;
        --text: #e6e8f5;
        --accent: #6c9cff;
        --accent-2: #9a6cff;
        --border: #2a2f4f;
        --success: #11a36f;
      }
      * { box-sizing: border-box; }
      html, body { height: 100%; }
      body {
        margin: 0;
        font-family: ui-sans-serif, system-ui, -apple-system, Segoe UI, Roboto, "Helvetica Neue", Arial;
        color: var(--text);
        background: radial-gradient(1200px 500px at 20% -10%, rgba(108,156,255,0.25), transparent),
                    radial-gradient(900px 400px at 90% -20%, rgba(154,108,255,0.22), transparent),
                    var(--bg);
        display: grid;
        place-items: start center;
        padding: 3rem 1.25rem;
      }
      .container { width: 100%; max-width: 980px; }
      .header {
        display: flex;
        align-items: center;
        justify-content: space-between;
        gap: 1rem;
        margin-bottom: 1rem;
      }
      .title { font-size: 1.5rem; font-weight: 700; letter-spacing: 0.2px; }
      .subtitle { color: var(--muted); font-size: 0.95rem; }
      .card {
        background: linear-gradient(180deg, rgba(255,255,255,0.02), rgba(255,255,255,0));
        border: 1px solid var(--border);
        border-radius: 16px;
        padding: 1.25rem;
        backdrop-filter: blur(6px);
        box-shadow: 0 10px 30px rgba(0,0,0,0.25);
      }
      .grid { display: grid; grid-template-columns: 1fr 1fr; gap: 1rem; }
      .field { display: grid; gap: 0.4rem; }
      .label { color: var(--muted); font-weight: 600; font-size: 0.9rem; }
      .input, .select, .button {
        width: 100%;
        border: 1px solid var(--border);
        background: #0f1429;
        color: var(--text);
        padding: 0.7rem 0.9rem;
        border-radius: 12px;
        outline: none;
      }
      .file { display: grid; gap: 0.5rem; }
      .file-label {
        display: grid;
        place-items: center;
        border: 1px dashed var(--border);
        border-radius: 12px;
        padding: 1.25rem;
        color: var(--muted);
        background: #0f1429;
      }
      .file-list { display: flex; flex-wrap: wrap; gap: 0.5rem; margin-top: 0.5rem; }
      .chip { border: 1px solid var(--border); border-radius: 10px; padding: 0.3rem 0.6rem; background: #0f1429; font-size: 0.85rem; }
      .button {
        display: inline-flex;
        align-items: center;
        justify-content: center;
        gap: 0.6rem;
        font-weight: 600;
        letter-spacing: 0.2px;
        background: linear-gradient(90deg, var(--accent), var(--accent-2));
        border: none;
        cursor: pointer;
        transition: transform 0.08s ease;
      }
      .button:active { transform: translateY(1px); }
      .result {
        margin-top: 1rem;
        display: grid; gap: 0.75rem;
      }
      table { width: 100%; border-collapse: collapse; overflow: hidden; border-radius: 12px; }
      thead th {
        text-align: left; font-weight: 700; font-size: 0.9rem;
        background: #121736;
        border-bottom: 1px solid var(--border);
        padding: 0.65rem 0.8rem;
      }
      tbody td { border-top: 1px solid var(--border); padding: 0.65rem 0.8rem; vertical-align: top; }
      tbody tr:nth-child(2n) { background: #0e1330; }
      .actions { display: flex; gap: 0.75rem; }
      .link {
        display: inline-flex; align-items: center; gap: 0.4rem;
        color: var(--accent); text-decoration: none; font-weight: 600;
        border: 1px solid var(--border); padding: 0.55rem 0.8rem; border-radius: 12px;
        background: #0f1429;
      }
      .status { color: var(--success); font-weight: 600; }
      .progress { height: 8px; border: 1px solid var(--border); border-radius: 999px; background: #0f1429; overflow: hidden; }
      .progress .bar { height: 100%; width: 0%; background: linear-gradient(90deg, var(--accent), var(--accent-2)); transition: width 0.2s ease; }
      .progress.indeterminate .bar { width: 30%; animation: slide 1.2s linear infinite; }
      @keyframes slide { 0% { transform: translateX(-100%);} 100% { transform: translateX(300%);} }
      
      .modal-overlay {
        position: fixed; top: 0; left: 0; right: 0; bottom: 0;
        background: rgba(0,0,0,0.7); backdrop-filter: blur(4px);
        display: none; place-items: center; z-index: 100;
      }
      .modal-overlay.active { display: grid; }
      .modal-content {
        background: #151931; border: 1px solid var(--border); border-radius: 16px;
        width: 90%; max-width: 800px; max-height: 90vh;
        display: grid; grid-template-rows: auto 1fr;
        box-shadow: 0 20px 50px rgba(0,0,0,0.5);
      }
      .modal-header {
        padding: 1.25rem; border-bottom: 1px solid var(--border);
        display: flex; justify-content: space-between; align-items: center;
        background: #121736; border-radius: 16px 16px 0 0;
      }
      .modal-title { font-weight: 700; font-size: 1.1rem; }
      .modal-close {
        background: transparent; border: none; color: var(--muted);
        cursor: pointer; font-size: 1.5rem; line-height: 1;
      }
      .modal-body { padding: 1.25rem; overflow-y: auto; white-space: pre-wrap; line-height: 1.6; }
    </style>
  </head>
  <body>
    <div class="modal-overlay" id="detailModal">
      <div class="modal-content">
        <div class="modal-header">
          <div class="modal-title" id="detailTitle">詳細</div>
          <button class="modal-close" id="detailClose">&times;</button>
        </div>
        <div class="modal-body" id="detailBody"></div>
      </div>
    </div>
    <div class="container">
      <div class="header">
        <div>
          <div class="title">Gemini 話者分離式 文字起こし</div>
          <div class="subtitle">音声をアップロードして、話者分離＋タイムスタンプ付きでテキスト化します</div>
        </div>
      </div>
      <div class="layout" style="display:grid;grid-template-columns:340px 1fr;gap:1rem;">
        <aside class="card" style="position:sticky;top:1rem;align-self:start;">
          <form action="{{ url_for('transcribe') }}" method="post" enctype="multipart/form-data" id="form">
            <div class="field">
              <div class="label">音声ファイル</div>
              <label class="file-label">
                <input class="input" type="file" name="audio" accept="audio/*" multiple required />
                <div id="file-name">ここにファイルをドラッグ＆ドロップ、または選択（複数可）</div>
              </label>
              <div class="file-list" id="file-list"></div>
            </div>
            <div class="field" style="margin-top:0.75rem;">
              <div class="label">モデル</div>
              <select class="select" name="model">
                <option value="gemini-2.5-flash" selected>gemini-2.5-flash</option>
                <option value="gemini-2.5-pro">gemini-2.5-pro</option>
              </select>
            </div>
            <div class="field" style="margin-top:0.75rem;">
              <div class="label">出力形式</div>
              <select class="select" name="format">
                <option value="json" {% if default_fmt=='json' %}selected{% endif %}>JSON</option>
                <option value="srt" {% if default_fmt=='srt' %}selected{% endif %}>SRT</option>
                <option value="csv" {% if default_fmt=='csv' %}selected{% endif %}>CSV</option>
              </select>
            </div>
            <div class="field" style="margin-top:0.75rem;">
              <div class="label">話者人数（任意）</div>
              <input class="input" type="number" min="1" max="8" name="speaker_count" placeholder="例: 2" />
            </div>
            <div style="margin-top: 1rem; display: flex; gap: 0.75rem; align-items:center;">
              <button class="button" type="submit" id="submit"><span>文字起こしを実行</span></button>
              <div id="status" class="status" aria-live="polite"></div>
            </div>
            <div id="progress" class="progress" style="margin-top:0.5rem; display:none;">
              <div class="bar"></div>
            </div>
          </form>
          <div style="height:0.75rem;"></div>
          <form action="{{ url_for('transcribe_local') }}" method="post" id="form-local">
            <div class="field">
              <div class="label">ローカルファイルパス</div>
              <input class="input" type="text" name="local_path" placeholder="例: C:\\Users\\RD\\dev\\gemini-voice-to-text\\TR01_嫉妬する妹.wav" />
            </div>
            <div class="grid" style="margin-top:0.75rem; grid-template-columns: 1fr 1fr; gap:0.5rem;">
              <div class="field">
                <div class="label">モデル</div>
                <select class="select" name="model">
                  <option value="gemini-2.5-flash" selected>gemini-2.5-flash</option>
                  <option value="gemini-2.5-pro">gemini-2.5-pro</option>
                </select>
              </div>
              <div class="field">
                <div class="label">出力形式</div>
                <select class="select" name="format">
                  <option value="json" {% if default_fmt=='json' %}selected{% endif %}>JSON</option>
                  <option value="srt" {% if default_fmt=='srt' %}selected{% endif %}>SRT</option>
                  <option value="csv" {% if default_fmt=='csv' %}selected{% endif %}>CSV</option>
                </select>
              </div>
            </div>
            <div class="grid" style="margin-top:0.75rem; grid-template-columns: 1fr 1fr; gap:0.5rem;">
              <div class="field">
                <div class="label">話者人数（任意）</div>
                <input class="input" type="number" min="1" max="8" name="speaker_count" placeholder="例: 2" />
              </div>
              <div class="field">
                <div class="label">チャンク長（秒）</div>
                <input class="input" type="number" min="10" max="900" step="10" name="chunk_seconds" value="{{ default_chunk_seconds }}" />
              </div>
            </div>
            <div class="field" style="margin-top:0.5rem;">
              <label style="display:flex;align-items:center;gap:0.5rem;">
                <input type="checkbox" name="use_chunk" value="1" {% if default_use_chunk %}checked{% endif %} />
                <span>チャンク分割を使用する</span>
              </label>
            </div>
            <div style="margin-top: 1rem; display: flex; gap: 0.75rem; align-items:center;">
              <button class="button" type="submit" id="submit-local"><span>ローカルから文字起こし</span></button>
              <div id="status-local" class="status" aria-live="polite"></div>
            </div>
          </form>
        </aside>

        <main>
          {% if results %}
            {% for r in results %}
              <div class="card result">
                <div class="subtitle">ファイル: {{ r.filename }} ／ セグメント数: {{ r.segments|length }}</div>
                <table>
                  <thead>
                    <tr>
                      <th>#</th>
                      <th>話者</th>
                      <th>開始</th>
                      <th>終了</th>
                      <th>テキスト</th>
                    </tr>
                  </thead>
                  <tbody>
                    {% for s in r.segments %}
                      <tr>
                        <td>{{ loop.index }}</td>
                        <td>{{ s["speaker"] }}</td>
                        <td>{{ s["start"] }}</td>
                        <td>{{ s["end"] }}</td>
                        <td>{{ s["text"] }}</td>
                      </tr>
                    {% endfor %}
                  </tbody>
                </table>
                <div class="actions" style="margin-top:0.5rem;">
                  <a class="link" href="{{ url_for('download', path=r.output_path) }}" target="_blank">ダウンロード ({{ fmt.upper() }})</a>
                  <form action="{{ url_for('upload_gdoc') }}" method="post" style="display:inline;">
                    <input type="hidden" name="path" value="{{ r.output_path }}" />
                    <input type="hidden" name="fmt" value="{{ fmt }}" />
                    <input type="hidden" name="title" value="{{ r.filename }}" />
                    <input class="input" style="width:280px;" type="text" name="folder_id" placeholder="Google Drive フォルダID (任意)" />
                    <button class="button" type="submit">Googleドキュメントに送信</button>
                  </form>
                </div>
              </div>
            {% endfor %}
          {% else %}
            <div class="card" style="text-align:center; color: var(--muted);">左のパネルから音声ファイルを選択して実行してください</div>
          {% endif %}
        </main>
      </div>
    </div>

    <script>
      const fileInput = document.querySelector('input[type="file"][name="audio"]');
      const fileName = document.getElementById('file-name');
      const fileList = document.getElementById('file-list');
      const form = document.getElementById('form');
      const submit = document.getElementById('submit');
      const statusEl = document.getElementById('status');
      const dropArea = document.querySelector('.file-label');
      const formLocal = document.getElementById('form-local');
      const submitLocal = document.getElementById('submit-local');
      const statusLocal = document.getElementById('status-local');
      const progressEl = document.getElementById('progress');
      const progressBar = progressEl ? progressEl.querySelector('.bar') : null;
      function updateSelectedFiles() {
        const files = Array.from(fileInput.files || []);
        fileList.innerHTML = '';
        if (files.length === 0) {
          fileName.textContent = 'ここにファイルをドラッグ＆ドロップ、または選択（複数可）';
          return;
        }
        if (files.length === 1) {
          fileName.textContent = files[0].name;
        } else {
          fileName.textContent = `${files.length} ファイル選択`;
        }
        for (const f of files) {
          const span = document.createElement('span');
          span.className = 'chip';
          span.textContent = f.name;
          fileList.appendChild(span);
        }
      }
      if (fileInput) {
        fileInput.addEventListener('change', updateSelectedFiles);
      }
      if (dropArea) {
        dropArea.addEventListener('dragover', e => { e.preventDefault(); dropArea.style.borderColor = 'var(--accent)'; });
        dropArea.addEventListener('dragleave', e => { e.preventDefault(); dropArea.style.borderColor = 'var(--border)'; });
        dropArea.addEventListener('drop', e => {
          e.preventDefault();
          const files = e.dataTransfer && e.dataTransfer.files ? Array.from(e.dataTransfer.files) : [];
          if (files.length) {
            if (window.DataTransfer) {
              const dt = new DataTransfer();
              for (const f of files) dt.items.add(f);
              fileInput.files = dt.files;
            }
            updateSelectedFiles();
          }
          dropArea.style.borderColor = 'var(--border)';
        });
      }
      if (form) {
        form.addEventListener('submit', () => {
          submit.disabled = true;
          submit.style.opacity = 0.8;
          statusEl.textContent = '処理中… 少々お待ちください';
          if (progressEl && progressBar) {
            progressEl.style.display = 'block';
            progressEl.classList.add('indeterminate');
            progressBar.style.width = '30%';
            const files = Array.from(fileInput?.files || []);
            if (files.length > 0) {
              statusEl.textContent = `処理中… ${files.length}ファイル`;
            }
          }
        });
      }
      if (formLocal) {
        formLocal.addEventListener('submit', () => {
          if (submitLocal) submitLocal.disabled = true;
          if (submitLocal) submitLocal.style.opacity = 0.8;
          if (statusLocal) statusLocal.textContent = '処理中… 少々お待ちください';
          if (progressEl && progressBar) {
            progressEl.style.display = 'block';
            progressEl.classList.add('indeterminate');
            progressBar.style.width = '30%';
          }
        });
      }
    </script>
  </body>
</html>
"""

UPLOAD_SUCCESS_TEMPLATE = """
<!doctype html>
<html lang=ja>
  <head>
    <meta charset=utf-8 />
    <meta name=viewport content="width=device-width, initial-scale=1" />
    <title>アップロード完了</title>
    <style>
      body { font-family: ui-sans-serif, system-ui, -apple-system, Segoe UI; background:#0f1220; color:#e6e8f5; display:grid; place-items:center; height:100vh; }
      .card { background:#151931; border:1px solid #2a2f4f; border-radius:16px; padding:1.25rem; }
      a { color:#6c9cff; text-decoration:none; font-weight:600; }
    </style>
  </head>
  <body>
    <div class="card">
      <div>Googleドキュメントにアップロードしました。</div>
      {% if err %}<div style="margin-top:0.5rem;color:#ff6c6c;">エラー: {{ err }}</div>{% endif %}
      <div style="margin-top:0.5rem;"><a href="{{ url }}" target="_blank">ドキュメントを開く</a></div>
      <div style="margin-top:0.5rem;"><a href="{{ url_for('index') }}">トップに戻る</a></div>
    </div>
  </body>
</html>
"""


@app.get("/")
def index():
    oauth_ready = True if load_oauth_credentials() else False
    default_use_oauth = os.getenv("DEFAULT_USE_OAUTH", "1") != "0"
    return render_template_string(
        _load_ui_template(),
        oauth_ready=oauth_ready,
        default_use_oauth=default_use_oauth,
        default_fmt=DEFAULT_OUTPUT_FORMAT,
        template_document_id=os.getenv("GOOGLE_DOCS_TEMPLATE_ID", ""),
        default_folder_id=os.getenv("GOOGLE_DRIVE_FOLDER_ID", ""),
        default_chunk_seconds=int(os.getenv("CHUNK_SECONDS", "60")),
        default_use_chunk=(os.getenv("ENABLE_CHUNKING", "1") != "0"),
    )


@app.get("/transcribe")
def transcribe_get():
    return redirect(url_for("index"))


@app.post("/transcribe")
def transcribe():
    files = request.files.getlist("audio")
    if not files:
        return redirect(url_for("index"))
    model = request.form.get("model", "gemini-2.5-flash")
    fmt = request.form.get("format") or os.getenv("DEFAULT_OUTPUT_FORMAT", "json")
    speaker_count_raw = request.form.get("speaker_count")
    speaker_count = int(speaker_count_raw) if (speaker_count_raw and speaker_count_raw.isdigit()) else None
    try:
        req_chunk_seconds = int(request.form.get("chunk_seconds") or "")
    except Exception:
        req_chunk_seconds = None
    use_chunk_flag = request.form.get("use_chunk") in ("1", "on")

    def _mmss_to_seconds(mmss: str) -> int:
        try:
            parts = str(mmss).strip().split(":")
            m = int(parts[0]) if len(parts) > 0 else 0
            s = int(parts[1]) if len(parts) > 1 else 0
            return m * 60 + s
        except Exception:
            return 0
    def _seconds_to_mmss(sec: int) -> str:
        if sec < 0:
            sec = 0
        m = sec // 60
        s = sec % 60
        return f"{m:02d}:{s:02d}"
    def _normalize_nonverbal_text(tx: str) -> str:
        import re
        t = str(tx)
        rules = [
            (r"\(\s*sighs?\s*\)", "(ため息)"),
            (r"\b\s*sighs?\s*\b", "ため息"),
            (r"\(\s*exhale(s)?\s*\)", "(息を吐く音)"),
            (r"\b\s*exhale(s)?\s*\b", "息を吐く音"),
            (r"\(\s*inhale(s)?\s*\)", "(息を吸う音)"),
            (r"\b\s*inhale(s)?\s*\b", "息を吸う音"),
            (r"\(\s*laugh(ing)?s?\s*\)", "(笑い声)"),
            (r"\b\s*laugh(ing)?s?\s*\b", "笑い声"),
            (r"\(\s*chuckle(s)?\s*\)", "(笑い)"),
            (r"\(\s*giggle(s)?\s*\)", "(くすくす笑い)"),
            (r"\(\s*breath(ing)?\s*\)", "(息遣い)"),
            (r"\(\s*moan(s)?\s*\)", "(うめき声)"),
        ]
        for pat, rep in rules:
            t = re.sub(pat, rep, t, flags=re.IGNORECASE)
        return t
    def _split_with_ffmpeg(path: str, chunk_seconds: int) -> list[str]:
        ff = shutil.which("ffmpeg")
        if not ff:
            return []
        
        # Use hash for directory name to avoid encoding issues with Japanese characters
        base_name = os.path.basename(path)
        base_hash = hashlib.md5(base_name.encode('utf-8', errors='ignore')).hexdigest()
        _, ext = os.path.splitext(base_name)
        
        out_dir = os.path.join(UPLOAD_DIR, "chunks", base_hash)
        os.makedirs(out_dir, exist_ok=True)
        
        # Use simple ASCII pattern for output files
        pattern = os.path.join(out_dir, f"chunk_%03d{ext}")
        
        cmd = [ff, "-hide_banner", "-y", "-i", path, "-f", "segment", "-segment_time", str(int(chunk_seconds)), pattern]
        
        # Log the command for debugging
        logger.info(f"FFmpeg cmd: {cmd}")
        
        try:
            # Capture stderr for error logging
            res = subprocess.run(cmd, check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        except subprocess.CalledProcessError as e:
            err_msg = e.stderr.decode('utf-8', errors='replace') if e.stderr else "Unknown error"
            logger.error(f"FFmpeg failed: {err_msg}")
            return []
        except Exception as e:
            logger.error(f"FFmpeg execution error: {e}")
            return []
            
        files = sorted(glob.glob(os.path.join(out_dir, f"chunk_*{ext}")))
        if files:
            logger.info(f"FFmpeg split created {len(files)} chunks in {out_dir}")
            for f in files:
                sz = os.path.getsize(f)
                logger.info(f"Chunk: {os.path.basename(f)} size={sz} bytes")
        else:
            logger.error(f"FFmpeg split failed to create chunks in {out_dir}")
        return files
    def _transcribe_in_chunks(path: str, model: str, fmt: str, expected_speakers: int | None, chunk_seconds: int) -> Dict[str, Any]:
        chunks = _split_with_ffmpeg(path, chunk_seconds)
        logger.info(f"chunks created count={len(chunks)} seconds={chunk_seconds}")
        if not chunks:
            data: Dict[str, Any] = transcribe_with_diarization(path, model, "json", api_key=os.getenv("GEMINI_API_KEY"), expected_speakers=expected_speakers)
            segs = data.get("segments", []) if isinstance(data, dict) else []
            out = [{
                "speaker": s.get("speaker", ""),
                "start": s.get("start", ""),
                "end": s.get("end", ""),
                "text": _normalize_nonverbal_text(s.get("text", "")),
            } for s in segs]
            pv = ", ".join([x.get("text", "") for x in out[:3] if x.get("text")])
            logger.info(f"chunk single segments={len(out)} preview={pv[:120]}")
            return {"segments": out}

        total = len(chunks)
        chunk_results: list[Any] = [None] * total
        pending_indices = list(range(total))
        max_retries = 3

        for attempt in range(max_retries + 1):
            if not pending_indices:
                break
            
            logger.info(f"Chunk processing attempt {attempt+1}/{max_retries+1}, pending: {len(pending_indices)}")
            next_pending = []

            for i in pending_indices:
                ch = chunks[i]
                off = i * chunk_seconds
                up_name = os.path.basename(ch)
                try:
                    data: Dict[str, Any] = transcribe_with_diarization(ch, model, "json", api_key=os.getenv("GEMINI_API_KEY"), expected_speakers=expected_speakers, upload_display_name=up_name)
                    segs = data.get("segments", []) if isinstance(data, dict) else []
                    chunk_out = []
                    for s in segs:
                        st = _mmss_to_seconds(str(s.get("start", "00:00"))) + off
                        ed = _mmss_to_seconds(str(s.get("end", "00:00"))) + off
                        chunk_out.append({
                            "speaker": s.get("speaker", ""),
                            "start": _seconds_to_mmss(st),
                            "end": _seconds_to_mmss(ed),
                            "text": _normalize_nonverbal_text(s.get("text", "")),
                        })
                    
                    chunk_results[i] = chunk_out
                    pv = ", ".join([x.get("text", "") for x in chunk_out[:3] if x.get("text")])
                    logger.info(f"chunk {i+1}/{total} success off={off}s segments={len(chunk_out)} preview={pv[:120]}")
                except Exception as e:
                    logger.error(f"chunk {i+1}/{total} failed (attempt {attempt+1}): {e}")
                    if attempt < max_retries:
                        next_pending.append(i)
                    else:
                        chunk_results[i] = [{
                            "speaker": "System",
                            "start": _seconds_to_mmss(off),
                            "end": _seconds_to_mmss(off + chunk_seconds),
                            "text": f"（エラー: この区間の処理に失敗しました: {e}）"
                        }]
            
            pending_indices = next_pending
            if pending_indices:
                time.sleep(5)

        merged: list[Dict[str, Any]] = []
        for res in chunk_results:
            if res:
                merged.extend(res)

        return {"segments": merged}

    results = []
    for file in files:
        filename = secure_filename(file.filename or f"audio_{int(time.time())}.bin")
        in_path = os.path.join(UPLOAD_DIR, filename)
        file.save(in_path)

        try:
            chunk_seconds = req_chunk_seconds if (req_chunk_seconds and req_chunk_seconds > 0) else int(os.getenv("CHUNK_SECONDS", "60"))
            use_chunk = use_chunk_flag or (os.getenv("ENABLE_CHUNKING", "1") != "0")
            if use_chunk:
                data: Dict[str, Any] = _transcribe_in_chunks(in_path, model, fmt, speaker_count, chunk_seconds)
            else:
                data: Dict[str, Any] = transcribe_with_diarization(in_path, model, "json", api_key=os.getenv("GEMINI_API_KEY"), expected_speakers=speaker_count)
        except Exception as e:
            results.append({
                "filename": filename,
                "segments": [{"speaker": "", "start": "", "end": "", "text": f"エラー: {e}"}],
                "output_path": "",
            })
            continue

        base = os.path.splitext(filename)[0]
        out_path = os.path.join(OUTPUT_DIR, f"{base}.{fmt}")
        save_output(data, fmt, out_path)

        segments = []
        if isinstance(data, dict):
            segments = []
            for s in data.get("segments", []):
                segments.append({
                    "speaker": s.get("speaker", ""),
                    "start": s.get("start", ""),
                    "end": s.get("end", ""),
                    "text": _normalize_nonverbal_text(s.get("text", "")),
                })

        results.append({
            "filename": filename,
            "segments": segments,
            "output_path": out_path,
        })

    oauth_ready2 = True if load_oauth_credentials() else False
    default_use_oauth2 = os.getenv("DEFAULT_USE_OAUTH", "1") != "0"
    return render_template_string(TEMPLATE, results=results, fmt=fmt, default_fmt=fmt, oauth_ready=oauth_ready2, default_use_oauth=default_use_oauth2)

@app.post("/transcribe_local")
def transcribe_local():
    local_path = request.form.get("local_path") or ""
    if not local_path or not os.path.isfile(local_path):
        return redirect(url_for("index"))
    model = request.form.get("model", "gemini-2.5-flash")
    fmt = request.form.get("format") or os.getenv("DEFAULT_OUTPUT_FORMAT", "json")
    speaker_count_raw = request.form.get("speaker_count")
    speaker_count = int(speaker_count_raw) if (speaker_count_raw and speaker_count_raw.isdigit()) else None
    try:
        chunk_seconds = int(request.form.get("chunk_seconds") or os.getenv("CHUNK_SECONDS", "60"))
    except Exception:
        chunk_seconds = 60
    use_chunk = (request.form.get("use_chunk") in ("1", "on")) or (os.getenv("ENABLE_CHUNKING", "1") != "0")

    def _mmss_to_seconds(mmss: str) -> int:
        try:
            parts = str(mmss).strip().split(":")
            m = int(parts[0]) if len(parts) > 0 else 0
            s = int(parts[1]) if len(parts) > 1 else 0
            return m * 60 + s
        except Exception:
            return 0
    def _seconds_to_mmss(sec: int) -> str:
        if sec < 0:
            sec = 0
        m = sec // 60
        s = sec % 60
        return f"{m:02d}:{s:02d}"
    def _normalize_nonverbal_text(tx: str) -> str:
        import re
        t = str(tx)
        rules = [
            (r"\(\s*sighs?\s*\)", "(ため息)"),
            (r"\b\s*sighs?\s*\b", "ため息"),
            (r"\(\s*exhale(s)?\s*\)", "(息を吐く音)"),
            (r"\b\s*exhale(s)?\s*\b", "息を吐く音"),
            (r"\(\s*inhale(s)?\s*\)", "(息を吸う音)"),
            (r"\b\s*inhale(s)?\s*\b", "息を吸う音"),
            (r"\(\s*laugh(ing)?s?\s*\)", "(笑い声)"),
            (r"\b\s*laugh(ing)?s?\s*\b", "笑い声"),
            (r"\(\s*chuckle(s)?\s*\)", "(笑い)"),
            (r"\(\s*giggle(s)?\s*\)", "(くすくす笑い)"),
            (r"\(\s*breath(ing)?\s*\)", "(息遣い)"),
            (r"\(\s*moan(s)?\s*\)", "(うめき声)"),
        ]
        for pat, rep in rules:
            t = re.sub(pat, rep, t, flags=re.IGNORECASE)
        return t
    def _split_with_ffmpeg_local(p: str, secs: int) -> list[str]:
        ff = shutil.which("ffmpeg")
        if not ff:
            return []
            
        # Use hash for directory name to avoid encoding issues with Japanese characters
        base_name = os.path.basename(p)
        base_hash = hashlib.md5(base_name.encode('utf-8', errors='ignore')).hexdigest()
        _, ext = os.path.splitext(base_name)
        
        out_dir = os.path.join(UPLOAD_DIR, "chunks", base_hash)
        os.makedirs(out_dir, exist_ok=True)
        
        # Use simple ASCII pattern for output files
        pattern = os.path.join(out_dir, f"chunk_%03d{ext}")
        
        cmd = [ff, "-hide_banner", "-y", "-i", p, "-f", "segment", "-segment_time", str(int(secs)), pattern]
        
        # Log the command for debugging
        logger.info(f"FFmpeg local cmd: {cmd}")
        
        try:
            res = subprocess.run(cmd, check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        except subprocess.CalledProcessError as e:
            err_msg = e.stderr.decode('utf-8', errors='replace') if e.stderr else "Unknown error"
            logger.error(f"FFmpeg local failed: {err_msg}")
            return []
        except Exception as e:
            logger.error(f"FFmpeg local execution error: {e}")
            return []
            
        files = sorted(glob.glob(os.path.join(out_dir, f"chunk_*{ext}")))
        if files:
            logger.info(f"FFmpeg local split created {len(files)} chunks in {out_dir}")
            for f in files:
                sz = os.path.getsize(f)
                logger.info(f"Chunk: {os.path.basename(f)} size={sz} bytes")
        else:
            logger.error(f"FFmpeg local split failed to create chunks in {out_dir}")
        return files

    try:
        if use_chunk:
            chs = _split_with_ffmpeg_local(local_path, chunk_seconds)
            if chs:
                total = len(chs)
                chunk_results = [None] * total
                pending_indices = list(range(total))
                max_retries = 3

                for attempt in range(max_retries + 1):
                    if not pending_indices:
                        break
                    
                    next_pending = []
                    for i in pending_indices:
                        ch = chs[i]
                        off = i * chunk_seconds
                        try:
                            data = transcribe_with_diarization(ch, model, output_format="json", api_key=os.getenv("GEMINI_API_KEY"), expected_speakers=speaker_count)
                            segs = data.get("segments", []) if isinstance(data, dict) else []
                            chunk_out = []
                            for s in segs:
                                st = _mmss_to_seconds(str(s.get("start", "00:00"))) + off
                                ed = _mmss_to_seconds(str(s.get("end", "00:00"))) + off
                                chunk_out.append({
                                    "speaker": s.get("speaker", ""),
                                    "start": _seconds_to_mmss(st),
                                    "end": _seconds_to_mmss(ed),
                                    "text": _normalize_nonverbal_text(s.get("text", "")),
                                })
                            chunk_results[i] = chunk_out
                        except Exception as e:
                            logger.error(f"local chunk {i+1}/{total} failed (attempt {attempt+1}): {e}")
                            if attempt < max_retries:
                                next_pending.append(i)
                            else:
                                chunk_results[i] = [{
                                    "speaker": "System",
                                    "start": _seconds_to_mmss(off),
                                    "end": _seconds_to_mmss(off + chunk_seconds),
                                    "text": f"（エラー: この区間の処理に失敗しました: {e}）"
                                }]
                    
                    pending_indices = next_pending
                    if pending_indices:
                        time.sleep(5)

                merged: list[dict] = []
                for res in chunk_results:
                    if res:
                        merged.extend(res)
                data_out = {"segments": merged}
            else:
                data_out = transcribe_with_diarization(local_path, model, "json", api_key=os.getenv("GEMINI_API_KEY"), expected_speakers=speaker_count)
        else:
            data_out = transcribe_with_diarization(local_path, model, "json", api_key=os.getenv("GEMINI_API_KEY"), expected_speakers=speaker_count)
    except Exception as e:
        oauth_ready2 = True if load_oauth_credentials() else False
        default_use_oauth2 = os.getenv("DEFAULT_USE_OAUTH", "1") != "0"
        return render_template_string(TEMPLATE, results=[{"filename": os.path.basename(local_path), "segments": [{"speaker": "", "start": "", "end": "", "text": f"エラー: {e}"}], "output_path": ""}], fmt=fmt, default_fmt=fmt, oauth_ready=oauth_ready2, default_use_oauth=default_use_oauth2)

    base = os.path.splitext(os.path.basename(local_path))[0]
    out_path = os.path.join(OUTPUT_DIR, f"{base}.{fmt}")
    save_output(data_out, fmt, out_path)

    segments = []
    if isinstance(data_out, dict):
        for s in data_out.get("segments", []):
            segments.append({
                "speaker": s.get("speaker", ""),
                "start": s.get("start", ""),
                "end": s.get("end", ""),
                "text": _normalize_nonverbal_text(s.get("text", "")),
            })

    results = [{"filename": os.path.basename(local_path), "segments": segments, "output_path": out_path}]
    oauth_ready2 = True if load_oauth_credentials() else False
    default_use_oauth2 = os.getenv("DEFAULT_USE_OAUTH", "1") != "0"
    return render_template_string(TEMPLATE, results=results, fmt=fmt, default_fmt=fmt, oauth_ready=oauth_ready2, default_use_oauth=default_use_oauth2)


@app.get("/download")
def download():
    path = request.args.get("path")
    if not path or not os.path.isfile(path):
        return redirect(url_for("index"))
    return send_file(path, as_attachment=True)


@app.post("/upload_gdoc")
def upload_gdoc():
    path = request.form.get("path")
    fmt = request.form.get("fmt", "json")
    title = request.form.get("title") or f"transcript_{int(time.time())}"
    folder_id = request.form.get("folder_id") or os.getenv("GOOGLE_DRIVE_FOLDER_ID")
    use_oauth = (request.form.get("use_oauth") == "1") or ((os.getenv("DEFAULT_USE_OAUTH", "1") != "0") and bool(load_oauth_credentials()))
    if not path or not os.path.isfile(path):
        return redirect(url_for("index"))
    try:
        if use_oauth:
            creds = load_oauth_credentials()
            if not creds:
                return redirect(url_for("oauth_start"))
            text = load_text_from_output(path, fmt)
            url = upload_document_text_with_creds(title, text, folder_id, creds)
        else:
            url = upload_document_from_output(path, title, fmt, folder_id)
    except Exception as e:
        return render_template_string(UPLOAD_SUCCESS_TEMPLATE, url="#", err=str(e))
    return render_template_string(UPLOAD_SUCCESS_TEMPLATE, url=url, err="")

@app.get("/upload_gdoc")
def upload_gdoc_get():
    return redirect(url_for("index"))


@app.post("/build_markdown")
def build_markdown():
    return redirect(url_for("index"))


@app.post("/upload_gdoc_markdown")
def upload_gdoc_markdown():
    return redirect(url_for("index"))

@app.get("/upload_gdoc_markdown")
def upload_gdoc_markdown_get():
    return redirect(url_for("index"))



@app.get("/api/progress/<task_id>")
def api_progress(task_id: str):
    return PROGRESS_STORE.get(task_id, {"status": "unknown"}), 200

def _run_transcription_task(task_id: str, name: str, path: str, model: str, expected_speakers: int | None, chunk_seconds: int, use_chunk: bool):
    PROGRESS_STORE[task_id] = {"status": "processing", "progress": 0, "message": "Starting..."}
    sess = get_session()
    try:
        t = Transcript(id=task_id, source_name=name, transcript_text="", content_hash=f"PROCESSING:{task_id}", status="PROCESSING")
        sess.add(t)
        sess.commit()
        logger.info(f"start transcribe id={task_id} name={name}")

        def _parse_csv_to_segments(txt: str) -> list[dict]:
            import csv as _csv
            lines = [ln for ln in str(txt).splitlines() if ln.strip() and not ln.strip().startswith("```")]
            rows = list(_csv.reader(lines))
            if rows and rows[0] and str(rows[0][0]).lower().startswith("speaker"):
                rows = rows[1:]
            out = []
            for r in rows:
                if len(r) >= 4:
                    out.append({"speaker": r[0], "start": r[1], "end": r[2], "text": r[3]})
            return out
        segments: list[dict] = []
        logger.info(f"transcribe request name={name} model={model} expected_speakers={expected_speakers}")
        def _mmss_to_seconds(mmss: str) -> int:
            try:
                parts = str(mmss).strip().split(":")
                m = int(parts[0]) if len(parts) > 0 else 0
                s = int(parts[1]) if len(parts) > 1 else 0
                return m * 60 + s
            except Exception:
                return 0
        def _seconds_to_mmss(sec: int) -> str:
            if sec < 0:
                sec = 0
            m = sec // 60
            s = sec % 60
            return f"{m:02d}:{s:02d}"
        def _normalize_nonverbal_text(tx: str) -> str:
            import re as _re
            t = str(tx)
            rules = [
                (r"\(\s*sighs?\s*\)", "(ため息)"),
                (r"\b\s*sighs?\s*\b", "ため息"),
                (r"\(\s*exhale(s)?\s*\)", "(息を吐く音)"),
                (r"\b\s*exhale(s)?\s*\b", "息を吐く音"),
                (r"\(\s*inhale(s)?\s*\)", "(息を吸う音)"),
                (r"\b\s*inhale(s)?\s*\b", "息を吸う音"),
                (r"\(\s*laugh(ing)?s?\s*\)", "(笑い声)"),
                (r"\b\s*laugh(ing)?s?\s*\b", "笑い声"),
                (r"\(\s*chuckle(s)?\s*\)", "(笑い)"),
                (r"\(\s*giggle(s)?\s*\)", "(くすくす笑い)"),
                (r"\(\s*breath(ing)?\s*\)", "(息遣い)"),
                (r"\(\s*moan(s)?\s*\)", "(うめき声)"),
            ]
            for pat, rep in rules:
                t = _re.sub(pat, rep, t, flags=_re.IGNORECASE)
            return t
        def _split_with_ffmpeg_local(p: str, chunk_seconds: int) -> list[str]:
            ff = shutil.which("ffmpeg")
            if not ff:
                return []
            
            # Use hash for directory name to avoid encoding issues with Japanese characters
            base_name = os.path.basename(p)
            base_hash = hashlib.md5(base_name.encode('utf-8', errors='ignore')).hexdigest()
            _, ext = os.path.splitext(base_name)
            
            out_dir = os.path.join(UPLOAD_DIR, "chunks", base_hash)
            os.makedirs(out_dir, exist_ok=True)
            
            # Use simple ASCII pattern for output files
            pattern = os.path.join(out_dir, f"chunk_%03d{ext}")
            
            cmd = [ff, "-hide_banner", "-y", "-i", p, "-f", "segment", "-segment_time", str(int(chunk_seconds)), pattern]
            
            # Log the command for debugging
            logger.info(f"FFmpeg async cmd: {cmd}")
            
            try:
                res = subprocess.run(cmd, check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            except subprocess.CalledProcessError as e:
                err_msg = e.stderr.decode('utf-8', errors='replace') if e.stderr else "Unknown error"
                logger.error(f"ffmpeg async split failed: {err_msg}")
                return []
            except Exception as e:
                logger.error(f"ffmpeg async split error: {e}")
                return []
                
            files = sorted(glob.glob(os.path.join(out_dir, f"chunk_*{ext}")))
            if files:
                logger.info(f"FFmpeg async split created {len(files)} chunks in {out_dir}")
                for f in files:
                    sz = os.path.getsize(f)
                    logger.info(f"Chunk: {os.path.basename(f)} size={sz} bytes")
            else:
                logger.error(f"FFmpeg async split failed to create chunks in {out_dir}")
            return files
        try:
            if use_chunk:
                PROGRESS_STORE[task_id].update({"message": "Splitting audio..."})
                chs = _split_with_ffmpeg_local(path, chunk_seconds)
                if not chs:
                    logger.warning(f"chunk split failed or empty. aborting task. path={path}")
                    raise Exception("Chunk split failed: Could not split audio file")
                
                logger.info(f"api chunks created name={name} count={len(chs)} seconds={chunk_seconds}")
                
                total = len(chs)
                chunk_results = [None] * total
                pending_indices = list(range(total))
                max_retries = 3

                for attempt in range(max_retries + 1):
                    if not pending_indices:
                        break
                    
                    next_pending = []
                    for i in pending_indices:
                        # Update progress
                        pct = int(( (total - len(pending_indices)) + (pending_indices.index(i) if i in pending_indices else 0) ) / total * 100)
                        # Better progress calculation: completed count / total
                        completed_count = sum(1 for x in chunk_results if x is not None)
                        pct = int(completed_count / total * 100)
                        PROGRESS_STORE[task_id].update({"progress": pct, "message": f"Processing chunk {i+1}/{total}..."})
                        
                        ch = chs[i]
                        off = i * chunk_seconds
                        try:
                            # Log chunk processing start
                            logger.info(f"Processing chunk {i+1}/{total}: {os.path.basename(ch)}")
                            data = transcribe_with_diarization(ch, model, output_format="json", api_key=os.getenv("GEMINI_API_KEY"), expected_speakers=expected_speakers)
                            segs = data.get("segments", []) if isinstance(data, dict) else []
                            chunk_out = []
                            for s in segs:
                                st = _mmss_to_seconds(str(s.get("start", "00:00"))) + off
                                ed = _mmss_to_seconds(str(s.get("end", "00:00"))) + off
                                chunk_out.append({
                                    "speaker": s.get("speaker", ""),
                                    "start": _seconds_to_mmss(st),
                                    "end": _seconds_to_mmss(ed),
                                    "text": _normalize_nonverbal_text(s.get("text", "")),
                                })
                            chunk_results[i] = chunk_out
                            pv = ", ".join([x.get("text", "") for x in chunk_out[:3] if x.get("text")])
                            logger.info(f"api chunk {i+1}/{total} file={os.path.basename(ch)} name={name} off={off}s segments={len(chunk_out)} preview={pv[:120]}")
                        except Exception as e:
                            logger.error(f"api chunk {i+1}/{total} file={os.path.basename(ch)} name={name} failed (attempt {attempt+1}): {e}")
                            if attempt < max_retries:
                                next_pending.append(i)
                            else:
                                chunk_results[i] = [{
                                    "speaker": "System",
                                    "start": _seconds_to_mmss(off),
                                    "end": _seconds_to_mmss(off + chunk_seconds),
                                    "text": f"（エラー: この区間の処理に失敗しました: {e}）"
                                }]
                    
                    pending_indices = next_pending
                    if pending_indices:
                        time.sleep(5)

                merged = []
                for res in chunk_results:
                    if res:
                        merged.extend(res)
                segments = merged
            else:
                # If use_chunk is explicitly False, we still support single file processing
                PROGRESS_STORE[task_id].update({"message": "Transcribing..."})
                data = transcribe_with_diarization(path, model, output_format="json", api_key=os.getenv("GEMINI_API_KEY"), expected_speakers=expected_speakers)
                segments = data.get("segments", []) if isinstance(data, dict) else []
                pv = ", ".join([str(x.get("text", "")) for x in segments[:3] if x.get("text")])
                logger.info(f"api single name={name} segments={len(segments)} preview={pv[:120]}")
        except Exception as e:
            logger.error(f"transcribe json error name={name} err={e}")
            segments = []
        if not segments:
            try:
                t.status = "FAILED"
                sess.commit()
            except Exception:
                sess.rollback()
            logger.error(f"transcribe empty result name={name}")
            PROGRESS_STORE[task_id] = {"status": "failed", "error": "解析結果が空です"}
            return
        
        text = segments_to_dialog_text(segments)
        ch = compute_hash(text)

        dup = sess.query(Transcript).filter(Transcript.content_hash == ch).first()
        if dup:
            t.status = "TRANSCRIBED"
            sess.delete(t)
            sess.commit()
            logger.info(f"dup transcribe id={dup.id} name={dup.source_name} hash={dup.content_hash}")
            result_data = {
                "id": dup.id,
                "source_name": dup.source_name,
                "status": dup.status,
                "content_hash": dup.content_hash,
                "created_at": dup.created_at.isoformat(),
                "updated_at": dup.updated_at.isoformat(),
            }
            PROGRESS_STORE[task_id] = {"status": "completed", "result": result_data}
            return

        t.transcript_text = text
        t.content_hash = ch
        t.status = "TRANSCRIBED"
        t.updated_at = t.updated_at or t.created_at
        sess.commit()
        logger.info(f"done transcribe id={t.id} hash={t.content_hash} len={len(text)}")
        result_data = {
            "id": t.id,
            "source_name": t.source_name,
            "status": t.status,
            "content_hash": t.content_hash,
            "created_at": t.created_at.isoformat(),
            "updated_at": t.updated_at.isoformat(),
        }
        PROGRESS_STORE[task_id] = {"status": "completed", "result": result_data}

    except Exception as e:
        try:
            t.status = "FAILED"  # type: ignore
            sess.commit()
        except Exception:
            sess.rollback()
        logger.error(f"error transcribe name={name} err={e}")
        PROGRESS_STORE[task_id] = {"status": "failed", "error": str(e)}
    finally:
        sess.close()


@app.post("/api/transcribe")
def api_transcribe():
    f = request.files.get("file") or request.files.get("audio")
    if not f:
        return {"error": "fileが必要です"}, 400
    
    # Use UUID for safe storage filename, but keep original name for display
    original_name = f.filename or f.name or "unknown.wav"
    # Create safe unique filename preserving extension
    ext = os.path.splitext(original_name)[1]
    safe_name = f"upload_{uuid.uuid4()}{ext}"
    path = os.path.join(UPLOAD_DIR, safe_name)
    f.save(path)

    model = request.form.get("model") or request.args.get("model") or os.getenv("DEFAULT_MODEL", "gemini-2.5-flash")
    _speakers_raw = request.form.get("expected_speakers") or request.args.get("expected_speakers") or ""
    try:
        _speakers_val = int(str(_speakers_raw).strip()) if str(_speakers_raw).strip() else None
    except Exception:
        _speakers_val = None
    
    try:
        chunk_seconds = int(request.form.get("chunk_seconds") or os.getenv("CHUNK_SECONDS", "60"))
    except Exception:
        chunk_seconds = 60
    
    use_chunk = ((request.form.get("use_chunk") in ("1", "on", "true")) or (os.getenv("ENABLE_CHUNKING", "1") != "0"))
    
    task_id = str(uuid.uuid4())
    PROGRESS_STORE[task_id] = {"status": "processing", "progress": 0, "message": "Initialized"}
    
    # Pass original_name for display, but path points to the safe UUID file
    th = threading.Thread(target=_run_transcription_task, args=(task_id, original_name, path, model, _speakers_val, chunk_seconds, use_chunk))
    th.start()
    
    return {"task_id": task_id, "status": "processing"}, 202


@app.post("/api/delete_transcripts")
def delete_transcripts():
    payload = request.get_json(silent=True) or {}
    ids = payload.get("transcript_ids") or []
    if not isinstance(ids, list) or not ids:
        return {"error": "transcript_idsが必要です"}, 400

    sess = get_session()
    try:
        count = 0
        for tid in ids:
            t = sess.query(Transcript).filter(Transcript.id == str(tid)).first()
            if t:
                sess.delete(t)
                count += 1
        sess.commit()
        logger.info(f"deleted {count} transcripts ids={ids}")
        return {"deleted_count": count}, 200
    except Exception as e:
        sess.rollback()
        logger.error(f"error delete transcripts err={e}")
        return {"error": str(e)}, 500
    finally:
        sess.close()


@app.post("/api/transcribe_local_json")
def api_transcribe_local_json():
    local_path = request.form.get("local_path") or request.args.get("local_path") or ""
    if not local_path or not os.path.isfile(local_path):
        return {"error": "local_pathが不正です"}, 400
    model = request.form.get("model") or request.args.get("model") or os.getenv("DEFAULT_MODEL", "gemini-2.5-flash")
    fmt = (request.form.get("format") or request.args.get("format") or os.getenv("DEFAULT_OUTPUT_FORMAT", "json")).lower()
    _speakers_raw = request.form.get("expected_speakers") or request.args.get("expected_speakers") or ""
    try:
        expected_speakers = int(str(_speakers_raw).strip()) if str(_speakers_raw).strip() else None
    except Exception:
        expected_speakers = None
    try:
        chunk_seconds = int(request.form.get("chunk_seconds") or request.args.get("chunk_seconds") or os.getenv("CHUNK_SECONDS", "60"))
    except Exception:
        chunk_seconds = 60
    use_chunk = ((request.form.get("use_chunk") in ("1", "on")) or (request.args.get("use_chunk") in ("1", "on")) or (os.getenv("ENABLE_CHUNKING", "1") != "0"))

    def _mmss_to_seconds(mmss: str) -> int:
        try:
            parts = str(mmss).strip().split(":")
            m = int(parts[0]) if len(parts) > 0 else 0
            s = int(parts[1]) if len(parts) > 1 else 0
            return m * 60 + s
        except Exception:
            return 0
    def _seconds_to_mmss(sec: int) -> str:
        if sec < 0:
            sec = 0
        m = sec // 60
        s = sec % 60
        return f"{m:02d}:{s:02d}"
    def _normalize_nonverbal_text(tx: str) -> str:
        import re as _re
        t = str(tx)
        rules = [
            (r"\(\s*sighs?\s*\)", "(ため息)"),
            (r"\b\s*sighs?\s*\b", "ため息"),
            (r"\(\s*exhale(s)?\s*\)", "(息を吐く音)"),
            (r"\b\s*exhale(s)?\s*\b", "息を吐く音"),
            (r"\(\s*inhale(s)?\s*\)", "(息を吸う音)"),
            (r"\b\s*inhale(s)?\s*\b", "息を吸う音"),
            (r"\(\s*laugh(ing)?s?\s*\)", "(笑い声)"),
            (r"\b\s*laugh(ing)?s?\s*\b", "笑い声"),
            (r"\(\s*chuckle(s)?\s*\)", "(笑い)"),
            (r"\(\s*giggle(s)?\s*\)", "(くすくす笑い)"),
            (r"\(\s*breath(ing)?\s*\)", "(息遣い)"),
            (r"\(\s*moan(s)?\s*\)", "(うめき声)"),
        ]
        for pat, rep in rules:
            t = _re.sub(pat, rep, t, flags=_re.IGNORECASE)
        return t

    def _split_with_ffmpeg_local(p: str, secs: int) -> list[str]:
        ff = shutil.which("ffmpeg")
        if not ff:
            return []
        base, ext = os.path.splitext(os.path.basename(p))
        out_dir = os.path.join(UPLOAD_DIR, "chunks", base)
        os.makedirs(out_dir, exist_ok=True)
        pattern = os.path.join(out_dir, f"{base}_%03d{ext}")
        cmd = [ff, "-hide_banner", "-y", "-i", p, "-f", "segment", "-segment_time", str(int(secs)), pattern]
        try:
            subprocess.run(cmd, check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        except Exception:
            return []
        files = sorted(glob.glob(os.path.join(out_dir, f"{base}_*{ext}")))
        return files

    try:
        if use_chunk:
            chs = _split_with_ffmpeg_local(local_path, chunk_seconds)
            logger.info(f"api local chunks name={os.path.basename(local_path)} count={len(chs)} seconds={chunk_seconds}")
            ascii_base = secure_filename(os.path.splitext(os.path.basename(local_path))[0]) or f"audio_{int(time.time())}"
            ascii_dir = os.path.join(UPLOAD_DIR, "chunks", ascii_base)
            os.makedirs(ascii_dir, exist_ok=True)
            ascii_paths: list[str] = []
            for i, src in enumerate(chs, start=1):
                dst = os.path.join(ascii_dir, f"{ascii_base}_{i:03d}{os.path.splitext(src)[1]}")
                try:
                    shutil.copyfile(src, dst)
                except Exception:
                    continue
                ascii_paths.append(dst)

            total = len(ascii_paths)
            chunk_results = [None] * total
            pending_indices = list(range(total))
            max_retries = 3

            for attempt in range(max_retries + 1):
                if not pending_indices:
                    break
                
                next_pending = []
                for i in pending_indices:
                    ch = ascii_paths[i]
                    off = i * chunk_seconds
                    up_name = os.path.basename(ch)
                    try:
                        data = transcribe_with_diarization(ch, model, output_format="json", api_key=os.getenv("GEMINI_API_KEY"), expected_speakers=expected_speakers, upload_display_name=up_name)
                        segs = data.get("segments", []) if isinstance(data, dict) else []
                        chunk_out = []
                        for s in segs:
                            st = _mmss_to_seconds(str(s.get("start", "00:00"))) + off
                            ed = _mmss_to_seconds(str(s.get("end", "00:00"))) + off
                            chunk_out.append({
                                "speaker": s.get("speaker", ""),
                                "start": _seconds_to_mmss(st),
                                "end": _seconds_to_mmss(ed),
                                "text": _normalize_nonverbal_text(s.get("text", "")),
                            })
                        chunk_results[i] = chunk_out
                    except Exception as e:
                        logger.error(f"api local chunk {i+1} failed (attempt {attempt+1}): {e}")
                        if attempt < max_retries:
                            next_pending.append(i)
                        else:
                            chunk_results[i] = [{
                                "speaker": "System",
                                "start": _seconds_to_mmss(off),
                                "end": _seconds_to_mmss(off + chunk_seconds),
                                "text": f"（エラー: この区間の処理に失敗しました: {e}）"
                            }]
                
                pending_indices = next_pending
                if pending_indices:
                    time.sleep(5)

            merged: list[dict] = []
            for res in chunk_results:
                if res:
                    merged.extend(res)
            out = {"segments": merged}
        else:
            ascii_name = secure_filename(os.path.basename(local_path)) or f"audio_{int(time.time())}.wav"
            ascii_path = os.path.join(UPLOAD_DIR, ascii_name)
            try:
                shutil.copyfile(local_path, ascii_path)
            except Exception:
                ascii_path = local_path
            up_name2 = os.path.basename(ascii_path)
            out = transcribe_with_diarization(ascii_path, model, output_format="json", api_key=os.getenv("GEMINI_API_KEY"), expected_speakers=expected_speakers, upload_display_name=up_name2)
            if isinstance(out, dict):
                segs = out.get("segments", [])
                out = {"segments": [{
                    "speaker": s.get("speaker", ""),
                    "start": s.get("start", ""),
                    "end": s.get("end", ""),
                    "text": _normalize_nonverbal_text(s.get("text", "")),
                } for s in segs]}
    except Exception as e:
        return {"error": str(e)}, 500

    base = os.path.splitext(os.path.basename(local_path))[0]
    out_path = os.path.join(OUTPUT_DIR, f"{base}.json")
    try:
        save_output(out, "json", out_path)
    except Exception:
        pass
    return {"segments": out.get("segments", []), "output_path": out_path}, 200


@app.get("/transcripts")
def list_transcripts():
    sess = get_session()
    try:
        rows = sess.query(Transcript).order_by(Transcript.created_at.desc()).all()
        include_text = (request.args.get("include_text", "0") == "1")
        items = []
        for r in rows:
            d = {
                "id": r.id,
                "source_name": r.source_name,
                "status": r.status,
                "content_hash": r.content_hash,
                "created_at": r.created_at.isoformat(),
                "updated_at": r.updated_at.isoformat(),
            }
            if include_text:
                d["transcript_text"] = r.transcript_text
            items.append(d)
        return {"items": items}, 200
    finally:
        sess.close()


@app.get("/api/transcripts/<transcript_id>")
def get_transcript_detail(transcript_id):
    sess = get_session()
    try:
        t = sess.query(Transcript).filter(Transcript.id == transcript_id).first()
        if not t:
            return {"error": "Not found"}, 404
        
        return {
            "id": t.id,
            "source_name": t.source_name,
            "status": t.status,
            "content_hash": t.content_hash,
            "transcript_text": t.transcript_text,
            "created_at": t.created_at.isoformat(),
            "updated_at": t.updated_at.isoformat(),
        }, 200
    finally:
        sess.close()


@app.post("/api/publish_to_docs")
def publish_to_docs():
    payload = request.get_json(silent=True) or {}
    ids = payload.get("transcript_ids") or []
    if not isinstance(ids, list) or not ids:
        return {"error": "transcript_idsが必要です"}, 400
    template_id = payload.get("template_document_id") or os.getenv("GOOGLE_DOCS_TEMPLATE_ID")
    folder_id = payload.get("folder_id") or os.getenv("GOOGLE_DRIVE_FOLDER_ID")
    title = payload.get("title") or f"transcripts_{int(time.time())}"

    sess = get_session()
    try:
        creds = load_oauth_credentials()
        if not creds:
            return {"error": "未ログインです。トップページからGoogleログインしてください。"}, 401
        if template_id:
            info = copy_template_document(template_id, title, folder_id, creds)
        else:
            info = create_doc_and_append_heading(title, "Transcripts", folder_id, creds)
        doc_id = info["id"]

        items = []
        for tid in ids:
            r = sess.query(Transcript).filter(Transcript.id == str(tid)).first()
            if not r:
                continue
            items.append({"id": r.id, "text": r.transcript_text, "source_name": r.source_name})
        logger.info(f"publish request ids={ids} resolved_items={len(items)}")

        applied = fill_empty_tabs_with_items(doc_id, items, creds)

        rec = PublishHistory(title=title, document_id=doc_id, document_url=info.get("url") or "", applied_count=int(applied))
        sess.add(rec)
        sess.commit()
        logger.info(f"publish doc_id={doc_id} title={title} applied={applied}")
        return {"document_id": doc_id, "document_url": info.get("url"), "applied_count": applied}, 200
    except Exception as e:
        msg = str(e)
        if "storageQuotaExceeded" in msg or "quota has been exceeded" in msg:
             msg = "Google Driveの保存容量がいっぱいです。不要なファイルを削除するか、容量を追加してください。"
        logger.error(f"error publish title={title} err={msg}")
        return {"error": msg}, 500
    finally:
        sess.close()

@app.post("/api/test_heading")
def api_test_heading():
    payload = request.get_json(silent=True) or {}
    heading_text = str(payload.get("heading_text") or "見出しテスト")
    doc_id = payload.get("doc_id")
    folder_id = payload.get("folder_id") or os.getenv("GOOGLE_DRIVE_FOLDER_ID")
    title = payload.get("title") or f"heading_test_{int(time.time())}"
    try:
        creds = load_oauth_credentials()
        if not creds:
            return {"error": "未ログインです。トップページからGoogleログインしてください。"}, 401
        logger.info(f"test_heading heading='{heading_text}' doc_id={doc_id} title={title} folder_id={folder_id}")
        if doc_id:
            info = append_heading_only(doc_id, heading_text, creds)
        else:
            share_email = os.getenv("GOOGLE_SHARE_USER_EMAIL") or None
            share_role = os.getenv("GOOGLE_SHARE_ROLE") or None
            info = create_doc_and_append_heading(title, heading_text, folder_id, creds, share_email, share_role)
        logger.info(f"test_heading result id={info.get('id')} url={info.get('url')}")
        return info, 200
    except Exception as e:
        msg = str(e)
        if "storageQuotaExceeded" in msg or "quota has been exceeded" in msg:
             msg = "Google Driveの保存容量がいっぱいです。不要なファイルを削除するか、容量を追加してください。"
        logger.error(f"error test_heading err={msg}")
        return {"error": msg}, 500

@app.post("/api/test_section")
def api_test_section():
    payload = request.get_json(silent=True) or {}
    transcript_id = str(payload.get("transcript_id") or "").strip()
    if not transcript_id:
        return {"error": "transcript_idが必要です"}, 400
    doc_id = str(payload.get("doc_id") or "").strip()
    folder_id = payload.get("folder_id") or os.getenv("GOOGLE_DRIVE_FOLDER_ID")
    title = payload.get("title") or f"section_test_{int(time.time())}"
    share_email = os.getenv("GOOGLE_SHARE_USER_EMAIL") or None
    share_role = os.getenv("GOOGLE_SHARE_ROLE") or None
    sess = get_session()
    try:
        logger.info(f"test_section transcript_id={transcript_id} doc_id={doc_id} title={title}")
        r = sess.query(Transcript).filter(Transcript.id == transcript_id).first()
        if not r:
            return {"error": "transcriptが見つかりません"}, 404
        creds = load_oauth_credentials()
        if not creds:
            return {"error": "OAuth認証が必要です"}, 400
        if not doc_id:
            drive = build("drive", "v3", credentials=creds)
            metadata: Dict[str, Any] = {"name": title, "mimeType": "application/vnd.google-apps.document"}
            if folder_id:
                metadata["parents"] = [folder_id]
            created = drive.files().create(body=metadata, fields="id,webViewLink", supportsAllDrives=True).execute()
            doc_id = created["id"]
            if share_email:
                try:
                    drive.permissions().create(
                        fileId=doc_id,
                        body={"type": "user", "role": share_role or "writer", "emailAddress": share_email},
                        fields="id",
                        supportsAllDrives=True,
                    ).execute()
                except Exception:
                    pass
        items = [{"id": r.id, "text": r.transcript_text, "source_name": r.source_name}]
        applied = fill_empty_tabs_with_items(doc_id, items, creds)
        logger.info(f"test_section applied doc_id={doc_id} transcript_id={r.id} applied={applied}")
        url = f"https://docs.google.com/document/d/{doc_id}/edit"
        return {"document_id": doc_id, "document_url": url, "applied_count": applied}, 200
    except Exception as e:
        msg = str(e)
        if "storageQuotaExceeded" in msg or "quota has been exceeded" in msg:
             msg = "Google Driveの保存容量がいっぱいです。不要なファイルを削除するか、容量を追加してください。"
        logger.error(f"error test_section err={msg}")
        return {"error": msg}, 500
    finally:
        sess.close()

@app.get("/batches")
def list_batches():
    sess = get_session()
    try:
        rows = sess.query(PublishHistory).order_by(PublishHistory.created_at.desc()).all()
        items = []
        for r in rows:
            items.append({
                "id": r.id,
                "title": r.title,
                "document_id": r.document_id,
                "document_url": r.document_url,
                "applied_count": int(r.applied_count),
                "created_at": r.created_at.isoformat(),
            })
        return {"items": items}, 200
    finally:
        sess.close()


@app.get("/api/debug_quota")
def api_debug_quota():
    try:
        creds = load_oauth_credentials()
        if not creds:
            return {"error": "未ログインです。トップページからGoogleログインしてください。"}, 401
        
        service = build('drive', 'v3', credentials=creds)
        about = service.about().get(fields="user,storageQuota").execute()
        user = about.get('user', {})
        quota = about.get('storageQuota', {})
        
        limit = int(quota.get('limit', 0))
        usage = int(quota.get('usage', 0))
        usage_drive = int(quota.get('usageInDrive', 0))
        usage_trash = int(quota.get('usageInDriveTrash', 0))
        
        return {
            "user": {
                "name": user.get('displayName'),
                "email": user.get('emailAddress')
            },
            "quota": {
                "limit_total": limit,
                "usage_total": usage,
                "usage_drive": usage_drive,
                "usage_trash": usage_trash,
                "percent": round(usage/limit*100, 2) if limit > 0 else 0,
                "is_full": (limit > 0 and usage >= limit)
            }
        }, 200
    except Exception as e:
        return {"error": str(e)}, 500

@app.get("/logs")
def logs():
    try:
        if not os.path.isfile(LOG_FILE_PATH):
            return "", 200, {"Content-Type": "text/plain; charset=utf-8"}
        with open(LOG_FILE_PATH, "r", encoding="utf-8", errors="replace") as f:
            data = f.read()
        tail = "\n".join(data.splitlines()[-500:])
        return tail, 200, {"Content-Type": "text/plain; charset=utf-8"}
    except Exception:
        return "", 200, {"Content-Type": "text/plain; charset=utf-8"}

@app.get("/env_status")
def env_status():
    v = os.getenv("GEMINI_API_KEY", "")
    fp = hashlib.sha256(v.encode("utf-8")).hexdigest()[:12] if v else ""
    return {"gemini_api_key_present": bool(v), "gemini_api_key_fingerprint": fp}, 200


@app.post("/gdrive_create_folder")
def gdrive_create_folder():
    name = request.form.get("name") or f"ASMR_{int(time.time())}"
    parent_id = request.form.get("parent_id") or os.getenv("GOOGLE_DRIVE_FOLDER_ID")
    try:
        info = create_drive_folder(name, parent_id)
        url = info.get("url") or "#"
        err = ""
    except Exception as e:
        url = "#"
        err = str(e)
    return render_template_string("""
<!doctype html>
<html lang=ja>
  <head>
    <meta charset=utf-8 />
    <meta name=viewport content="width=device-width, initial-scale=1" />
    <title>フォルダ作成</title>
    <style>
      body { font-family: ui-sans-serif, system-ui, -apple-system, Segoe UI; background:#0f1220; color:#e6e8f5; display:grid; place-items:center; height:100vh; }
      .card { background:#151931; border:1px solid #2a2f4f; border-radius:16px; padding:1.25rem; }
      a { color:#6c9cff; text-decoration:none; font-weight:600; }
    </style>
  </head>
  <body>
    <div class="card">
      <div>Googleドライブにフォルダを作成しました。</div>
      {% if err %}<div style="margin-top:0.5rem;color:#ff6c6c;">エラー: {{ err }}</div>{% endif %}
      <div style="margin-top:0.5rem;"><a href="{{ url }}" target="_blank">フォルダを開く</a></div>
      <div style="margin-top:0.5rem;"><a href="{{ url_for('index') }}">トップに戻る</a></div>
    </div>
  </body>
</html>
""", url=url, err=err)


@app.get("/gdrive_create_folder")
def gdrive_create_folder_get():
    return redirect(url_for("index"))


@app.get("/oauth/start")
def oauth_start():
    try:
        info = oauth_authorization_url()
        session["oauth_state"] = info.get("state")
        return redirect(info.get("url"))
    except Exception as e:
        msg = str(e)
        if "Installedタイプ" in msg or "Installedタイプのクライアント" in msg:
            try:
                oauth_start_local_server()
                return redirect(url_for("index"))
            except Exception as e2:
                return render_template_string("""
<!doctype html>
<html lang=ja>
  <head>
    <meta charset=utf-8 />
    <meta name=viewport content="width=device-width, initial-scale=1" />
    <title>OAuth エラー</title>
    <style>
      body { font-family: ui-sans-serif, system-ui, -apple-system, Segoe UI; background:#0f1220; color:#e6e8f5; display:grid; place-items:center; height:100vh; }
      .card { background:#151931; border:1px solid #2a2f4f; border-radius:16px; padding:1.25rem; }
      a { color:#6c9cff; text-decoration:none; font-weight:600; }
    </style>
  </head>
  <body>
    <div class="card">
      <div style="font-weight:700;">OAuth開始（Installed）に失敗しました。</div>
      <div style="margin-top:0.5rem;color:#ff6c6c;">エラー: {{ err }}</div>
      <div style="margin-top:0.5rem;">環境変数 <code>GOOGLE_OAUTH_CLIENT_SECRET_PATH</code> と <code>GOOGLE_OAUTH_REDIRECT_URI</code> を確認してください。</div>
      <div style="margin-top:0.5rem;"><a href="{{ url_for('index') }}">トップに戻る</a></div>
    </div>
  </body>
</html>
""", err=str(e2))
        return render_template_string("""
<!doctype html>
<html lang=ja>
  <head>
    <meta charset=utf-8 />
    <meta name=viewport content="width=device-width, initial-scale=1" />
    <title>OAuth エラー</title>
    <style>
      body { font-family: ui-sans-serif, system-ui, -apple-system, Segoe UI; background:#0f1220; color:#e6e8f5; display:grid; place-items:center; height:100vh; }
      .card { background:#151931; border:1px solid #2a2f4f; border-radius:16px; padding:1.25rem; }
      a { color:#6c9cff; text-decoration:none; font-weight:600; }
    </style>
  </head>
  <body>
    <div class="card">
      <div style="font-weight:700;">OAuth開始に失敗しました。</div>
      <div style="margin-top:0.5rem;color:#ff6c6c;">エラー: {{ err }}</div>
      <div style="margin-top:0.5rem;">環境変数 <code>GOOGLE_OAUTH_CLIENT_SECRET_PATH</code> と <code>GOOGLE_OAUTH_REDIRECT_URI</code> を確認してください。</div>
      <div style="margin-top:0.5rem;"><a href="{{ url_for('index') }}">トップに戻る</a></div>
    </div>
  </body>
</html>
""", err=msg)


@app.get("/oauth/callback")
def oauth_callback():
    try:
        state = session.get("oauth_state") or ""
        oauth_exchange_token(request.url, state)
        return redirect(url_for("index"))
    except Exception as e:
        return render_template_string("""
<!doctype html>
<html lang=ja>
  <head>
    <meta charset=utf-8 />
    <meta name=viewport content="width=device-width, initial-scale=1" />
    <title>OAuth エラー</title>
    <style>
      body { font-family: ui-sans-serif, system-ui, -apple-system, Segoe UI; background:#0f1220; color:#e6e8f5; display:grid; place-items:center; height:100vh; }
      .card { background:#151931; border:1px solid #2a2f4f; border-radius:16px; padding:1.25rem; }
      a { color:#6c9cff; text-decoration:none; font-weight:600; }
    </style>
  </head>
  <body>
    <div class="card">
      <div style="font-weight:700;">OAuthコールバックに失敗しました。</div>
      <div style="margin-top:0.5rem;color:#ff6c6c;">エラー: {{ err }}</div>
      <div style="margin-top:0.5rem;">Google Cloudのクライアントの <code>リダイレクトURI</code> と環境変数を確認してください。</div>
      <div style="margin-top:0.5rem;"><a href="{{ url_for('index') }}">トップに戻る</a></div>
    </div>
  </body>
</html>
""", err=str(e))


if __name__ == "__main__":
    host = os.getenv("HOST", "0.0.0.0")
    try:
        port = int(os.getenv("PORT", "5000"))
    except Exception:
        port = 5000
    app.run(host=host, port=port, debug=False)
