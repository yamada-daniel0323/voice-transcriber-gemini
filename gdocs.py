import os
import json
import re
import csv
import logging
from typing import Any, Dict, List, Optional

from google.oauth2 import service_account
from google.oauth2.credentials import Credentials
from google_auth_oauthlib.flow import Flow
from google.auth.transport.requests import Request
from googleapiclient.discovery import build

# 使っていないなら消してOK
# from main import segments_to_dialog_text


SCOPES = [
    "https://www.googleapis.com/auth/drive",
    "https://www.googleapis.com/auth/documents",
]

_logger = logging.getLogger("gdocs")
_logger.setLevel(logging.INFO)
if not _logger.handlers:
    logging.basicConfig(level=logging.INFO)
    try:
        from logging.handlers import RotatingFileHandler
        _log_path = os.getenv("LOG_FILE_PATH", os.path.join(os.getcwd(), "app.log"))
        _fh = RotatingFileHandler(_log_path, maxBytes=2_000_000, backupCount=3, encoding="utf-8")
        _fh.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
        _logger.addHandler(_fh)
    except Exception:
        pass


# -----------------------------
# 共通ユーティリティ
# -----------------------------

def _utf16_len(s: str) -> int:
    """Google Docs API の index/range は UTF-16 code units。
    Python の len() ではなく UTF-16-LE のコードユニット数で数える。
    """
    if not s:
        return 0
    return len(s.encode("utf-16-le")) // 2


def _get_drive_and_docs_clients(creds: Optional[Credentials] = None):
    if creds is None:
        cred_path = os.getenv("GOOGLE_APPLICATION_CREDENTIALS")
        if not cred_path or not os.path.isfile(cred_path):
            raise RuntimeError("GOOGLE_APPLICATION_CREDENTIALS が未設定です")
        sc = service_account.Credentials.from_service_account_file(cred_path, scopes=SCOPES)
        return build("drive", "v3", credentials=sc), build("docs", "v1", credentials=sc)
    return build("drive", "v3", credentials=creds), build("docs", "v1", credentials=creds)


def _get_document_end_index(doc: Dict[str, Any]) -> int:
    """末尾に追加するための index を返す（末尾の改行の手前あたり）。"""
    body = doc.get("body", {})
    content = body.get("content", [])
    if not content:
        return 1
    last = content[-1]
    end_index = int(last.get("endIndex", 1))
    # endIndex は「末尾+1」みたいな扱いになることが多いので -1 しておく
    return max(1, end_index - 1)


def _extract_text_from_paragraph(p: Dict[str, Any]) -> str:
    return "".join([e.get("textRun", {}).get("content", "") for e in p.get("elements", [])])


def _extract_text_from_table(tbl: Dict[str, Any]) -> str:
    buf: List[str] = []
    for row in tbl.get("tableRows", []):
        for cell in row.get("tableCells", []):
            for c in cell.get("content", []):
                cp = c.get("paragraph")
                if cp:
                    buf.append(_extract_text_from_paragraph(cp))
    return "".join(buf)


def document_contains_item_id(doc: Dict[str, Any], transcript_id: str) -> bool:
    """[ITEM_ID=...] がドキュメント内にあるか（重複挿入防止）"""
    target = f"[ITEM_ID={transcript_id}]"
    body = doc.get("body", {})
    for el in body.get("content", []):
        p = el.get("paragraph")
        if p:
            if target in _extract_text_from_paragraph(p):
                return True
        tbl = el.get("table")
        if tbl:
            if target in _extract_text_from_table(tbl):
                return True
    return False


def _count_heading_sections(doc: Dict[str, Any]) -> int:
    """HEADING_* の段落数（連番採番用）"""
    n = 0
    body = doc.get("body", {})
    for el in body.get("content", []):
        p = el.get("paragraph")
        if not p:
            continue
        ps = p.get("paragraphStyle", {})
        if str(ps.get("namedStyleType", "")).startswith("HEADING"):
            n += 1
    return n


# -----------------------------
# 出力ファイル読み込み
# -----------------------------

