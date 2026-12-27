#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.10"
# dependencies = ["sounddevice", "numpy"]
# ///
"""wingdash - live mic dashboard for a Behringer WING over USB.

    uv run wingdash.py                         live, open the printed URL
    uv run wingdash.py --replay "<take folder>" --start 890     replay a wingrec take
    uv run wingdash.py --replay "<take folder>" --speed 0 --dump ev.json   offline tuning run

It listens to every USB channel (it does not record; run wingrec.py alongside
for that) and flags, per channel:

  POP      a sudden large low-frequency jolt with a hard edge: bad cable or
           connector, phantom thump, a mic being hit.
  CRACKLE  three or more isolated sharp ticks within 15 s.
  CLIP     samples pinned at full scale.
  HOT      peaks above -3 dBFS.

Levels are the raw inputs as the WING sends them to USB, so they do not follow
the console's mutes or faders.
"""

from __future__ import annotations

import argparse
import json
import queue
import socket
import sys
import threading
import time
from collections import deque
from datetime import datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import numpy as np

HERE = Path(__file__).resolve().parent
W, GUARD = 25, 2          # 250 ms of context either side of a frame, 20 ms guard
HLEN = 3000               # 30 s of 10 ms frames kept per channel

TH = {
    "click_score": 40.0,  # spike vs. surroundings
    "click_crest": 7.0,   # spike sharpness within its frame
    "click_jump": 0.01,   # min sample-to-sample jump (-40 dBFS)
    "pop_lf": 0.05,       # min low-frequency excursion
    "pop_ratio": 8.0,     # ...and vs. the lows just before it
    "pop_jump": 0.02,     # ...with a hard edge
    "pop_dc": 0.5,        # ...that leaves the signal sitting off-centre (not a note or a loud voice)
    "sig": 10 ** (-50 / 20),
    "hot": 10 ** (-3 / 20),
    "crackle_n": 3,
    "crackle_win": 15.0,
}


