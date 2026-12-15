import os
import sys
import json
import argparse
import logging
from typing import Any, Dict, List

sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))
from main import transcribe_with_diarization
from app import _load_env_files  # type: ignore
from werkzeug.utils import secure_filename


def mmss_to_seconds(mmss: str) -> int:
    t = str(mmss).strip()
    parts = t.split(":")
    m = int(parts[0]) if len(parts) > 0 and parts[0].isdigit() else 0
    s = int(parts[1]) if len(parts) > 1 and parts[1].isdigit() else 0
    return m * 60 + s


def seconds_to_mmss(sec: int) -> str:
    if sec < 0:
        sec = 0
    m = sec // 60
    s = sec % 60
    return f"{m:02d}:{s:02d}"


def parse_args() -> argparse.Namespace:
    p = argparse.ArgumentParser()
    p.add_argument("chunk_dir", help="チャンクWAVのディレクトリ")
    p.add_argument("--model", default=os.getenv("DEFAULT_MODEL", "gemini-2.5-flash"))
    p.add_argument("--out", required=True, help="出力JSONファイルパス")
    p.add_argument("--offset-seconds", type=int, default=int(os.getenv("CHUNK_SECONDS", "60")))
    return p.parse_args()


def main() -> None:
    _load_env_files()
    args = parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    logger = logging.getLogger("chunk")
    if not os.path.isdir(args.chunk_dir):
        print("ディレクトリが見つかりません。", file=sys.stderr)
        sys.exit(1)
    files = [os.path.join(args.chunk_dir, f) for f in os.listdir(args.chunk_dir) if f.lower().endswith(".wav")]
    files = sorted(files)
    total = len(files)
    if total == 0:
        print("WAVチャンクが見つかりません。", file=sys.stderr)
        sys.exit(2)
    api_key = os.getenv("GEMINI_API_KEY")
    base = secure_filename(os.path.basename(args.chunk_dir)) or f"audio_{os.getpid()}"
    ascii_dir = os.path.join(os.path.dirname(args.chunk_dir), f"{base}_ascii")
    os.makedirs(ascii_dir, exist_ok=True)
    ascii_paths: List[str] = []
    for i, fp in enumerate(files, start=1):
        dst = os.path.join(ascii_dir, f"{base}_{i:03d}{os.path.splitext(fp)[1]}")
        try:
            with open(fp, "rb") as rf, open(dst, "wb") as wf:
                wf.write(rf.read())
        except Exception as e:
            logging.getLogger("chunk").error(f"copy error src={fp} err={e}")
            continue
        ascii_paths.append(dst)
    merged: List[Dict[str, Any]] = []
    for i, fp in enumerate(ascii_paths):
        logger.info(f"chunk {i+1}/{total} path={fp}")
        data = transcribe_with_diarization(fp, args.model, output_format="json", api_key=api_key)
        segs = data.get("segments", []) if isinstance(data, dict) else []
        off = i * int(args.offset_seconds)
        out_chunk: List[Dict[str, Any]] = []
        for s in segs:
            st = mmss_to_seconds(str(s.get("start", "00:00"))) + off
            ed = mmss_to_seconds(str(s.get("end", "00:00"))) + off
            out_chunk.append({
                "speaker": s.get("speaker", ""),
                "start": seconds_to_mmss(st),
                "end": seconds_to_mmss(ed),
                "text": s.get("text", ""),
            })
        merged.extend(out_chunk)
        prev = ", ".join([x.get("text", "") for x in out_chunk[:3] if x.get("text")])
        logger.info(f"chunk {i+1}/{total} segs={len(out_chunk)} preview={prev[:120]}")
    os.makedirs(os.path.dirname(args.out) or ".", exist_ok=True)
    with open(args.out, "w", encoding="utf-8") as f:
        json.dump({"segments": merged}, f, ensure_ascii=False, indent=2)
    print(args.out)


if __name__ == "__main__":
    main()
