#!/usr/bin/env python3
"""Словная детализация транскрипта — для точного выбора границы дубля.

  show_words.py --workdir W --seg 190 210          # окно по глобальным id сегментов
  show_words.py --workdir W --time 300 330 [--file 0]   # окно по секундам файла

Печатает: word_i  [tc–tc]  слово, паузы > 0.35 с и филлеры помечены.
"""
import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
from common import fmt_tc_ms, load_json


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--workdir", required=True)
    ap.add_argument("--seg", nargs=2, type=int, metavar=("FIRST", "LAST"))
    ap.add_argument("--time", nargs=2, type=float, metavar=("START_S", "END_S"))
    ap.add_argument("--file", type=int, default=0, help="индекс файла для --time")
    args = ap.parse_args()
    if not args.seg and not args.time:
        ap.error("нужен --seg или --time")

    wd = Path(args.workdir)
    data = load_json(wd / "words.json")
    filler_ids = {f["word_i"] for f in load_json(wd / "fillers.json")["fillers"]}

    if args.seg:
        lo, hi = args.seg
        sel = [w for w in data["words"] if lo <= w["seg"] <= hi]
    else:
        s, e = args.time
        sel = [w for w in data["words"]
               if w["f"] == args.file and w["e"] >= s and w["s"] <= e]

    prev = None
    for w in sel:
        if prev is not None and prev["f"] == w["f"]:
            gap = w["s"] - prev["e"]
            if gap > 0.35:
                print(f"{'':7}⟨пауза {gap:.2f} с⟩")
        mark = "  ←филлер" if w["i"] in filler_ids else ""
        print(f"{w['i']:6d} [{fmt_tc_ms(w['s'])}–{fmt_tc_ms(w['e'])}] "
              f"seg={w['seg']:4d}  {w['w']}{mark}")
        prev = w
    if not sel:
        print("(пусто — проверь диапазон)")


if __name__ == "__main__":
    main()