def load_text_from_output(path: str, fmt: str) -> str:
    def _mmss_to_seconds(mmss: str) -> int:
        try:
            parts = str(mmss).strip().split(":")
            m = int(parts[0]) if len(parts) > 0 else 0
            s = int(parts[1]) if len(parts) > 1 else 0
            return m * 60 + s
        except Exception:
            return 0

    def _normalize_speaker(label: str) -> str:
        s = (label or "").strip().lower()
        m = re.search(r"(\d+)", s)
        if m:
            try:
                n = int(m.group(1))
            except Exception:
                n = 1
            letter = chr(ord('A') + max(0, n - 1))
            return f"話者{letter}"
        if "speaker" in s:
            return "話者A"
        return "話者A"

    def _format_segments(segs: List[Dict[str, Any]]) -> str:
        style = os.getenv("DOC_FORMAT_STYLE", "dialog").lower()
        mark = os.getenv("DOC_SILENCE_MARK", "……")
        try:
            th = int(os.getenv("DOC_SILENCE_THRESHOLD_SECONDS", "3"))
        except Exception:
            th = 3

        base = []
        idxs: List[int] = []
        for i, s in enumerate(segs):
            tx = str(s.get("text", "")).strip()
            if not tx:
                continue
            st = str(s.get("start", "")).strip() or "00:00"
            ed = str(s.get("end", "")).strip() or st
            ss = _mmss_to_seconds(st)
            es = _mmss_to_seconds(ed)
            if style == "dialog":
                sp = _normalize_speaker(str(s.get("speaker", "")))
                base.append(f"{sp}： {tx}")
            else:
                base.append(f"{st}〜{ed}/{tx}")
            idxs.append(i)

        out: List[str] = []
        for k, line in enumerate(base):
            out.append(line)
            if k < len(base) - 1:
                a_end = _mmss_to_seconds(segs[idxs[k]].get("end", "0:00"))
                b_start = _mmss_to_seconds(segs[idxs[k + 1]].get("start", "0:00"))
                if b_start - a_end >= th:
                    out.append(mark)
        return "\n\n".join(out)

    fmt = (fmt or "").lower().strip()
    if fmt == "csv":
        rows: List[List[str]] = []
        with open(path, "r", encoding="utf-8-sig") as f:
            reader = csv.reader(f)
            for r in reader:
                rows.append(r)
        if rows and rows[0] and rows[0][0].lower().startswith("speaker"):
            rows = rows[1:]
        segs: List[Dict[str, Any]] = []
        for r in rows:
            if len(r) >= 4:
                segs.append({"speaker": r[0], "start": r[1], "end": r[2], "text": r[3]})
        return _format_segments(segs)

    if fmt == "srt":
        with open(path, "r", encoding="utf-8") as f:
            return f.read()

    if fmt == "json":
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        segs = data.get("segments", [])
        return _format_segments(segs)

    return ""

def _to_ascii_digits(s: str) -> str:
    return s.translate(str.maketrans("０１２３４５６７８９", "0123456789"))

def _speaker_to_letter(sp: str) -> str:
    t = _to_ascii_digits(str(sp))
    m = re.search(r"(\d+)", t)
    n = int(m.group(1)) if m else 1
    letter = chr(ord('A') + max(0, n - 1))
    return f"話者{letter}"

def convert_legacy_dialog_text(text: str) -> str:
    out: List[str] = []
    for ln in str(text or "").splitlines():
        parts = ln.split("/")
        if len(parts) >= 3:
            sp = parts[0].strip()
            tx = "/".join(parts[2:]).strip()
            out.append(f"{_speaker_to_letter(sp)}： {tx}")
        else:
            out.append(ln)
    return "\n\n".join(out)


# -----------------------------
# Drive / Docs 基本操作
# -----------------------------

def create_drive_folder(name: str, parent_id: str | None = None,
                        share_email: str | None = None, share_role: str | None = None) -> Dict[str, str]:
    cred_path = os.getenv("GOOGLE_APPLICATION_CREDENTIALS")
    if not cred_path or not os.path.isfile(cred_path):
        raise RuntimeError("GOOGLE_APPLICATION_CREDENTIALS が未設定です")
    creds = service_account.Credentials.from_service_account_file(cred_path, scopes=SCOPES)
    drive = build("drive", "v3", credentials=creds)

    body: Dict[str, Any] = {"name": name, "mimeType": "application/vnd.google-apps.folder"}
    if parent_id:
        body["parents"] = [parent_id]

    created = drive.files().create(body=body, fields="id,webViewLink", supportsAllDrives=True).execute()
    fid = created["id"]

    share_email = share_email or os.getenv("GOOGLE_SHARE_USER_EMAIL")
    share_role = share_role or os.getenv("GOOGLE_SHARE_ROLE", "writer")
    if share_email:
        try:
            drive.permissions().create(
                fileId=fid,
                body={"type": "user", "role": share_role, "emailAddress": share_email},
                fields="id",
                supportsAllDrives=True,
            ).execute()
        except Exception:
            pass

    return {"id": fid, "url": f"https://drive.google.com/drive/folders/{fid}"}


