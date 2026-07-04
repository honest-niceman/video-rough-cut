#!/usr/bin/env python3
"""Общие хелперы скилла video-rough-cut. Только stdlib."""
import json
import os
import subprocess
from bisect import bisect_right
from fractions import Fraction
from pathlib import Path

FFMPEG = os.environ.get("VRC_FFMPEG", "/opt/homebrew/bin/ffmpeg")
FFPROBE = os.environ.get("VRC_FFPROBE", "/opt/homebrew/bin/ffprobe")
WHISPER = os.environ.get("VRC_WHISPER", str(Path.home() / ".venvs/whisper/bin/whisper"))


def run(cmd, **kw):
    kw.setdefault("check", True)
    kw.setdefault("capture_output", True)
    kw.setdefault("text", True)
    return subprocess.run([str(c) for c in cmd], **kw)


def ffprobe_json(args):
    return json.loads(run([FFPROBE, "-v", "error", "-of", "json", *args]).stdout)


def fingerprint(path):
    st = Path(path).stat()
    return f"size:{st.st_size}_mtime:{int(st.st_mtime)}"


def probe_file(path):
    """Метаданные видеофайла: потоки, длительность, rotation (side_data + legacy tag)."""
    data = ffprobe_json(["-show_format", "-show_streams", str(path)])
    v = next((s for s in data["streams"] if s["codec_type"] == "video"), None)
    a = next((s for s in data["streams"] if s["codec_type"] == "audio"), None)
    if v is None:
        raise SystemExit(f"нет видеопотока: {path}")
    rotation = 0
    for sd in v.get("side_data_list") or []:
        if "rotation" in sd:
            rotation = int(sd["rotation"]) % 360
    if not rotation and (v.get("tags") or {}).get("rotate"):
        rotation = int(v["tags"]["rotate"]) % 360
    return {
        "path": str(Path(path).resolve()),
        "fingerprint": fingerprint(path),
        "duration_s": float(data["format"]["duration"]),
        "video": {
            "codec": v["codec_name"],
            "width": v["width"],
            "height": v["height"],
            "r_frame_rate": v["r_frame_rate"],
            "avg_frame_rate": v.get("avg_frame_rate", ""),
            "nb_frames": int(v.get("nb_frames") or 0),
            "rotation": rotation,
        },
        "audio": None if a is None else {
            "codec": a["codec_name"],
            "sample_rate": int(a["sample_rate"]),
            "channels": int(a["channels"]),
        },
    }


def timebase_ntsc(r_frame_rate):
    """r_frame_rate ('30/1' | '30000/1001') → (timebase, ntsc) для XMEML."""
    fr = Fraction(r_frame_rate)
    if fr.denominator == 1:
        return fr.numerator, False
    return round(float(fr)), True


def frame_idx(pts, t):
    """Порядковый номер кадра с pts ≤ t (presentation order). Иммунно к VFR."""
    i = bisect_right(pts, t + 1e-6) - 1
    return max(0, min(i, len(pts) - 1))


def fmt_tc(t):
    """секунды → mm:ss.д (для segments.txt и отчёта)"""
    t = max(0.0, t)
    m, s = divmod(t, 60)
    return f"{int(m):02d}:{s:04.1f}"


def fmt_tc_ms(t):
    t = max(0.0, t)
    m, s = divmod(t, 60)
    return f"{int(m):02d}:{s:05.2f}"


def load_json(p):
    return json.loads(Path(p).read_text(encoding="utf-8"))


def save_json(p, obj, compact=False):
    txt = json.dumps(obj, ensure_ascii=False,
                     separators=((",", ":") if compact else (",", ": ")),
                     indent=(None if compact else 1))
    Path(p).write_text(txt, encoding="utf-8")


def build_frames_index(src, meta, out_path):
    """PTS всех видеопакетов (без декода) + keyframes. Кэш по fingerprint."""
    out_path = Path(out_path)
    if out_path.exists():
        cached = load_json(out_path)
        if cached.get("fingerprint") == meta["fingerprint"]:
            return cached
    raw = run([FFPROBE, "-v", "error", "-select_streams", "v:0",
               "-show_entries", "packet=pts_time,flags", "-of", "csv=p=0", str(src)]).stdout
    pts, keyframes = [], []
    for line in raw.splitlines():
        parts = line.strip().rstrip(",").split(",")
        if len(parts) < 2 or parts[0] in ("", "N/A"):
            continue
        t = float(parts[0])
        pts.append(t)
        if "K" in parts[1]:
            keyframes.append(t)
    pts.sort()      # H.264 с B-кадрами отдаёт decode order
    keyframes.sort()
    idx = {"fingerprint": meta["fingerprint"], "nb_frames": len(pts),
           "pts": pts, "keyframes": keyframes}
    save_json(out_path, idx, compact=True)
    return idx
