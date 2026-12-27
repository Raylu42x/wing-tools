#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.10"
# dependencies = ["numpy"]
# ///
"""popcheck - scan a wingrec take for pops, clicks, thumps and clipping per track.

    uv run popcheck.py "<take folder>"            summary for every track
    uv run popcheck.py "<take folder>" --json out.json

Reads the WAVs raw, so it also works on a take that is still being recorded
(read-only; it never touches the files).

Three things are looked for, in 10 ms frames:
  click  - an isolated broadband spike: the frame's peak in the second
           difference of the signal is far above the level just before AND
           just after it (so word onsets/offsets don't count), and the spike is
           much sharper than noise (high crest factor).
  thump  - a slow, large excursion below ~50 Hz (plosive breath blast, handling
           bump, phantom/connector thump).
  clip   - samples pinned at full scale.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
from datetime import datetime, timedelta
from multiprocessing import Pool
from pathlib import Path

import numpy as np
from numpy.lib.stride_tricks import sliding_window_view

FRAME = 480          # 10 ms at 48 kHz
CHUNK_FRAMES = 3000  # 30 s per read


def wav_layout(path: Path) -> tuple[int, int, int, int]:
    """-> (data offset, sample count, rate, bytes per sample). Tolerates unfinalized headers."""
    with open(path, "rb") as f:
        head = f.read(4096)
    fmt = head.find(b"fmt ")
    data = head.find(b"data")
    if fmt < 0 or data < 0:
        raise ValueError(f"{path.name}: not a WAV file")
    channels = int.from_bytes(head[fmt + 10:fmt + 12], "little")
    rate = int.from_bytes(head[fmt + 12:fmt + 16], "little")
    width = int.from_bytes(head[fmt + 22:fmt + 24], "little") // 8
    if channels != 1 or width != 3:
        raise ValueError(f"{path.name}: expected mono 24-bit, got {channels} ch {width * 8}-bit")
    offset = data + 8
    declared = int.from_bytes(head[data + 4:data + 8], "little")
    on_disk = path.stat().st_size - offset
    size = declared if 0 < declared <= on_disk else on_disk
    return offset, size // width, rate, width


def pcm24(buf: bytes) -> np.ndarray:
    b = np.frombuffer(buf, dtype=np.uint8).reshape(-1, 3)
    wide = np.zeros((len(b), 4), dtype=np.uint8)
    wide[:, 1:] = b
    return (wide.view("<i4").ravel() >> 8).astype(np.float32) / 8388608.0


def frame_features(path: Path, max_seconds: float | None) -> dict[str, np.ndarray]:
    offset, n, rate, width = wav_layout(path)
    if max_seconds:
        n = min(n, int(max_seconds * rate))
    n_frames = n // FRAME
    out = {k: np.zeros(n_frames, dtype=np.float32) for k in ("P", "R", "J", "pk", "rms", "L")}
    prev = np.zeros(2, dtype=np.float32)
    with open(path, "rb") as f:
        f.seek(offset)
        done = 0
        while done < n_frames:
            k = min(CHUNK_FRAMES, n_frames - done)
            x = pcm24(f.read(k * FRAME * width))
            ext = np.concatenate([prev, x])
            hp = ext[2:] - 2 * ext[1:-1] + ext[:-2]      # second difference: kills lows, keeps spikes
            d1 = ext[2:] - ext[1:-1]
            prev = x[-2:].copy()
            s = slice(done, done + k)
            hpf = np.abs(hp).reshape(k, FRAME)
            out["P"][s] = hpf.max(1)
            out["R"][s] = np.sqrt((hpf * hpf).mean(1))
            out["J"][s] = np.abs(d1).reshape(k, FRAME).max(1)
            xf = x.reshape(k, FRAME)
            out["pk"][s] = np.abs(xf).max(1)
            out["rms"][s] = np.sqrt((xf * xf).mean(1))
            out["L"][s] = xf.mean(1)
            done += k
    out["rate"] = rate
    return out


def group(frames: np.ndarray, gap: int) -> list[tuple[int, int]]:
    """Merge frame indexes closer than `gap` frames into (first, last) events."""
    if len(frames) == 0:
        return []
    breaks = np.flatnonzero(np.diff(frames) > gap)
    starts = np.concatenate([[0], breaks + 1])
    ends = np.concatenate([breaks, [len(frames) - 1]])
    return [(int(frames[a]), int(frames[b])) for a, b in zip(starts, ends)]


def analyse(args: tuple[str, float | None, dict]) -> dict:
    path, max_seconds, th = Path(args[0]), args[1], args[2]
    try:
        ft = frame_features(path, max_seconds)
    except ValueError as e:
        return {"file": path.name, "error": str(e)}
    P, R, J, pk, rms, L = (ft[k] for k in ("P", "R", "J", "pk", "rms", "L"))
    nf = len(P)
    sec = FRAME / ft["rate"]
    res = {"file": path.name, "seconds": nf * sec, "peak_db": db(pk.max() if nf else 0),
           "clicks": [], "thumps": [], "pops": [], "clips": []}
    if nf < 80:
        return res

    # --- clicks: spike vs. the hp level just before and just after
    W, GUARD = 25, 2
    med = np.median(sliding_window_view(R, W), axis=1)          # med[i] = median R[i:i+W]
    before = np.full(nf, np.inf, dtype=np.float32)
    after = np.full(nf, np.inf, dtype=np.float32)
    before[W + GUARD:] = med[: nf - W - GUARD]
    after[: nf - W - GUARD] = med[GUARD + 1: nf - W + 1]
    floor = max(float(np.median(R)), 1e-7)
    bg = np.maximum(np.maximum(before, after), floor)
    score = P / bg
    crest = P / np.maximum(R, 1e-9)
    hit = np.flatnonzero((score > th["click_score"]) & (crest > th["click_crest"]) & (J > th["click_jump"]))
    for a, b in group(hit, 5):
        i = a + int(np.argmax(score[a:b + 1]))
        res["clicks"].append({"t": round(i * sec, 2), "score": round(float(score[i]), 1),
                              "crest": round(float(crest[i]), 1), "jump_db": db(J[i]), "peak_db": db(pk[i])})

    # --- thumps: big slow excursions (frame mean ~ content below 50 Hz)
    Lc = L - np.median(L)
    mad = float(np.median(np.abs(Lc))) * 1.4826
    hit = np.flatnonzero(np.abs(Lc) > max(th["thump_abs"], th["thump_rel"] * mad))
    for a, b in group(hit, 20):
        i = a + int(np.argmax(np.abs(Lc[a:b + 1])))
        res["thumps"].append({"t": round(i * sec, 2), "lf_db": db(abs(Lc[i])), "peak_db": db(pk[a:b + 1].max()),
                              "dur": round((b - a + 1) * sec, 2)})

    # --- pops: a sudden low-frequency jolt with a hard edge (the rule wingdash uses live)
    aL = np.abs(Lc)
    lf_before = np.full(nf, np.inf, dtype=np.float32)
    lf_before[W + GUARD:] = np.median(sliding_window_view(aL, W), axis=1)[: nf - W - GUARD]
    jmax = np.maximum(J, np.maximum(np.roll(J, 1), np.roll(J, -1)))
    # ...and the frame must sit off-centre (aL close to its rms): rules out note attacks and loud voices
    hit = np.flatnonzero((aL > 0.05) & (aL > 8 * np.maximum(lf_before, 1e-5)) & (jmax > 0.02) & (aL > 0.5 * rms))
    for a, b in group(hit, 30):
        i = a + int(np.argmax(aL[a:b + 1]))
        res["pops"].append({"t": round(i * sec, 2), "lf_db": db(aL[i]), "peak_db": db(pk[a:b + 1].max())})

    # --- clipping
    for a, b in group(np.flatnonzero(pk >= 0.999), 20):
        res["clips"].append({"t": round(a * sec, 2), "dur": round((b - a + 1) * sec, 2)})

    # when was the channel in use? (frames above -50 dBFS)
    active = np.flatnonzero(rms > 10 ** (-50 / 20))
    res["active"] = [round(active[0] * sec, 1), round(active[-1] * sec, 1)] if len(active) else None
    res["active_seconds"] = round(len(active) * sec, 1)
    return res


def db(v: float) -> float:
    return round(float(20 * np.log10(max(float(v), 1e-9))), 1)


def clock(start: datetime | None, t: float) -> str:
    stamp = f"{int(t) // 60:02d}:{t % 60:04.1f}"
    return f"{stamp} ({(start + timedelta(seconds=t)):%H:%M:%S})" if start else stamp


def main() -> None:
    ap = argparse.ArgumentParser(description="Find pops, clicks, thumps and clipping per track.")
    ap.add_argument("take", help="folder of mono 24-bit WAVs from wingrec")
    ap.add_argument("--json", help="also write full results here")
    ap.add_argument("--seconds", type=float, help="only scan the first N seconds")
    ap.add_argument("--jobs", type=int, default=4)
    ap.add_argument("--click-score", type=float, default=40.0, help="spike vs. surroundings (default 40x)")
    ap.add_argument("--click-crest", type=float, default=7.0, help="spike sharpness (default 7)")
    ap.add_argument("--click-jump", type=float, default=-40.0, help="min sample jump in dBFS (default -40)")
    ap.add_argument("--thump-abs", type=float, default=-30.0, help="min low-frequency level in dBFS (default -30)")
    ap.add_argument("--thump-rel", type=float, default=12.0, help="thump vs. channel's usual lows (default 12x)")
    ap.add_argument("--max-list", type=int, default=12, help="events listed per track (default 12)")
    a = ap.parse_args()

    take = Path(a.take)
    files = sorted(p for p in take.glob("*.wav") if not p.name.startswith("."))
    if not files:
        sys.exit(f"No WAV files in {take}")
    m = re.match(r"(\d{4}-\d\d-\d\d \d\d\.\d\d\.\d\d)", take.name)
    start = datetime.strptime(m.group(1), "%Y-%m-%d %H.%M.%S") if m else None
    th = {"click_score": a.click_score, "click_crest": a.click_crest, "click_jump": 10 ** (a.click_jump / 20),
          "thump_abs": 10 ** (a.thump_abs / 20), "thump_rel": a.thump_rel}

    os.nice(10)  # stay out of the way of a recording in progress
    with Pool(a.jobs) as pool:
        results = pool.map(analyse, [(str(p), a.seconds, th) for p in files])

    if a.json:
        Path(a.json).write_text(json.dumps({"take": str(take), "results": results}, indent=1))

    print(f"{take.name}: {len(files)} tracks, {results[0].get('seconds', 0) / 60:.1f} min scanned\n")
    print(f"{'track':<22}{'peak dB':>8}{'pops':>6}{'clicks':>8}{'thumps':>8}{'clips':>7}   in use")
    for r in results:
        if "error" in r:
            print(f"{r['file']:<22} {r['error']}")
            continue
        use = f"{clock(start, r['active'][0])} - {clock(start, r['active'][1])}" if r.get("active") else "-"
        print(f"{Path(r['file']).stem:<22}{r['peak_db']:>8}{len(r['pops']):>6}{len(r['clicks']):>8}{len(r['thumps']):>8}"
              f"{len(r['clips']):>7}   {use}")

    for r in results:
        if "error" in r or not (r["clicks"] or r["thumps"] or r["clips"] or r["pops"]):
            continue
        print(f"\n{Path(r['file']).stem}")
        for kind, fmt in (("pops", lambda e: f"jolt {e['lf_db']} dBFS, peak {e['peak_db']} dBFS"),
                          ("clicks", lambda e: f"spike {e['score']}x surroundings, jump {e['jump_db']} dBFS"),
                          ("thumps", lambda e: f"lows {e['lf_db']} dBFS for {e['dur']} s"),
                          ("clips", lambda e: f"clipped for {e['dur']} s")):
            ev = r[kind]
            for e in ev[: a.max_list]:
                print(f"  {kind[:-1]:<6}{clock(start, e['t'])}  {fmt(e)}")
            if len(ev) > a.max_list:
                print(f"  ...and {len(ev) - a.max_list} more {kind}, last at {clock(start, ev[-1]['t'])}")


if __name__ == "__main__":
    main()