class Analyzer:
    """Fed blocks of float32 audio (frames x channels); keeps per-channel state and an event log."""

    def __init__(self, n_ch: int, rate: int, label, dump: list | None = None):
        self.C, self.rate, self.frame = n_ch, rate, rate // 100
        self.label = label                    # analysis time (s) -> clock string
        self.dump = dump
        self.lock = threading.Lock()
        self.prev = np.zeros((2, n_ch), dtype=np.float32)
        self.h = {k: np.zeros((HLEN, n_ch), dtype=np.float32) for k in ("P", "R", "J", "L", "X")}
        self.floor = np.full(n_ch, 1e-7, dtype=np.float32)
        self.dc = np.zeros(n_ch, dtype=np.float32)
        self.blocks = 0
        self.t = 0.0
        self.level = np.zeros(n_ch, dtype=np.float32)
        self.events: deque[dict] = deque(maxlen=200)
        self.event_id = 0
        self.reset()

    def reset(self) -> None:
        never = np.full(self.C, -1e9)
        self.sig_t, self.hot_t, self.clip_t, self.pop_t, self.tick_t, self.crackle_t = (never.copy() for _ in range(6))
        self.clip_ev_t, self.crackle_ev_t = never.copy(), never.copy()
        self.ticks = [deque(maxlen=64) for _ in range(self.C)]
        self.counts = {k: np.zeros(self.C, dtype=int) for k in ("pop", "crackle", "clip")}
        self.events.clear()

    def _event(self, ch: int, kind: str, t: float, level: float) -> None:
        self.event_id += 1
        self.counts[kind][ch] += 1
        self.events.append({"id": self.event_id, "t": self.label(t), "u": int(ch) + 1, "k": kind,
                            "db": round(float(20 * np.log10(max(level, 1e-9))), 1)})

    def process(self, x: np.ndarray) -> None:
        fr = self.frame
        F = x.shape[0] // fr
        if F == 0:
            return
        x = x[: F * fr]
        C = self.C
        ext = np.concatenate([self.prev, x])
        self.prev = x[-2:].copy()
        hp = np.abs(ext[2:] - 2 * ext[1:-1] + ext[:-2]).reshape(F, fr, C)
        d1 = np.abs(ext[2:] - ext[1:-1]).reshape(F, fr, C)
        xf = x.reshape(F, fr, C)
        frms = np.sqrt((xf * xf).mean(1))
        new = {"P": hp.max(1), "R": np.sqrt((hp * hp).mean(1)), "J": d1.max(1), "L": xf.mean(1), "X": frms}
        pk = np.abs(xf).max(1).max(0)
        rms = frms.max(0)
        for k, v in new.items():
            self.h[k] = np.concatenate([self.h[k][F:], v])
        Ph, Rh, Jh, Lh, Xh = (self.h[k] for k in ("P", "R", "J", "L", "X"))
        if self.blocks % 10 == 0:
            self.floor = np.maximum(np.median(Rh, axis=0), 1e-7)
        self.dc = np.median(Lh[-300:], axis=0)

        with self.lock:
            self.blocks += 1
            t_end = self.t + F * 0.01
            self.t = t_end
            self.level = np.maximum(pk, self.level * 0.7)
            self.sig_t[rms > TH["sig"]] = t_end
            self.hot_t[pk >= TH["hot"]] = t_end
            for ch in np.flatnonzero(pk >= 0.999):
                self.clip_t[ch] = t_end
                if t_end - self.clip_ev_t[ch] > 2.0:
                    self.clip_ev_t[ch] = t_end
                    self._event(ch, "clip", t_end, pk[ch])
            if self.blocks * F < W + GUARD + 100:       # let the history fill first
                return

            # frames that now have a full 250 ms of "after" context
            for i in range(HLEN - F - W - GUARD, HLEN - W - GUARD):
                t = t_end - (HLEN - 1 - i) * 0.01
                before = np.median(Rh[i - W - GUARD: i - GUARD], axis=0)
                after = np.median(Rh[i + GUARD + 1: i + GUARD + 1 + W], axis=0)
                bg = np.maximum(np.maximum(before, after), self.floor)
                score = Ph[i] / bg
                crest = Ph[i] / np.maximum(Rh[i], 1e-9)
                for ch in np.flatnonzero((score > TH["click_score"]) & (crest > TH["click_crest"])
                                         & (Jh[i] > TH["click_jump"])):
                    if t - self.tick_t[ch] < 0.06:
                        continue
                    self.tick_t[ch] = t
                    self.ticks[ch].append(t)
                    if self.dump is not None:
                        self.dump.append({"k": "tick", "u": int(ch) + 1, "t": round(t, 2),
                                          "score": round(float(score[ch]), 1), "jump": round(float(Jh[i, ch]), 4)})
                    recent = sum(1 for u in self.ticks[ch] if t - u <= TH["crackle_win"])
                    if recent >= TH["crackle_n"]:
                        self.crackle_t[ch] = t
                        if t - self.crackle_ev_t[ch] > TH["crackle_win"]:
                            self.crackle_ev_t[ch] = t
                            self._event(ch, "crackle", t, float(Jh[i, ch]))

                lc = np.abs(Lh[i] - self.dc)
                lf_bg = np.median(np.abs(Lh[i - W - GUARD: i - GUARD] - self.dc), axis=0)
                jmax = Jh[i - 1: i + 2].max(0)
                ratio = lc / np.maximum(lf_bg, 1e-5)
                dcness = lc / np.maximum(Xh[i], 1e-9)       # 1 = frame is all offset, ~0 = evenly swinging audio
                if self.dump is not None:
                    for ch in np.flatnonzero((lc > 0.02) & (ratio > 3) & (jmax > 0.003)):
                        self.dump.append({"k": "popc", "u": int(ch) + 1, "t": round(t, 2), "lf": round(float(lc[ch]), 4),
                                          "ratio": round(float(ratio[ch]), 1), "jump": round(float(jmax[ch]), 4),
                                          "dc": round(float(dcness[ch]), 3)})
                for ch in np.flatnonzero((lc > TH["pop_lf"]) & (ratio > TH["pop_ratio"]) & (jmax > TH["pop_jump"])
                                         & (dcness > TH["pop_dc"])):
                    fresh = t - self.pop_t[ch] > 0.3
                    self.pop_t[ch] = t
                    if fresh:
                        self._event(ch, "pop", t, float(lc[ch]))

    def snapshot(self) -> dict:
        with self.lock:
            t = self.t
            lvl = 20 * np.log10(np.maximum(self.level, 1e-6))
            chans = []
            for ch in range(self.C):
                if t - self.pop_t[ch] < 10:
                    st = "pop"
                elif t - self.clip_t[ch] < 10:
                    st = "clip"
                elif t - self.crackle_t[ch] < 10:
                    st = "crackle"
                elif t - self.hot_t[ch] < 5:
                    st = "hot"
                else:
                    st = "ok"
                last = max(self.pop_t[ch], self.clip_t[ch], self.crackle_t[ch])
                chans.append({"u": ch + 1, "db": round(float(lvl[ch]), 1), "sig": int(t - self.sig_t[ch] < 0.6),
                              "st": st, "pop": int(self.counts["pop"][ch]), "crk": int(self.counts["crackle"][ch]),
                              "clip": int(self.counts["clip"][ch]),
                              "ago": int(t - last) if last > -1e8 else None})
            return {"clock": self.label(t), "ch": chans, "log": list(self.events)[-60:][::-1]}


