import argparse
import json
import os
import sys
import mimetypes
import base64
import re
import time
import logging
from typing import List, Dict, Any

from google import genai
from google.genai import types


logger = logging.getLogger("app")

def ensure_api_key() -> None:
    if not os.getenv("GEMINI_API_KEY"):
        print("環境変数 GEMINI_API_KEY を設定してください。", file=sys.stderr)
        sys.exit(1)


def guess_mime(path: str) -> str:
    mt, _ = mimetypes.guess_type(path)
    return mt or "application/octet-stream"


def build_schema() -> Dict[str, Any]:
    return {
        "type": "object",
        "properties": {
            "segments": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "speaker": {"type": "string"},
                        "start": {"type": "string"},
                        "end": {"type": "string"},
                        "text": {"type": "string"},
                    },
                    "required": ["speaker", "start", "end", "text"],
                },
            }
        },
        "required": ["segments"],
    }


def build_segments_array_schema() -> Dict[str, Any]:
    return {
        "type": "array",
        "items": {
            "type": "object",
            "properties": {
                "speaker": {"type": "string"},
                "start": {"type": "string"},
                "end": {"type": "string"},
                "text": {"type": "string"},
            },
            "required": ["speaker", "start", "end", "text"],
        },
    }


def safe_json_loads(s: str) -> Any:
    t = str(s or "").strip()
    if not t:
        raise ValueError("empty")
    if t.startswith("```"):
        t = re.sub(r"^```[a-zA-Z0-9_\-]*\n", "", t)
        t = re.sub(r"\n```\s*$", "", t)
    try:
        return json.loads(t)
    except Exception:
        objs = list(re.finditer(r"\{[\s\S]*?\}", t))
        arrs = list(re.finditer(r"\[[\s\S]*?\]", t))
        m = None
        if arrs:
            m = arrs[-1]
        elif objs:
            m = objs[-1]
        if not m:
            raise
        core = t[m.start():m.end()]
        return json.loads(core)


