#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.10"
# dependencies = ["sounddevice", "soundfile", "numpy"]
# ///
"""wingrec - record every USB channel of a Behringer WING to one WAV per track.

    uv run wingrec.py                    record all channels until Ctrl+C
    uv run wingrec.py -c 1-16,41-48      only some channels
    uv run wingrec.py -n names.txt       name the files (one name per line)
    uv run wingrec.py --list             show audio devices

Audio is pulled from the device in a real-time callback and handed to a
separate writer thread through a queue, so a slow disk never blocks capture.
If the device ever does overrun, it is counted and shown as "dropouts".
"""

from __future__ import annotations

import argparse
import queue
import re
import shutil
import signal
import sys
import threading
import time
from datetime import datetime
from pathlib import Path

import numpy as np
import sounddevice as sd
import soundfile as sf

BARS = " ▁▂▃▄▅▆▇█"
FLOOR_DB = -60.0
CLIP = 0.999


def parse_channels(spec: str, total: int) -> list[int]:
    """'1-8,17,20-22' -> zero-based channel indexes."""
    chans: list[int] = []
    for part in spec.split(","):
        part = part.strip()
        if not part:
            continue
        lo, _, hi = part.partition("-")
        a, b = int(lo), int(hi or lo)
        if not (1 <= a <= b <= total):
            sys.exit(f"Channel range '{part}' is outside 1-{total}.")
        chans.extend(range(a - 1, b))
    return sorted(set(chans))


def find_device(query: str) -> tuple[int, dict]:
    devices = sd.query_devices()
    if query.isdigit():
        return int(query), devices[int(query)]
    matches = [
        (i, d)
        for i, d in enumerate(devices)
        if query.lower() in d["name"].lower() and d["max_input_channels"] > 0
    ]
    if not matches:
        names = "\n".join(
            f"  {d['name']} ({d['max_input_channels']} in)"
            for d in devices
            if d["max_input_channels"] > 0
        )
        sys.exit(
            f"No input device matching '{query}'. Is the WING plugged in over USB?\n"
            f"Inputs I can see:\n{names}"
        )
    # Prefer the match with the most inputs (the real mixer, not an aggregate).
    return max(matches, key=lambda m: m[1]["max_input_channels"])


def load_names(path: str | None) -> dict[int, str]:
    """Line N of the file names channel N. Blank lines are skipped channels."""
    if not path:
        return {}
    names = {}
    for i, line in enumerate(Path(path).read_text().splitlines()):
        clean = re.sub(r'[\\/:*?"<>|]', "-", line).strip()
        if clean:
            names[i] = clean
    return names


def fmt_time(seconds: float) -> str:
    s = int(seconds)
    return f"{s // 3600:02d}:{s % 3600 // 60:02d}:{s % 60:02d}"


def fmt_size(n: float) -> str:
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024:
            return f"{n:.0f} {unit}" if unit in ("B", "KB") else f"{n:.1f} {unit}"
        n /= 1024
    return f"{n:.1f} TB"