# ----------------------------------------------------------------------------- sources

class App:
    def __init__(self, args):
        self.args = args
        self.analyzer: Analyzer | None = None
        self.status = "starting"
        self.source = ""
        self.last_block = 0.0
        self.stop = threading.Event()
        self.channels = load_channels(args.channels)
        self.dump: list | None = [] if args.dump else None


def load_channels(path: str | None) -> dict[int, dict]:
    p = Path(path) if path else HERE / "channels.json"
    if not p.exists():
        return {}
    return {c["usb"]: c for c in json.loads(p.read_text())}


def device_present(query: str) -> bool:
    """Ask a fresh process whether the device still exists (this one's list is frozen while a stream is open)."""
    import subprocess
    code = ("import sounddevice as sd,sys;"
            "sys.exit(0 if any(sys.argv[1].lower() in d['name'].lower() and d['max_input_channels']>0 "
            "for d in sd.query_devices()) else 3)")
    try:
        return subprocess.run([sys.executable, "-c", code, query], timeout=10, capture_output=True).returncode != 3
    except Exception:
        return True                             # can't tell: assume it is still there


def live_source(app: App) -> None:
    import sounddevice as sd
    query = app.args.device
    while not app.stop.is_set():
        try:
            sd._terminate()
            sd._initialize()            # refresh the device list so a re-plugged WING is found
            found = [(i, d) for i, d in enumerate(sd.query_devices())
                     if query.lower() in d["name"].lower() and d["max_input_channels"] > 0]
            if not found:
                app.status = f"waiting for '{query}' (not connected)"
                app.stop.wait(2)
                continue
            idx, dev = max(found, key=lambda m: m[1]["max_input_channels"])
            C, rate = dev["max_input_channels"], int(dev["default_samplerate"])
            if not app.analyzer or app.analyzer.C != C or app.analyzer.rate != rate:
                t0 = time.time()
                app.analyzer = Analyzer(C, rate, lambda t, t0=t0: time.strftime("%H:%M:%S", time.localtime(t0 + t)), app.dump)
            az = app.analyzer
            q: queue.Queue = queue.Queue(maxsize=100)

            def cb(indata, frames, tinfo, status):
                try:
                    q.put_nowait(indata.copy())
                except queue.Full:
                    pass

            with sd.InputStream(device=idx, channels=C, samplerate=rate, blocksize=rate // 10,
                                dtype="float32", latency="high", callback=cb):
                app.source = f"{dev['name']} · {C} ch · {rate} Hz"
                app.status = "ok"
                last = time.monotonic()
                zero_since, probed = None, 0.0
                while not app.stop.is_set():
                    try:
                        block = q.get(timeout=0.5)
                    except queue.Empty:
                        if time.monotonic() - last > 3:
                            break               # device went away
                        continue
                    last = time.monotonic()
                    # When the WING drops off USB (e.g. "WING data" switched on), macOS quietly
                    # feeds this stream from the Mac's own microphone instead: input 1 carries
                    # room sound and every other input is exact digital silence. Don't show that
                    # as the WING - confirm the device is gone and go back to waiting.
                    if C > 4 and not np.any(block[:, 2:]):
                        zero_since = zero_since or last
                        if last - zero_since > 2 and last - probed > 15:
                            probed = last
                            if not device_present(query):
                                break
                    else:
                        zero_since = None
                    app.last_block = time.time()
                    az.process(block)
            app.status = "audio stopped - reconnecting"
        except Exception as e:                  # keep the dashboard up whatever the device does
            app.status = f"audio error: {e}"
            app.stop.wait(2)