def transcribe_with_diarization(audio_path: str, model: str, output_format: str = "json", api_key: str | None = None, expected_speakers: int | None = None, upload_display_name: str | None = None) -> Any:
    client = genai.Client(api_key=api_key) if api_key else genai.Client()
    try:
        if upload_display_name:
            file = client.files.upload(file=audio_path, display_name=upload_display_name)
        else:
            file = client.files.upload(file=audio_path)
    except Exception:
        # Fallback: ensure ASCII-only display name to avoid header encoding errors
        import re as _re
        bn = os.path.basename(audio_path)
        safe = _re.sub(r"[^A-Za-z0-9_.-]", "_", bn)
        file = client.files.upload(file=audio_path, display_name=safe)

    if output_format == "csv":
        prompt = (
            "音声を話者分離して、CSV形式で返してください。"
            "ヘッダーは 'speaker,start,end,text'。各行は1セグメント。"
            "時刻はMM:SS形式。余分な説明やコードブロックは出力しないでください。"
            "出力言語は日本語のみ。括弧内のノンバーバル表現（例：ため息・笑い）も日本語で表記してください。英語は使用しないでください。"
            + (f"話者数は{expected_speakers}人に固定し、話者ラベルは 'Speaker 1' 〜 'Speaker {expected_speakers}' のみを使用してください。" if expected_speakers else "")
            + "逐語で書き起こし、フィラー（ん、えー、あの など）や言い直し、ため息・笑い等の発話上の表現も省略せずに含めてください。言い換えや要約はしないでください。"
        )
        config = types.GenerateContentConfig(
            temperature=0.2,
            max_output_tokens=8192,
        )
        attempts = 0
        while True:
            attempts += 1
            try:
                resp = client.models.generate_content(
                    model=model,
                    contents=[prompt, file],
                    config=config,
                )
            except Exception as e:
                s = str(e)
                if "429" in s and ("RESOURCE_EXHAUSTED" in s or "quota" in s):
                    if "PerDay" in s or "FreeTier" in s or "PerDayPerProject" in s:
                        raise RuntimeError("日次レート制限に達しました。使用量と課金設定を確認してください。")
                    m = re.search(r"retryDelay'?\s*[:=]\s*'?([0-9]+)s", s)
                    d = int(m.group(1)) if m else 30
                    time.sleep(min(d, 60))
                    if attempts < 5:
                        continue
                raise
            break
        text = getattr(resp, "text", None)
        if isinstance(text, str) and text.strip():
            return text
        candidates = getattr(resp, "candidates", []) or []
        for c in candidates:
            content = getattr(c, "content", None)
            parts = getattr(content, "parts", []) if content else []
            for p in parts:
                pt = getattr(p, "text", None)
                if isinstance(pt, str) and pt.strip():
                    return pt
        raise RuntimeError("CSVテキストの取得に失敗しました。")
    else:
        def _remove_code_fences(s: str) -> str:
            t = s.strip()
            if t.startswith("```"):
                t = re.sub(r"^```[a-zA-Z0-9_\-]*\n", "", t)
                t = re.sub(r"\n```\s*$", "", t)
            return t
        def _csv_to_segments(text: str) -> Any:
            import csv
            raw = _remove_code_fences(text)
            rows = list(csv.reader(raw.splitlines()))
            if rows and rows[0] and rows[0][0].lower().startswith("speaker"):
                rows = rows[1:]
            segs: List[Dict[str, Any]] = []
            for r in rows:
                if len(r) >= 4:
                    segs.append({
                        "speaker": r[0],
                        "start": r[1],
                        "end": r[2],
                        "text": r[3],
                    })
            return {"segments": segs}
        def _csv_fallback() -> Any:
            cfg = types.GenerateContentConfig(
                temperature=0.2,
                max_output_tokens=8192,
            )
            prm = (
                "音声を話者分離して、CSV形式で返してください。"
                "ヘッダーは 'speaker,start,end,text'。各行は1セグメント。"
                "時刻はMM:SS形式。余分な説明やコードブロックは出力しないでください。"
                "出力言語は日本語のみ。括弧内のノンバーバル表現（例：ため息・笑い）も日本語で表記してください。英語は使用しないでください。"
                + (f"話者数は{expected_speakers}人に固定し、話者ラベルは 'Speaker 1' 〜 'Speaker {expected_speakers}' のみを使用してください。" if expected_speakers else "")
                + "逐語で書き起こし、フィラー（ん、えー、あの など）や言い直し、ため息・笑い等の発話上の表現も省略せずに含めてください。言い換えや要約はしないでください。"
            )
            att = 0
            while True:
                att += 1
                try:
                    r = client.models.generate_content(
                        model=model,
                        contents=[prm, file],
                        config=cfg,
                    )
                except Exception as e:
                    s = str(e)
                    if "429" in s and ("RESOURCE_EXHAUSTED" in s or "quota" in s):
                        if "PerDay" in s or "FreeTier" in s or "PerDayPerProject" in s:
                            raise RuntimeError("日次レート制限に達しました。使用量と課金設定を確認してください。")
                        m = re.search(r"retryDelay'?\s*[:=]\s*'?([0-9]+)s", s)
                        d = int(m.group(1)) if m else 30
                        time.sleep(min(d, 60))
                        if att < 3:
                            continue
                    raise
                break
            txt = getattr(r, "text", None)
            if isinstance(txt, str) and txt.strip():
                return _csv_to_segments(txt)
            cds = getattr(r, "candidates", []) or []
            for c in cds:
                content = getattr(c, "content", None)
                parts = getattr(content, "parts", []) if content else []
                for p in parts:
                    pt = getattr(p, "text", None)
                    if isinstance(pt, str) and pt.strip():
                        return _csv_to_segments(pt)
            raise RuntimeError("CSVフォールバックの取得に失敗しました。")
        prompt = (
            "音声を会話セグメントのJSON配列のみで返してください。"
            "各要素は speaker/start/end/text の4キーのみを含みます。"
            "説明文・コードフェンス・Markdown・余分な文字は一切含めないでください。"
            "時刻はMM:SS形式、日本語のみ、ノンバーバル表現は括弧で日本語表記。"
            + (f"話者数は{expected_speakers}人に固定し、ラベルは 'Speaker 1'〜'Speaker {expected_speakers}' のみ。" if expected_speakers else "")
            + "逐語で書き起こし、フィラーや言い直し等も省略しないでください。"
        )
        config = types.GenerateContentConfig(
            response_mime_type="application/json",
            response_schema=build_segments_array_schema(),
            temperature=0.2,
            max_output_tokens=8192,
        )
        attempts = 0
        while True:
            attempts += 1
            try:
                resp = client.models.generate_content(
                    model=model,
                    contents=[prompt, file],
                    config=config,
                )
            except Exception as e:
                s = str(e)
                if "429" in s and ("RESOURCE_EXHAUSTED" in s or "quota" in s):
                    if "PerDay" in s or "FreeTier" in s or "PerDayPerProject" in s:
                        raise RuntimeError("日次レート制限に達しました。使用量と課金設定を確認してください。")
                    m = re.search(r"retryDelay'?\s*[:=]\s*'?([0-9]+)s", s)
                    d = int(m.group(1)) if m else 30
                    time.sleep(min(d, 60))
                    if attempts < 3:
                        continue
                raise
            break
        parsed = getattr(resp, "parsed", None)
        if parsed is not None:
            if isinstance(parsed, list):
                return {"segments": parsed}
            if isinstance(parsed, dict) and isinstance(parsed.get("segments"), list):
                return {"segments": parsed.get("segments")}
        raw = None
        t = getattr(resp, "text", None)
        if isinstance(t, str) and t.strip():
            raw = t
        if not raw:
            candidates = getattr(resp, "candidates", []) or []
            for c in candidates:
                content = getattr(c, "content", None)
                parts = getattr(content, "parts", []) if content else []
                for p in parts:
                    inline = getattr(p, "inline_data", None)
                    if inline and getattr(inline, "mime_type", "") == "application/json":
                        b = getattr(inline, "data", "")
                        if b:
                            try:
                                txt = base64.b64decode(b).decode("utf-8", errors="replace")
                                raw = txt
                                break
                            except Exception:
                                continue
                    pt = getattr(p, "text", None)
                    if isinstance(pt, str) and pt.strip():
                        raw = pt
                        break
                if raw:
                    break
        if raw:
            try:
                obj = safe_json_loads(raw)
            except Exception:
                logger.error("JSON parse failed raw=%r", raw)
                try:
                    return _csv_fallback()
                except Exception:
                    raise RuntimeError("JSONの解析に失敗しました。")
            if isinstance(obj, list):
                return {"segments": obj}
            if isinstance(obj, dict) and isinstance(obj.get("segments"), list):
                return {"segments": obj.get("segments")}
            try:
                return _csv_fallback()
            except Exception:
                raise RuntimeError("JSONの解析に失敗しました。")
        try:
            return _csv_fallback()
        except Exception:
            raise RuntimeError("JSONの解析に失敗しました。")


