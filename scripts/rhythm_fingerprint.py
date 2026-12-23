#!/usr/bin/env python3
"""
rhythm_fingerprint.py — 从 OTIO / PySceneDetect CSV 提取"节奏指纹"(零第三方依赖)

用途：素材收录台的"对比分析"层最小可用实现。
输入：.otio (Timeline.1) 或 PySceneDetect 的 -Scenes.csv
输出：JSON 指纹（ASL 分布、剪辑率、爆点密度、节奏档位）
"""
import csv
import json
import statistics
import sys


def _sec(rt):
    if not rt:
        return 0.0
    return float(rt.get("value", 0)) / float(rt.get("rate", 1) or 1)


def from_otio(path):
    d = json.load(open(path, encoding="utf-8"))
    stack = d.get("tracks", {})
    out = []
    for track in stack.get("children", []):
        if track.get("kind") != "Video" and not track.get("name", "").lower().startswith("video"):
            continue
        for c in track.get("children", []):
            sr = c.get("source_range") or {}
            out.append({
                "start": round(_sec(sr.get("start_time")), 3),
                "dur": round(_sec(sr.get("duration")), 3),
                "name": c.get("name", ""),
            })
    return out, d.get("global_start_time", {}).get("rate", 30.0)


def from_csv(path):
    shots = []
    with open(path, newline="", encoding="utf-8-sig") as f:
        rows = list(csv.reader(f))
    # PySceneDetect CSV: first row = cut list, second row = header
    header_idx = 0
    for i, r in enumerate(rows[:3]):
        if r and r[0].strip().lower().startswith("scene"):
            header_idx = i
            break
    hdr = [h.strip() for h in rows[header_idx]]
    for r in rows[header_idx + 1:]:
        if not r or len(r) < len(hdr):
            continue
        row = dict(zip(hdr, r))
        try:
            shots.append({
                "start": float(row.get("Start Time (seconds)", 0)),
                "dur": float(row.get("Length (seconds)", 0)),
                "name": row.get("Scene Number", ""),
            })
        except ValueError:
            continue
    return shots, 30.0


def fingerprint(shots, fps=30.0):
    durs = [s["dur"] for s in shots if s["dur"] > 0]
    if not durs:
        raise SystemExit("no shots parsed")
    durs_sorted = sorted(durs)
    total = sum(durs)

    def pct(p):
        k = max(0, min(len(durs_sorted) - 1, int(round(p / 100 * (len(durs_sorted) - 1)))))
        return round(durs_sorted[k], 3)

    mean = statistics.fmean(durs)
    sd = statistics.pstdev(durs) if len(durs) > 1 else 0.0
    # 爆点密度：<1s 的镜头占比
    burst = sum(1 for d in durs if d < 1.0) / len(durs)
    # 长镜头占比：>4s
    long_take = sum(1 for d in durs if d > 4.0) / len(durs)

    # 节奏档位（依据 ASL 经验分档）
    if mean < 1.2:
        band = "ultra_fast_<1.2s"
    elif mean < 2.2:
        band = "fast_1.2-2.2s"
    elif mean < 4.0:
        band = "medium_2.2-4s"
    else:
        band = "slow_>4s"

    return {
        "shot_count": len(durs),
        "total_duration_sec": round(total, 3),
        "asl_mean_sec": round(mean, 3),
        "asl_median_sec": round(statistics.median(durs), 3),
        "asl_p10_sec": pct(10),
        "asl_p90_sec": pct(90),
        "asl_min_sec": round(min(durs), 3),
        "asl_max_sec": round(max(durs), 3),
        "asl_stdev_sec": round(sd, 3),
        "cv_burstiness": round(sd / mean, 3) if mean else None,
        "cut_rate_per_min": round(len(durs) / (total / 60.0), 2) if total else None,
        "burst_ratio_lt1s": round(burst, 3),
        "long_take_ratio_gt4s": round(long_take, 3),
        "rhythm_band": band,
        "fps": fps,
        "histogram_sec": {
            "<0.5": sum(1 for d in durs if d < 0.5),
            "0.5-1": sum(1 for d in durs if 0.5 <= d < 1),
            "1-2": sum(1 for d in durs if 1 <= d < 2),
            "2-4": sum(1 for d in durs if 2 <= d < 4),
            "4-8": sum(1 for d in durs if 4 <= d < 8),
            ">=8": sum(1 for d in durs if d >= 8),
        },
    }


def main():
    if len(sys.argv) < 2:
        raise SystemExit("usage: rhythm_fingerprint.py <file.otio|file.csv> [-o out.json]")
    src = sys.argv[1]
    shots, fps = (from_otio(src) if src.lower().endswith(".otio") else from_csv(src))
    fp = fingerprint(shots, fps)
    fp["source"] = src
    text = json.dumps(fp, ensure_ascii=False, indent=2)
    if "-o" in sys.argv:
        out = sys.argv[sys.argv.index("-o") + 1]
        open(out, "w", encoding="utf-8").write(text + "\n")
        print(f"written: {out}")
    print(text)


if __name__ == "__main__":
    main()