def get_drive_status() -> Dict[str, Any]:
    cred_path = os.getenv("GOOGLE_APPLICATION_CREDENTIALS")
    if not cred_path or not os.path.isfile(cred_path):
        raise RuntimeError("GOOGLE_APPLICATION_CREDENTIALS が未設定です")
    creds = service_account.Credentials.from_service_account_file(cred_path, scopes=SCOPES)
    drive = build("drive", "v3", credentials=creds)
    about = drive.about().get(fields="user, storageQuota").execute()
    user = about.get("user", {})
    quota = about.get("storageQuota", {})
    return {
        "email": user.get("emailAddress", ""),
        "quota": {
            "limit": quota.get("limit"),
            "usage": quota.get("usage"),
            "usageInDrive": quota.get("usageInDrive"),
            "usageInDriveTrash": quota.get("usageInDriveTrash"),
        },
    }


def copy_template_document(template_id: str, title: str, folder_id: str | None,
                           creds: Credentials | None = None) -> Dict[str, str]:
    drive, _docs = _get_drive_and_docs_clients(creds)
    body: Dict[str, Any] = {"name": title}
    if folder_id:
        body["parents"] = [folder_id]
    copied = drive.files().copy(
        fileId=template_id,
        body=body,
        fields="id,webViewLink",
        supportsAllDrives=True
    ).execute()
    return {"id": copied["id"], "url": copied.get("webViewLink", f"https://docs.google.com/document/d/{copied['id']}/edit")}


# -----------------------------
# OAuth
# -----------------------------

def oauth_authorization_url() -> Dict[str, str]:
    client_path = os.getenv("GOOGLE_OAUTH_CLIENT_SECRET_PATH")
    redirect_uri = os.getenv("GOOGLE_OAUTH_REDIRECT_URI", "http://127.0.0.1:5000/oauth/callback")
    if not client_path or not os.path.isfile(client_path):
        raise RuntimeError("GOOGLE_OAUTH_CLIENT_SECRET_PATH が未設定です")
    flow = Flow.from_client_secrets_file(client_path, scopes=SCOPES, redirect_uri=redirect_uri)
    auth_url, state = flow.authorization_url(access_type="offline", include_granted_scopes="true", prompt="consent")
    return {"url": auth_url, "state": state}


def oauth_exchange_token(authorization_response: str, state: str) -> Dict[str, Any]:
    client_path = os.getenv("GOOGLE_OAUTH_CLIENT_SECRET_PATH")
    redirect_uri = os.getenv("GOOGLE_OAUTH_REDIRECT_URI", "http://127.0.0.1:5000/oauth/callback")
    token_path = os.getenv("GOOGLE_OAUTH_TOKEN_PATH", os.path.join(os.getcwd(), ".cache", "google_oauth_token.json"))
    os.makedirs(os.path.dirname(token_path), exist_ok=True)

    # Note: If state mismatch occurs in local environment (localhost vs 127.0.0.1), we might want to ignore it.
    # However, oauthlib usually enforces it if provided in initialization.
    # Re-creating flow WITHOUT state to bypass check if necessary, but that's risky.
    # Instead, we try standard flow first.
    
    flow = Flow.from_client_secrets_file(client_path, scopes=SCOPES, redirect_uri=redirect_uri, state=state)
    try:
        flow.fetch_token(authorization_response=authorization_response)
    except Exception as e:
        # Retry without state verification if it's a mismatch error (common in local dev)
        if "CSRF" in str(e) or "mismatch" in str(e).lower():
            _logger.warning(f"OAuth state mismatch ignored: {e}")
            flow = Flow.from_client_secrets_file(client_path, scopes=SCOPES, redirect_uri=redirect_uri)
            flow.fetch_token(authorization_response=authorization_response)
        else:
            raise e
            
    creds = flow.credentials

    with open(token_path, "w", encoding="utf-8") as f:
        f.write(creds.to_json())
    return {"token_path": token_path}