def mmss_to_srt_timestamp(mmss: str) -> str:
    parts = mmss.split(":")
    if len(parts) != 2:
        return f"00:00:00,000"
    m = int(parts[0]) if parts[0].isdigit() else 0
    s = int(parts[1]) if parts[1].isdigit() else 0
    return f"00:{m:02d}:{s:02d},000"


def to_srt(segments: List[Dict[str, Any]]) -> str:
    lines = []
    for i, seg in enumerate(segments, start=1):
        start = mmss_to_srt_timestamp(str(seg.get("start", "00:00")))
        end = mmss_to_srt_timestamp(str(seg.get("end", "00:00")))
        speaker = seg.get("speaker", "Speaker")
        text = seg.get("text", "")
        lines.append(str(i))
        lines.append(f"{start} --> {end}")
        lines.append(f"{speaker}: {text}")
        lines.append("")
    return "\n".join(lines).strip() + "\n"


def save_output(data: Any, fmt: str, out_path: str) -> None:
    if fmt == "json":
        with open(out_path, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
    elif fmt == "srt":
        srt = to_srt(data.get("segments", [])) if isinstance(data, dict) else ""
        with open(out_path, "w", encoding="utf-8") as f:
            f.write(srt)
    elif fmt == "csv":
        if isinstance(data, str):
            text = "\n".join([line for line in data.splitlines() if not line.strip().startswith("```")])
            with open(out_path, "w", encoding="utf-8-sig", newline="") as f:
                f.write(text if text.endswith("\n") else text + "\n")
        else:
            import csv
            segments = data.get("segments", []) if isinstance(data, dict) else []
            with open(out_path, "w", encoding="utf-8-sig", newline="") as f:
                writer = csv.writer(f)
                writer.writerow(["speaker", "start", "end", "text"])
                for seg in segments:
                    writer.writerow([
                        seg.get("speaker", ""),
                        seg.get("start", ""),
                        seg.get("end", ""),
                        seg.get("text", ""),
                    ])
    else:
        print("未対応の出力形式です。", file=sys.stderr)
        sys.exit(3)


def _normalize_speaker(label: str) -> str:
    s = (label or "").strip().lower()
    m = re.search(r"(\d+)", s)
    if m:
        try:
            n = int(m.group(1))
        except Exception:
            n = 1
        letter = chr(ord('A') + max(0, n - 1))
        return "話者" + letter
    if "speaker" in s:
        return "話者A"
    return "話者A"


def _mmss_to_seconds(mmss: str) -> int:
    try:
        parts = str(mmss).strip().split(":")
        m = int(parts[0]) if len(parts) > 0 else 0
        s = int(parts[1]) if len(parts) > 1 else 0
        return m * 60 + s
    except Exception:
        return 0


def segments_to_dialog_text(segs: List[Dict[str, Any]]) -> str:
    lines: List[str] = []
    for s in segs:
        sp = _normalize_speaker(str(s.get("speaker", "")))
        tx = str(s.get("text", ""))
        if tx:
            lines.append(f"{sp}： {tx}")
    return "\n".join(lines)


def build_final_document(scenes: List[Dict[str, str]], title: str) -> str:
    out: List[str] = [f"# ASMR台本｜{title}", "", "---"]
    for i, sc in enumerate(scenes, start=1):
        n = f"{i:02d}"
        out.append("")
        out.append(f"## Scene{n}｜（動画{n}）")
        out.append(f"- 音声ファイル：{sc['file_name']}")
        out.append("【文字起こし】")
        out.append(sc["text"])
        out.append("")
        out.append("---")
    return "\n".join(out).strip()


def parse_args() -> argparse.Namespace:
    p = argparse.ArgumentParser(description="Gemini話者分離式文字起こしツール")
    p.add_argument("audio", help="入力音声ファイルパス")
    p.add_argument("--model", default="gemini-2.5-flash", help="使用モデル名")
    p.add_argument("--format", choices=["json", "srt", "csv"], default="json", help="出力形式")
    p.add_argument("--out", default="transcript.json", help="出力ファイルパス")
    return p.parse_args()


def main() -> None:
    args = parse_args()
    ensure_api_key()
    if not os.path.isfile(args.audio):
        print("音声ファイルが見つかりません。", file=sys.stderr)
        sys.exit(1)
    mime = guess_mime(args.audio)
    if not mime.startswith("audio/"):
        print("音声ファイルではありません。", file=sys.stderr)
        sys.exit(1)

    result = transcribe_with_diarization(args.audio, args.model, args.format)
    save_output(result, args.format, args.out)
    print(f"出力完了: {args.out}")


if __name__ == "__main__":
    main()