def meter_lines(chans: list[int], level: np.ndarray, clipped: np.ndarray) -> list[str]:
    cells = []
    for i in range(len(chans)):
        db = 20 * np.log10(max(level[i], 1e-9))
        step = int(np.clip((db - FLOOR_DB) / -FLOOR_DB * 8 + 0.999, 0, 8))
        colour = "31" if clipped[i] else "33" if db > -12 else "32"
        cells.append(f"\x1b[{colour}m{BARS[step]}\x1b[0m")
    tens = "".join(str((c + 1) // 10) if (c + 1) % 10 == 0 else " " for c in chans)
    ones = "".join(str((c + 1) % 10) for c in chans)
    return [" " + "".join(cells), f" \x1b[2m{tens}\x1b[0m", f" \x1b[2m{ones}\x1b[0m"]


def main() -> None:
    ap = argparse.ArgumentParser(description="Record all tracks from a Behringer WING over USB.")
    ap.add_argument("-o", "--out", default="~/Music/WING Recordings",
                    help="folder that gets a new timestamped take folder (default: %(default)s)")
    ap.add_argument("-d", "--device", default="WING", help="device name fragment or index (default: WING)")
    ap.add_argument("-c", "--channels", help="channels to record, e.g. 1-16,41-48 (default: all)")
    ap.add_argument("-n", "--names", help="text file with one track name per line")
    ap.add_argument("-t", "--duration", type=float, help="stop automatically after this many seconds")
    ap.add_argument("--bits", choices=["16", "24", "32"], default="24",
                    help="16/24-bit PCM or 32-bit float (default: 24)")
    ap.add_argument("--drop-silent", action="store_true",
                    help="when finished, delete tracks that were pure digital silence")
    ap.add_argument("--list", action="store_true", help="list audio devices and exit")
    args = ap.parse_args()

    if args.list:
        print(sd.query_devices())
        return

    dev_index, dev = find_device(args.device)
    total = dev["max_input_channels"]
    rate = int(dev["default_samplerate"])
    chans = parse_channels(args.channels, total) if args.channels else list(range(total))
    names = load_names(args.names)
    subtype = {"16": "PCM_16", "24": "PCM_24", "32": "FLOAT"}[args.bits]
    bytes_per_sec = len(chans) * rate * int(args.bits) // 8

    take_dir = Path(args.out).expanduser() / datetime.now().strftime("%Y-%m-%d %H.%M.%S")
    take_dir.mkdir(parents=True, exist_ok=False)

    paths = []
    for c in chans:
        label = f"{c + 1:02d} {names[c]}" if c in names else f"Track {c + 1:02d}"
        paths.append(take_dir / f"{label}.wav")
    files = [sf.SoundFile(p, "w", samplerate=rate, channels=1, subtype=subtype) for p in paths]

    blocks: queue.Queue[np.ndarray | None] = queue.Queue()
    stop = threading.Event()
    n = len(chans)
    peak_now = np.zeros(n, dtype=np.float32)   # since last screen refresh
    peak_all = np.zeros(n, dtype=np.float32)   # whole take
    stats = {"frames": 0, "dropouts": 0, "error": None}

    def callback(indata, frames, time_info, status):
        if status.input_overflow:
            stats["dropouts"] += 1
        blocks.put(indata.copy())

    def writer():
        nonlocal peak_now
        try:
            while (block := blocks.get()) is not None:
                cols = np.ascontiguousarray(block[:, chans].T)
                for f, col in zip(files, cols):
                    f.write(col)
                p = np.abs(cols).max(axis=1)
                peak_now = np.maximum(peak_now, p)
                np.maximum(peak_all, p, out=peak_all)
                stats["frames"] += block.shape[0]
        except Exception as e:  # disk full, drive unplugged...
            stats["error"] = e
            stop.set()

    signal.signal(signal.SIGINT, lambda *_: stop.set())
    signal.signal(signal.SIGTERM, lambda *_: stop.set())

    wt = threading.Thread(target=writer, daemon=True)
    wt.start()

    tty = sys.stdout.isatty()
    print(f"Recording {n} of {total} channels from '{dev['name']}' at {rate} Hz, {args.bits}-bit")
    print(f"Into: {take_dir}")
    print("Press Ctrl+C to stop.\n")

    level = np.zeros(n, dtype=np.float32)
    drawn = 0
    last_log = 0.0
    warned_silent = False
    try:
        with sd.InputStream(device=dev_index, channels=total, samplerate=rate,
                            dtype="float32", latency="high", callback=callback):
            start = time.monotonic()
            while not stop.is_set():
                time.sleep(0.07)
                elapsed = stats["frames"] / rate
                if args.duration and time.monotonic() - start >= args.duration:
                    stop.set()

                fresh, peak_now = peak_now, np.zeros(n, dtype=np.float32)
                level = np.maximum(fresh, level * 0.85)
                free = shutil.disk_usage(take_dir).free
                head = (f" \x1b[31m●\x1b[0m REC {fmt_time(elapsed)}   {fmt_size(elapsed * bytes_per_sec)} written"
                        f"   disk: {fmt_time(free / bytes_per_sec)} left   dropouts: {stats['dropouts']}")
                if free < bytes_per_sec * 30:
                    stats["error"] = OSError("disk almost full - stopped to keep the files intact")
                    stop.set()

                if tty:
                    lines = [head, *meter_lines(chans, level, peak_all >= CLIP)]
                    if elapsed > 3 and not peak_all.any() and not warned_silent:
                        warned_silent = True
                    if warned_silent and not peak_all.any():
                        lines.append(" \x1b[33mEvery channel is digital silence so far. Check the WING's USB "
                                     "routing and macOS microphone permission for this terminal.\x1b[0m")
                    out = "".join(f"\x1b[2K{ln}\n" for ln in lines)
                    if drawn:
                        out = f"\x1b[{drawn}A" + out
                    drawn = len(lines)
                    sys.stdout.write(out)
                    sys.stdout.flush()
                elif time.monotonic() - last_log > 5:
                    last_log = time.monotonic()
                    print(f"REC {fmt_time(elapsed)}  dropouts: {stats['dropouts']}", flush=True)
    except sd.PortAudioError as e:
        stats["error"] = e
    finally:
        blocks.put(None)
        wt.join()
        for f in files:
            f.close()

    seconds = stats["frames"] / rate
    silent = [p for p, pk in zip(paths, peak_all) if pk == 0]
    clipped = [p.stem for p, pk in zip(paths, peak_all) if pk >= CLIP]

    print(f"\nStopped. {fmt_time(seconds)} recorded, {n} tracks, "
          f"{fmt_size(sum(p.stat().st_size for p in paths))} in:\n  {take_dir}")
    if stats["dropouts"]:
        print(f"  ! {stats['dropouts']} dropout(s): the computer fell behind and some audio was lost.")
    if clipped:
        print(f"  ! Clipped: {', '.join(clipped)}")
    if silent:
        if len(silent) == n:
            print("  ! Every track is digital silence. Check the WING's USB routing and that this "
                  "terminal has microphone permission (System Settings > Privacy & Security > Microphone).")
        elif args.drop_silent:
            for p in silent:
                p.unlink()
            print(f"  Removed {len(silent)} silent track(s); kept {n - len(silent)}.")
        else:
            print(f"  {len(silent)} track(s) were pure silence (--drop-silent removes them next time).")
    if stats["error"]:
        sys.exit(f"  ! Stopped early: {stats['error']}")


if __name__ == "__main__":
    main()