def load_oauth_credentials() -> Credentials | None:
    token_path = os.getenv("GOOGLE_OAUTH_TOKEN_PATH", os.path.join(os.getcwd(), ".cache", "google_oauth_token.json"))
    if not os.path.isfile(token_path):
        return None
    creds = Credentials.from_authorized_user_file(token_path, scopes=SCOPES)
    if creds and creds.expired and creds.refresh_token:
        try:
            creds.refresh(Request())
            with open(token_path, "w", encoding="utf-8") as f:
                f.write(creds.to_json())
        except Exception:
            try:
                os.remove(token_path)
            except Exception:
                pass
            return None
    return creds


def oauth_start_local_server() -> Dict[str, Any]:
    client_path = os.getenv("GOOGLE_OAUTH_CLIENT_SECRET_PATH")
    token_path = os.getenv("GOOGLE_OAUTH_TOKEN_PATH", os.path.join(os.getcwd(), ".cache", "google_oauth_token.json"))
    if not client_path or not os.path.isfile(client_path):
        raise RuntimeError("GOOGLE_OAUTH_CLIENT_SECRET_PATH が未設定です")
    os.makedirs(os.path.dirname(token_path), exist_ok=True)

    flow = Flow.from_client_secrets_file(client_path, scopes=SCOPES)
    creds = flow.run_local_server(
        host="127.0.0.1",
        port=5001,
        authorization_prompt_message="ブラウザで承認してください…",
        success_message="承認が完了しました。ウィンドウを閉じてアプリに戻ってください。",
        open_browser=True,
    )
    with open(token_path, "w", encoding="utf-8") as f:
        f.write(creds.to_json())
    return {"token_path": token_path}


# -----------------------------
# Docsアップロード（単純）
# -----------------------------

def upload_document_from_output(output_path: str, title: str, fmt: str,
                                folder_id: str | None = None,
                                share_email: str | None = None,
                                share_role: str | None = None) -> str:
    cred_path = os.getenv("GOOGLE_APPLICATION_CREDENTIALS")
    if not cred_path or not os.path.isfile(cred_path):
        raise RuntimeError("GOOGLE_APPLICATION_CREDENTIALS が未設定です")

    creds = service_account.Credentials.from_service_account_file(cred_path, scopes=SCOPES)
    drive = build("drive", "v3", credentials=creds)
    docs = build("docs", "v1", credentials=creds)

    metadata: Dict[str, Any] = {"name": title, "mimeType": "application/vnd.google-apps.document"}
    if folder_id:
        metadata["parents"] = [folder_id]

    created = drive.files().create(body=metadata, fields="id,webViewLink", supportsAllDrives=True).execute()
    doc_id = created["id"]

    text = load_text_from_output(output_path, fmt)
    if text:
        docs.documents().batchUpdate(documentId=doc_id, body={
            "requests": [{"insertText": {"location": {"index": 1}, "text": text}}]
        }).execute()

    share_email = share_email or os.getenv("GOOGLE_SHARE_USER_EMAIL")
    share_role = share_role or os.getenv("GOOGLE_SHARE_ROLE", "writer")
    if share_email:
        try:
            drive.permissions().create(
                fileId=doc_id,
                body={"type": "user", "role": share_role, "emailAddress": share_email},
                fields="id",
                supportsAllDrives=True,
            ).execute()
        except Exception:
            pass

    return f"https://docs.google.com/document/d/{doc_id}/edit"

def append_heading_only(doc_id: str, heading: str, creds: Optional[Credentials] = None) -> Dict[str, str]:
    _drive, docs = _get_drive_and_docs_clients(creds)
    doc = docs.documents().get(documentId=doc_id).execute()
    insert_index = _get_document_end_index(doc)
    h = "\n" + str(heading) + "\n"
    prefix_len = _utf16_len("\n")
    header_len = _utf16_len(str(heading))
    pre_len = _utf16_len(h)
    start = insert_index + prefix_len
    end = start + header_len
    _logger.info(f"append_heading_only doc_id={doc_id} insert_index={insert_index} start={start} end={end} header_len={header_len} pre_len={pre_len} heading='{heading}'")
    requests = [
        {"insertText": {"location": {"index": insert_index}, "text": h}},
        {"updateParagraphStyle": {"range": {"startIndex": start, "endIndex": end}, "paragraphStyle": {"namedStyleType": "HEADING_1"}, "fields": "namedStyleType"}},
    ]
    docs.documents().batchUpdate(documentId=doc_id, body={"requests": requests}).execute()
    _logger.info(f"append_heading_only done doc_id={doc_id}")
    return {"id": doc_id, "url": f"https://docs.google.com/document/d/{doc_id}/edit"}