def replay_source(app: App) -> None:
    import re
    take = Path(app.args.replay)
    files = sorted(p for p in take.glob("*.wav") if not p.name.startswith("."))
    if not files:
        sys.exit(f"No WAV files in {take}")
    rate = int.from_bytes(files[0].open("rb").read(28)[24:28], "little")
    n = min((p.stat().st_size - 44) // 3 for p in files)
    m = re.match(r"(\d{4}-\d\d-\d\d \d\d\.\d\d\.\d\d)", take.name)
    t0 = datetime.strptime(m.group(1), "%Y-%m-%d %H.%M.%S") if m else datetime(2000, 1, 1)
    start = int(app.args.start * rate)
    end = min(n, int((app.args.start + app.args.seconds) * rate)) if app.args.seconds else n
    az = app.analyzer = Analyzer(len(files), rate, lambda t: (t0 + timedelta(seconds=app.args.start + t)).strftime("%H:%M:%S"), app.dump)
    app.source = f"REPLAY {take.name}"
    app.status = "ok"
    handles = [p.open("rb") for p in files]
    for h in handles:
        h.seek(44 + start * 3)
    chunk, block = rate * 2, rate // 10
    pos, began = start, time.monotonic()
    while pos < end and not app.stop.is_set():
        k = min(chunk, end - pos)
        buf = np.empty((k, len(files)), dtype=np.float32)
        for c, h in enumerate(handles):
            b = np.frombuffer(h.read(k * 3), dtype=np.uint8).reshape(-1, 3)
            wide = np.zeros((len(b), 4), dtype=np.uint8)
            wide[:, 1:] = b
            buf[: len(b), c] = (wide.view("<i4").ravel() >> 8) / 8388608.0
        for o in range(0, k - block + 1, block):
            az.process(buf[o: o + block])
            app.last_block = time.time()
            if app.args.speed > 0:
                due = began + ((pos - start + o + block) / rate) / app.args.speed
                time.sleep(max(0.0, due - time.monotonic()))
        pos += k
    app.status = "replay finished"
    if app.args.speed == 0:
        app.stop.set()


# ----------------------------------------------------------------------------- web

def make_handler(app: App):
    class H(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def _send(self, code, body: bytes, ctype: str):
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            if self.path.split("?")[0] == "/":
                self._send(200, PAGE.encode(), "text/html; charset=utf-8")
            elif self.path.startswith("/state"):
                az = app.analyzer
                s = az.snapshot() if az else {"clock": "", "ch": [], "log": []}
                for c in s["ch"]:
                    meta = app.channels.get(c["u"], {})
                    c["n"] = meta.get("name") or ""
                    c["c"] = meta.get("ch")
                    c["dup"] = int(bool(meta.get("dup")))
                names = {u: m.get("name") for u, m in app.channels.items()}
                for e in s["log"]:
                    e["n"] = names.get(e["u"]) or f"USB {e['u']}"
                s.update(status=app.status, source=app.source,
                         stale=bool(app.status == "ok" and time.time() - app.last_block > 2))
                self._send(200, json.dumps(s, default=float).encode(), "application/json")
            else:
                self._send(404, b"not found", "text/plain")

        def do_POST(self):
            if self.path == "/reset" and app.analyzer:
                with app.analyzer.lock:
                    app.analyzer.reset()
                self._send(200, b"{}", "application/json")
            else:
                self._send(404, b"not found", "text/plain")
    return H


PAGE = r"""<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover">
<title>WING mics</title>
<style>
:root{--bg:#0b0d10;--panel:#14181d;--line:#232a32;--txt:#e8edf2;--dim:#7d8894;--ok:#2fbf71;--warn:#f0a020;--bad:#ff3b3b;--crk:#ff8a1f}
*{box-sizing:border-box}
html,body{margin:0;background:var(--bg);color:var(--txt);font:14px/1.3 -apple-system,BlinkMacSystemFont,"Segoe UI",Roboto,sans-serif;-webkit-text-size-adjust:100%}
header{position:sticky;top:0;z-index:5;background:rgba(11,13,16,.96);border-bottom:1px solid var(--line);padding:8px max(10px,env(safe-area-inset-left)) 8px}
.bar{display:flex;flex-wrap:wrap;gap:6px 12px;align-items:center}
.bar h1{font-size:15px;margin:0;font-weight:650;letter-spacing:.02em}
.src{color:var(--dim);font-size:12px;flex:1 1 140px;min-width:0;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.clock{font-variant-numeric:tabular-nums;font-size:15px;font-weight:600}
button{background:var(--panel);color:var(--txt);border:1px solid var(--line);border-radius:7px;padding:6px 10px;font:inherit;font-size:12px;cursor:pointer}
button.on{border-color:var(--ok);color:var(--ok)}
#banner{display:none;margin-top:8px;padding:10px 12px;border-radius:8px;background:var(--bad);color:#fff;font-weight:700;font-size:15px}
#alerts{display:flex;flex-wrap:wrap;gap:6px;margin-top:8px;min-height:30px;align-items:center}
#alerts .none{color:var(--dim);font-size:13px}
.chip{padding:5px 10px;border-radius:7px;font-weight:750;font-size:clamp(13px,2.2vw,18px);color:#fff;background:var(--bad)}
.chip.crackle{background:var(--crk);color:#1a0d00}.chip.hot{background:var(--warn);color:#1a1200}
.chip small{font-weight:600;opacity:.85;margin-left:6px}
main{display:grid;grid-template-columns:1fr;gap:12px;padding:10px max(10px,env(safe-area-inset-left)) 24px}
@media(min-width:1100px){main{grid-template-columns:1fr 300px;align-items:start}aside{position:sticky;top:120px}}
#grid{display:grid;gap:8px;grid-template-columns:repeat(auto-fill,minmax(clamp(132px,21vw,200px),1fr))}
.tile{background:var(--panel);border:1px solid var(--line);border-left:4px solid var(--line);border-radius:9px;padding:7px 9px 5px;min-width:0;transition:background .25s,border-color .25s}
.tile .top{display:flex;align-items:baseline;gap:6px}
.name{flex:1;min-width:0;font-weight:700;font-size:clamp(13px,1.6vw,17px);white-space:nowrap;overflow:hidden;text-overflow:ellipsis;color:var(--dim)}
.num{color:var(--dim);font-size:11px;font-variant-numeric:tabular-nums;flex:none;min-width:15px;text-align:right}
.db{color:var(--dim);font-size:11px;font-variant-numeric:tabular-nums;flex:none}
.hist{display:none;font-size:11px;color:var(--dim);white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.tile.sig{border-left-color:var(--ok)}.tile.sig .name{color:var(--txt)}
.meter{position:relative;height:10px;margin:6px 0 4px;background:#0a0c0f;border-radius:5px;overflow:hidden}
.fill{position:absolute;inset:0 auto 0 0;width:0;background:var(--ok);border-radius:5px;transition:width .12s linear}
.fill.y{background:var(--warn)}.fill.r{background:var(--bad)}
.hold{position:absolute;top:0;bottom:0;width:2px;background:#fff;opacity:.7;left:0}
.badge{font-weight:800;font-size:11px;padding:1px 6px;border-radius:4px;letter-spacing:.04em;display:none;flex:none}
.tile.pop,.tile.clip{background:#4a0d0d;border-color:var(--bad);animation:pulse .8s ease-in-out infinite alternate}
.tile.pop .name,.tile.clip .name,.tile.crackle .name,.tile.hot .name{color:#fff}
.tile.pop .badge,.tile.clip .badge{display:inline;background:var(--bad);color:#fff}
.tile.crackle{background:#3d2206;border-color:var(--crk)}.tile.crackle .badge{display:inline;background:var(--crk);color:#1a0d00}
.tile.hot{border-color:var(--warn)}.tile.hot .badge{display:inline;background:var(--warn);color:#1a1200}
@keyframes pulse{from{box-shadow:0 0 0 0 rgba(255,59,59,0)}to{box-shadow:0 0 0 3px rgba(255,59,59,.55)}}
@media(prefers-reduced-motion:reduce){.tile.pop,.tile.clip{animation:none}}
aside h2{font-size:12px;text-transform:uppercase;letter-spacing:.08em;color:var(--dim);margin:0 0 6px}
#log{background:var(--panel);border:1px solid var(--line);border-radius:9px;max-height:60vh;overflow:auto}
#log div{display:flex;gap:8px;padding:6px 9px;border-bottom:1px solid var(--line);font-size:13px}
#log div:last-child{border-bottom:0}
#log .t{color:var(--dim);font-variant-numeric:tabular-nums;flex:none}
#log .k{font-weight:800;flex:none;width:68px}.k.pop,.k.clip{color:var(--bad)}.k.crackle{color:var(--crk)}
#log .n{flex:1;min-width:0;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;font-weight:600}
#log .empty{color:var(--dim)}
</style></head><body>
<header>
  <div class="bar">
    <h1>WING mics</h1><span class="src" id="src">connecting…</span>
    <span class="clock" id="clock"></span>
    <button id="sort">Problems first</button><button id="all">All inputs</button><button id="reset">Reset counts</button>
  </div>
  <div id="banner"></div>
  <div id="alerts"><span class="none">No problems right now</span></div>
</header>
<main>
  <section id="grid"></section>
  <aside><h2>Problem log</h2><div id="log"><div class="empty">Nothing yet</div></div></aside>
</main>
<script>
const $=id=>document.getElementById(id), grid=$('grid'), tiles={}, hold={};
const WORD={pop:'POP',clip:'CLIP',crackle:'CRACKLE',hot:'HOT'}, RANK={pop:0,clip:1,crackle:2,hot:3,ok:9};
let sortProblems=false, showAll=false, fails=0, lastOrder='';
const pct=db=>Math.max(0,Math.min(100,(db+60)/60*100));
const ago=s=>s<60?s+'s ago':Math.floor(s/60)+'m ago';
function tile(c){
  const d=document.createElement('div');d.className='tile';
  d.innerHTML='<div class="top"><span class="num"></span><span class="name"></span><span class="badge"></span><span class="db"></span></div><div class="meter"><div class="fill"></div><div class="hold"></div></div><div class="hist"></div>';
  d.q=s=>d.querySelector(s);grid.appendChild(d);return d;
}
function render(s){
  $('src').textContent=s.source||'';$('clock').textContent=s.clock||'';
  const b=$('banner'), msg=s.status!=='ok'?s.status.toUpperCase():(s.stale?'NO AUDIO ARRIVING FROM THE WING':'');
  b.style.display=msg?'block':'none';b.textContent=msg;
  const vis=s.ch.filter(c=>showAll||(c.n&&!c.dup)||c.st==='pop'||c.st==='clip'||c.st==='crackle');
  const key=c=>sortProblems?[RANK[c.st],-(c.pop+c.crk+c.clip),c.c??99,c.u]:[c.c??99,c.u];
  vis.sort((a,b)=>{const x=key(a),y=key(b);for(let i=0;i<x.length;i++)if(x[i]!==y[i])return x[i]-y[i];return 0});
  const seen=new Set();
  for(const c of vis){
    seen.add(c.u);const d=tiles[c.u]||(tiles[c.u]=tile(c));
    d.className='tile '+(c.st!=='ok'?c.st:'')+(c.sig?' sig':'');
    d.q('.name').textContent=c.n||('USB '+c.u);
    d.q('.num').textContent=c.c?c.c:('u'+c.u);
    const f=d.q('.fill');f.style.width=pct(c.db)+'%';f.className='fill'+(c.db>-3?' r':c.db>-12?' y':'');
    const h=hold[c.u]=Math.max(c.db,(hold[c.u]??-60)-0.6);d.q('.hold').style.left='calc('+pct(h)+'% - 2px)';
    d.q('.badge').textContent=WORD[c.st]||'';
    const parts=[];if(c.pop)parts.push('pop ×'+c.pop);if(c.crk)parts.push('crackle ×'+c.crk);if(c.clip)parts.push('clip ×'+c.clip);
    const hs=d.q('.hist');hs.textContent=parts.length?parts.join(' · ')+(c.ago!=null?' · '+ago(c.ago):''):'';hs.style.display=parts.length?'block':'none';
    d.q('.db').textContent=c.st!=='ok'?'':(c.db>-59?c.db.toFixed(0):'');
  }
  for(const u in tiles)if(!seen.has(+u)){tiles[u].remove();delete tiles[u]}
  const order=vis.map(c=>c.u).join(',');
  if(order!==lastOrder){lastOrder=order;for(const c of vis)grid.appendChild(tiles[c.u])}
  const al=s.ch.filter(c=>c.st!=='ok').sort((a,b)=>RANK[a.st]-RANK[b.st]);
  $('alerts').innerHTML=al.length?al.map(c=>'<span class="chip '+c.st+'">'+esc(c.n||'USB '+c.u)+'<small>'+WORD[c.st]+'</small></span>').join(''):'<span class="none">No problems right now</span>';
  $('log').innerHTML=s.log.length?s.log.map(e=>'<div><span class="t">'+e.t+'</span><span class="k '+e.k+'">'+WORD[e.k]+'</span><span class="n">'+esc(e.n)+'</span></div>').join(''):'<div class="empty">Nothing yet</div>';
}
const esc=t=>String(t).replace(/[&<>"]/g,m=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[m]));
async function tick(){
  try{const r=await fetch('/state',{cache:'no-store'});render(await r.json());fails=0}
  catch(e){if(++fails>5){const b=$('banner');b.style.display='block';b.textContent='LOST CONNECTION TO THE DASHBOARD ON THE MAC'}}
  setTimeout(tick,150);
}
$('sort').onclick=e=>{sortProblems=!sortProblems;e.target.classList.toggle('on',sortProblems)};
$('all').onclick=e=>{showAll=!showAll;e.target.classList.toggle('on',showAll)};
$('reset').onclick=()=>fetch('/reset',{method:'POST'});
tick();
</script></body></html>
"""


def lan_ip() -> str | None:
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("10.255.255.255", 1))
        return s.getsockname()[0]
    except OSError:
        return None


def main() -> None:
    ap = argparse.ArgumentParser(description="Live mic dashboard for a Behringer WING over USB.")
    ap.add_argument("-d", "--device", default="WING")
    ap.add_argument("-p", "--port", type=int, default=8642)
    ap.add_argument("--channels", help="channels.json (default: next to this script)")
    ap.add_argument("--local-only", action="store_true", help="only this Mac can open the dashboard")
    ap.add_argument("--replay", help="replay a wingrec take folder instead of live audio")
    ap.add_argument("--start", type=float, default=0.0, help="replay: start this many seconds in")
    ap.add_argument("--seconds", type=float, help="replay: stop after this many seconds")
    ap.add_argument("--speed", type=float, default=1.0, help="replay speed; 0 = as fast as possible, no web page")
    ap.add_argument("--dump", help="write detector candidates to this JSON file (for tuning)")
    args = ap.parse_args()

    app = App(args)
    src = threading.Thread(target=replay_source if args.replay else live_source, args=(app,), daemon=True)

    if args.replay and args.speed == 0:
        src.start()
        src.join()
        az = app.analyzer
        print(f"{'usb':>4} {'name':<14}{'pop':>5}{'crackle':>9}{'clip':>6}")
        for ch in range(az.C):
            row = [int(az.counts[k][ch]) for k in ("pop", "crackle", "clip")]
            if any(row):
                print(f"{ch + 1:>4} {app.channels.get(ch + 1, {}).get('name') or '-':<14}{row[0]:>5}{row[1]:>9}{row[2]:>6}")
        if args.dump:
            Path(args.dump).write_text(json.dumps(app.dump))
        return

    server = ThreadingHTTPServer(("127.0.0.1" if args.local_only else "0.0.0.0", args.port), make_handler(app))
    src.start()
    print(f"Dashboard: http://localhost:{args.port}")
    if not args.local_only and (ip := lan_ip()):
        print(f"On a phone or tablet on the same network: http://{ip}:{args.port}")
    print("Ctrl+C to stop.", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        app.stop.set()
        if args.dump:
            Path(args.dump).write_text(json.dumps(app.dump))


if __name__ == "__main__":
    main()
