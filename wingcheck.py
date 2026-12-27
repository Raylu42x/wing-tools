#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.10"
# dependencies = ["sounddevice", "numpy"]
# ///
"""wingcheck - who is missing? Listen to every WING USB input for a few seconds.

    uv run wingcheck.py                 listen for 15 s, list every named input
    uv run wingcheck.py -t 30           listen for 30 s
    uv run wingcheck.py --missing       only list the inputs with nothing on them

For each input it prints the loudest moment it heard and a verdict:

  SIGNAL   peaked above -50 dBFS: something is making sound on it
  faint    between -70 and -50: a live mic in a quiet room, or hum
  nothing  below -70: pack off, muted at the transmitter, unplugged or not patched

Names come from channels.json (make it with wingsnap.py). It reads what the
WING sends to USB, so console mutes and faders make no difference - an actor
whose channel is muted on the desk still shows up here if the pack is on.
It can run while the recorder and the dashboard are running.
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path

import numpy as np

HERE = Path(__file__).resolve().parent


def find_device(sd, query: str):
    devices = sd.query_devices()
    if query.isdigit():
        return int(query), devices[int(query)]
    matches = [(i, d) for i, d in enumerate(devices)
               if query.lower() in d["name"].lower() and d["max_input_channels"] > 0]
    if not matches:
        seen = "\n".join(f"  {d['name']} ({d['max_input_channels']} in)" for d in devices if d["max_input_channels"] > 0)
        sys.exit(f"No input device matching '{query}'.\n"
                 "  - Is the WING's rear USB socket cabled to this computer?\n"
                 "  - Is USB data access (\"WING data\") switched off on the console? While it is on,\n"
                 "    the console is only a drive and sends no audio.\n"
                 "  - Still nothing: reboot the console (see the guide's troubleshooting section).\n"
                 f"Inputs I can see:\n{seen}")
    return max(matches, key=lambda m: m[1]["max_input_channels"])


def load_channels(path: str | None) -> dict[int, dict]:
    p = Path(path) if path else HERE / "channels.json"
    if not p.exists():
        return {}
    return {c["usb"]: c for c in json.loads(p.read_text())}


def main() -> None:
    ap = argparse.ArgumentParser(description="List which WING USB inputs have signal.")
    ap.add_argument("-t", "--seconds", type=float, default=15.0, help="how long to listen (default 15)")
    ap.add_argument("-d", "--device", default="WING", help="device name fragment or index (default: WING)")
    ap.add_argument("--channels", help="channels.json (default: next to this script)")
    ap.add_argument("--missing", action="store_true", help="only list named inputs with nothing on them")
    ap.add_argument("--all", action="store_true", help="also list inputs that have no name")
    ap.add_argument("--signal", type=float, default=-50.0, help="peak above this is SIGNAL (default -50 dBFS)")
    ap.add_argument("--faint", type=float, default=-70.0, help="peak above this is faint (default -70 dBFS)")
    args = ap.parse_args()

    import sounddevice as sd
    idx, dev = find_device(sd, args.device)
    C, rate = dev["max_input_channels"], int(dev["default_samplerate"])
    meta = load_channels(args.channels)
    if not meta:
        print("No channels.json found, so inputs are listed by number. Make one with: uv run wingsnap.py <file.snap>\n")

    peak = np.zeros(C)
    blocks = 0

    def cb(indata, frames, tinfo, status):
        nonlocal blocks
        np.maximum(peak, np.abs(indata).max(axis=0), out=peak)
        blocks += 1

    print(f"Listening to {dev['name']} ({C} inputs) for {args.seconds:g} s ...", flush=True)
    with sd.InputStream(device=idx, channels=C, samplerate=rate, blocksize=rate // 10, dtype="float32", callback=cb):
        time.sleep(args.seconds)
    if not blocks:
        sys.exit("No audio arrived. Is the WING still connected?")
    # macOS hands a stream its own built-in microphone if the device vanishes: one live input, the rest exact zero.
    if C > 4 and not np.any(peak[2:]):
        sys.exit("Every input but the first is exact digital silence - that is not the WING.\n"
                 "It has probably dropped off USB (\"WING data\" switched on, or the cable). Check and run this again.")

    db = 20 * np.log10(np.maximum(peak, 1e-6))
    rows = []
    for u in range(1, C + 1):
        m = meta.get(u, {})
        name = m.get("name") or ""
        if m.get("dup") or (not name and not args.all and meta):
            continue
        verdict = "SIGNAL" if db[u - 1] > args.signal else ("faint" if db[u - 1] > args.faint else "nothing")
        rows.append((u, m.get("ch"), name or f"USB {u}", db[u - 1], verdict))

    if not args.missing:
        print(f"\n  {'USB':>3}  {'ch':>2}  {'name':18s} {'peak':>7s}")
        for u, ch, name, d, v in rows:
            print(f"  {u:>3}  {str(ch or '-'):>2}  {name[:18]:18s} {d:7.1f}  {v}")
    missing = [r for r in rows if r[4] == "nothing"]
    faint = [r for r in rows if r[4] == "faint"]
    got = [r for r in rows if r[4] == "SIGNAL"]
    print(f"\n{len(got)} with signal, {len(faint)} faint, {len(missing)} with nothing (of {len(rows)} listed).")
    if missing:
        print("Nothing on: " + ", ".join(r[2] for r in missing))
    if faint and args.missing:
        print("Faint:      " + ", ".join(r[2] for r in faint))


if __name__ == "__main__":
    main()