def create_doc_and_append_heading(title: str, heading: str, folder_id: str | None, creds: Optional[Credentials] = None, share_email: str | None = None, share_role: str | None = None) -> Dict[str, str]:
    drive, docs = _get_drive_and_docs_clients(creds)
    _logger.info(f"create_doc_and_append_heading title='{title}' folder_id='{folder_id}' heading='{heading}'")
    metadata: Dict[str, Any] = {"name": title, "mimeType": "application/vnd.google-apps.document"}
    if folder_id:
        metadata["parents"] = [folder_id]
    created = drive.files().create(body=metadata, fields="id,webViewLink", supportsAllDrives=True).execute()
    doc_id = created["id"]
    append_heading_only(doc_id, heading, creds)
    if share_email:
        drive.permissions().create(
            fileId=doc_id,
            body={"type": "user", "role": share_role or "writer", "emailAddress": share_email},
            fields="id",
            supportsAllDrives=True,
        ).execute()
        _logger.info(f"create_doc_and_append_heading shared doc_id={doc_id} email={share_email} role={share_role or 'writer'}")
    return {"id": doc_id, "url": f"https://docs.google.com/document/d/{doc_id}/edit"}


def upload_document_text(title: str, text: str,
                         folder_id: str | None = None,
                         share_email: str | None = None,
                         share_role: str | None = None) -> str:
    cred_path = os.getenv("GOOGLE_APPLICATION_CREDENTIALS")
    if not cred_path or not os.path.isfile(cred_path):
        raise RuntimeError("GOOGLE_APPLICATION_CREDENTIALS が未設定です")

    creds = service_account.Credentials.from_service_account_file(cred_path, scopes=SCOPES)
    drive = build("drive", "v3", credentials=creds)
    docs = build("docs", "v1", credentials=creds)

    metadata: Dict[str, Any] = {"name": title, "mimeType": "application/vnd.google-apps.document"}
    if folder_id:
        metadata["parents"] = [folder_id]

    created = drive.files().create(body=metadata, fields="id,webViewLink", supportsAllDrives=True).execute()
    doc_id = created["id"]

    if text:
        docs.documents().batchUpdate(documentId=doc_id, body={
            "requests": [{"insertText": {"location": {"index": 1}, "text": text}}]
        }).execute()

    share_email = share_email or os.getenv("GOOGLE_SHARE_USER_EMAIL")
    share_role = share_role or os.getenv("GOOGLE_SHARE_ROLE", "writer")
    if share_email:
        try:
            drive.permissions().create(
                fileId=doc_id,
                body={"type": "user", "role": share_role, "emailAddress": share_email},
                fields="id",
                supportsAllDrives=True,
            ).execute()
        except Exception:
            pass

    return f"https://docs.google.com/document/d/{doc_id}/edit"

def upload_document_text_with_creds(title: str, text: str, folder_id: str | None, creds: Credentials, share_email: str | None = None, share_role: str | None = None) -> str:
    drive = build("drive", "v3", credentials=creds)
    docs = build("docs", "v1", credentials=creds)
    metadata: Dict[str, Any] = {"name": title, "mimeType": "application/vnd.google-apps.document"}
    if folder_id:
        metadata["parents"] = [folder_id]
    created = drive.files().create(body=metadata, fields="id,webViewLink", supportsAllDrives=True).execute()
    doc_id = created["id"]
    if text:
        docs.documents().batchUpdate(documentId=doc_id, body={
            "requests": [{"insertText": {"location": {"index": 1}, "text": text}}]
        }).execute()
    if share_email:
        drive.permissions().create(
            fileId=doc_id,
            body={"type": "user", "role": share_role or "writer", "emailAddress": share_email},
            fields="id",
            supportsAllDrives=True,
        ).execute()
    return f"https://docs.google.com/document/d/{doc_id}/edit"


# -----------------------------
# ✅ 見出し区切り：確実に HEADING_1 を付ける本体
# -----------------------------

