#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.10"
# dependencies = []
# ///
"""wingsnap - read a Behringer WING snapshot (.snap) and name the USB inputs.

    uv run wingsnap.py "MY SHOW.snap"            write channels.json + names.txt here
    uv run wingsnap.py "MY SHOW.snap" --show     only print the tables, write nothing
    uv run wingsnap.py "MY SHOW.snap" -o DIR     write the two files into DIR

The WING sends whatever you routed to its 48 USB outputs. This reads that routing
from a snapshot and works out which console channel (and so which name) is on
each USB input, so the recorder can name its files and the dashboard its tiles:

  channels.json   read by wingdash.py and wingcheck.py
  names.txt       read by wingrec.py -n names.txt   (line N names USB input N)

It also prints every console channel in order with the input it is patched to
(e.g. stagebox "B 12"), its preamp gain, phantom power and mute, and points out
channels that are not sent to USB at all and inputs shared by two channels.

It only reads the snapshot. To get one onto the computer: save a snapshot on
the console, switch on USB data access ("WING data") so the console shows up as
a drive, copy the file, then switch it OFF again - the console sends no audio
over USB while it is a drive.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent

# Sources that are console outputs (mixes) rather than inputs. As USB sources they
# come as left/right pairs: index 1,2 = first mix L,R; 3,4 = second mix L,R ...
# (worked out from one console's snapshot, not from Behringer documentation).
MIX_GROUPS = {"MTX": "mtx", "MAIN": "main", "BUS": "bus"}


def items(x) -> list[tuple[int, dict]]:
    """Snapshot tables are dicts keyed "1", "2", ... (or sometimes lists)."""
    if isinstance(x, dict):
        return sorted(((int(k), v) for k, v in x.items() if str(k).isdigit()), key=lambda t: t[0])
    return list(enumerate(x or [], 1))


def load(path: Path) -> dict:
    try:
        data = json.loads(path.read_text(errors="ignore"))
    except (OSError, json.JSONDecodeError) as e:
        sys.exit(f"Could not read {path}: {e}")
    ae = data.get("ae_data") if isinstance(data, dict) else None
    if not ae or "ch" not in ae or "io" not in ae:
        sys.exit(f"{path} does not look like a WING snapshot (no ae_data.ch / ae_data.io).")
    return ae


def source_label(ae: dict, grp: str, idx: int) -> str:
    """A readable name for a source that feeds no channel (a mix, talkback, a playback input...)."""
    if grp in MIX_GROUPS:
        mixes = dict(items(ae.get(MIX_GROUPS[grp])))
        n, side = (idx + 1) // 2, "L" if idx % 2 else "R"
        name = (mixes.get(n) or {}).get("name") or f"{grp} {n}"
        return f"{name} {side}"
    src = dict(items((ae["io"].get("in") or {}).get(grp))).get(idx) or {}
    return src.get("name") or f"{grp} {idx}"


def build(ae: dict) -> tuple[list[dict], list[dict]]:
    """Returns (usb rows, channel rows)."""
    io_in = ae["io"].get("in") or {}
    chans = []
    fed: dict[tuple[str, int], list[int]] = {}
    for n, c in items(ae["ch"]):
        conn = (c.get("in") or {}).get("conn") or {}
        grp, idx = conn.get("grp", "OFF"), conn.get("in", 0)
        src = dict(items(io_in.get(grp))).get(idx) or {}
        chans.append({"ch": n, "name": c.get("name") or "", "grp": grp, "in": idx, "mute": bool(c.get("mute")),
                      "gain": src.get("g"), "phantom": src.get("vph"), "src_name": src.get("name") or ""})
        if grp != "OFF":
            fed.setdefault((grp, idx), []).append(n)
    names = {c["ch"]: c["name"] for c in chans}

    rows, used = [], set()
    for n, o in items(ae["io"]["out"].get("USB")):
        grp, idx = o.get("grp", "OFF"), o.get("in", 0)
        row = {"usb": n, "ch": None, "name": "", "dup": False, "src": "" if grp == "OFF" else f"{grp} {idx}"}
        if grp != "OFF":
            feeds = fed.get((grp, idx), [])
            if n in feeds:                               # USB n carries channel n: the tidy case
                pick = n
            else:                                        # first channel on this input not already shown
                pick = next((c for c in feeds if c not in used), feeds[0] if feeds else None)
            if pick is None:
                row["name"] = source_label(ae, grp, idx)
            else:
                row["ch"], row["name"] = pick, names.get(pick) or f"CH {pick}"
                row["dup"] = pick in used                # the same channel is already on a lower USB input
                used.add(pick)
        rows.append(row)
    return rows, chans


def fmt_gain(g) -> str:
    return "" if g is None else f"{g:+.1f}".rstrip("0").rstrip(".") + " dB"


def print_tables(rows: list[dict], chans: list[dict]) -> None:
    sent = {r["src"] for r in rows if r["src"]}                  # inputs that reach USB, e.g. "B 12"
    named = [c for c in chans if c["name"]]
    print("Console channels, in order")
    print(f"  {'ch':>2}  {'name':16s} {'input':8s} {'gain':>9s}  48V  {'muted':5s}  USB")
    for c in chans:
        if not c["name"] and c["grp"] == "OFF":
            continue
        src = "off" if c["grp"] == "OFF" else f"{c['grp']} {c['in']}"
        usb = ",".join(str(r["usb"]) for r in rows if r["src"] == src) or "-"
        ph = "" if c["phantom"] is None else ("on" if c["phantom"] else "off")
        print(f"  {c['ch']:>2}  {c['name'][:16]:16s} {src:8s} {fmt_gain(c['gain']):>9s}  {ph:3s}  {'muted' if c['mute'] else '':5s}  {usb}")

    print("\nUSB inputs, as the computer receives them")
    for r in rows:
        what = "(nothing routed)" if not r["src"] else (f"ch {r['ch']} {r['name']}" if r["ch"] else r["name"])
        print(f"  USB {r['usb']:>2}  {r['src']:8s} {what}{'   (duplicate)' if r['dup'] else ''}")

    missing = [c for c in named if f"{c['grp']} {c['in']}" not in sent]
    if missing:
        print("\nNamed channels NOT sent to USB (the recorder and dashboard cannot hear these):")
        print("  " + ", ".join(f"{c['ch']} {c['name']}" for c in missing))
    shared: dict[tuple[str, int], list[dict]] = {}
    for c in named:
        if c["grp"] != "OFF":
            shared.setdefault((c["grp"], c["in"]), []).append(c)
    for (grp, idx), cs in shared.items():
        if len(cs) > 1:
            print(f"\nNote: {' and '.join(c['name'] for c in cs)} share input {grp} {idx} (one mic); "
                  f"it is listed under {cs[0]['name'] if not any(r['ch'] == cs[1]['ch'] for r in rows) else 'each name it has a USB input for'}.")


def write_files(rows: list[dict], out: Path) -> None:
    out.mkdir(parents=True, exist_ok=True)
    cj, nt = out / "channels.json", out / "names.txt"
    new_json = json.dumps(rows, indent=1) + "\n"
    # Line N names USB input N; a blank line keeps the recorder's default "Track NN".
    new_names = "\n".join(("" if r["dup"] else r["name"]).replace("/", "-") for r in rows) + "\n"
    for path, new in ((cj, new_json), (nt, new_names)):
        if path.exists() and path.read_text() != new:
            path.with_name(path.stem + ".prev" + path.suffix).write_text(path.read_text())   # keep one backup
        path.write_text(new)
    print(f"\nWrote {cj}\nWrote {nt}")
    print("Restart the dashboard to pick up the new names.")


def main() -> None:
    ap = argparse.ArgumentParser(description="Name the WING's USB inputs from a snapshot (.snap).")
    ap.add_argument("snapshot", help="a .snap file saved on the console")
    ap.add_argument("-o", "--out", default=str(HERE), help="folder for channels.json and names.txt (default: next to this script)")
    ap.add_argument("--show", action="store_true", help="print the tables only; write nothing")
    args = ap.parse_args()

    ae = load(Path(args.snapshot).expanduser())
    rows, chans = build(ae)
    if not rows:
        sys.exit("This snapshot has no USB output routing in it.")
    print_tables(rows, chans)
    if not args.show:
        write_files(rows, Path(args.out).expanduser())


if __name__ == "__main__":
    main()