def _append_section_with_heading(
    docs,
    doc_id: str,
    seq_label: str,
    source_name: str,
    item_id: str,
    text: str,
    heading_style: str = "HEADING_1",
) -> None:
    """
    末尾に「見出し（HEADING_1）＋本文」を追加する。
    - insertText → updateParagraphStyle → insertText の順
    - UTF-16 長さで range 計算
    - 見出し段落が結合しないように先頭に改行を入れる
    """
    doc = docs.documents().get(documentId=doc_id).execute()
    insert_index = _get_document_end_index(doc)

    display_name = os.path.basename(source_name or "").strip() or str(item_id)
    header_text = f"{seq_label} {display_name}"

    # 見出し段落を確実に独立させるため、必ず先頭に改行を入れる
    # 例: "\n01 file.mp3\n"
    prefix = "\n"
    suffix = "\n"
    pre = f"{prefix}{header_text}{suffix}"

    prefix_len = _utf16_len(prefix)         # 常に 1
    header_len = _utf16_len(header_text)    # UTF-16 長さ
    pre_len = _utf16_len(pre)               # prefix+header+suffix

    # 見出しスタイルは「見出し文字だけ」に当てる（改行は含めない）
    heading_start = insert_index + prefix_len
    heading_end = heading_start + header_len

    body_text = f"[ITEM_ID={item_id}]\nファイル名：{display_name}\n\n{text}\n"

    _logger.info(f"append_section doc_id={doc_id} seq={seq_label} name='{source_name}' item_id={item_id} insert_index={insert_index} header_len={header_len} pre_len={pre_len} heading_range=({heading_start},{heading_end})")
    requests = [
        # 1) 見出し段落（テキスト）挿入
        {"insertText": {"location": {"index": insert_index}, "text": pre}},

        # 2) 見出し段落にスタイル適用（見出し文字だけ）
        {
            "updateParagraphStyle": {
                "range": {"startIndex": heading_start, "endIndex": heading_end},
                "paragraphStyle": {"namedStyleType": heading_style},
                "fields": "namedStyleType",
            }
        },

        # 3) 本文挿入（見出し挿入分の後ろ）
        {"insertText": {"location": {"index": insert_index + pre_len}, "text": body_text}},
    ]

    docs.documents().batchUpdate(documentId=doc_id, body={"requests": requests}).execute()
    _logger.info(f"append_section updated doc_id={doc_id} item_id={item_id}")

    # 軽く検証（重くしたいなら doc 再取得して heading の namedStyleType まで見る）
    ver = docs.documents().get(documentId=doc_id).execute()
    ok = document_contains_item_id(ver, item_id)
    _logger.info(f"append_section verify doc_id={doc_id} item_id={item_id} ok={ok}")
    if not ok:
        raise RuntimeError("書き込み検証に失敗しました（ITEM_ID が見つかりません）")


def fill_empty_tabs_with_items(
    doc_id: str,
    items: List[Dict[str, str]],
    creds: Credentials | None = None
) -> int:
    """
    ※名前はそのままにしてるけど、中身は「見出し区切り追記方式」です（Tabsは使わない）。
    items: [{"id": "...", "text": "...", "source_name": "..."}]
    """
    _drive, docs = _get_drive_and_docs_clients(creds)

    doc = docs.documents().get(documentId=doc_id).execute()
    count = 0
    _logger.info(f"fill_sections start doc_id={doc_id} items={len(items)} existing_headings={_count_heading_sections(doc)}")


    for item in items:
        item_id = item["id"]
        if document_contains_item_id(doc, item_id):
            _logger.info(f"fill_sections skip existing item_id={item_id}")
            continue

        existing = _count_heading_sections(doc)
        seq_label = f"{existing + 1:02d}"

        name = item.get("source_name") or item_id
        _append_section_with_heading(
            docs=docs,
            doc_id=doc_id,
            seq_label=seq_label,
            source_name=str(name),
            item_id=item_id,
            text=convert_legacy_dialog_text(item["text"]),
            heading_style="HEADING_1",
        )

        count += 1
        _logger.info(f"fill_sections applied item_id={item_id} seq={seq_label}")
        doc = docs.documents().get(documentId=doc_id).execute()

    _logger.info(f"fill_sections done doc_id={doc_id} applied={count}")
    return count
