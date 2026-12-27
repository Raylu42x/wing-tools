# wing-tools

Record every channel of a Behringer WING over USB, and watch a live dashboard that flags
popping, crackling and clipping mics by name while the show runs.

It is a **monitor and recorder only**. It listens to the audio the console sends over USB.
It never sends anything to the console and cannot mute or change anything on it.

| Tool | What it does |
|---|---|
| `./wing dash` | Live dashboard in a browser: one tile per mic, level meters, POP / CRACKLE / CLIP / HOT alerts. Works on a phone, tablet or laptop. |
| `./wing check` | "Who's missing?" Listens for 15 seconds and lists every input with nothing on it. |
| `./wing rec` | Multitrack recorder: one WAV per input, named after the channel. |
| `./wing names` | Reads a console snapshot and names every USB input for the other tools. |
| `./wing scan` | Goes through a finished recording and lists pops, clicks and clipping per mic with times. |

Tested on a Mac (Apple silicon) with a WING sending 48 channels at 48 kHz. It has not been
tried on Windows or Linux.

## Get going (5 minutes)

**1. Install `uv`** (once). It fetches Python and the audio libraries by itself the first time you run a tool.

```bash
brew install uv
```

No Homebrew? Use `curl -LsSf https://astral.sh/uv/install.sh | sh` instead.

**2. Get this folder**

```bash
git clone https://github.com/Raylu42x/wing-tools.git
```

```bash
cd wing-tools
```

**3. Plug the console in.** Cable from the square USB socket on the back of the WING to the
computer. Then check the computer sees it:

```bash
./wing list
```

You should see a line like `WING, Core Audio (48 in, 48 out)`. If not, go to
[Troubleshooting](#troubleshooting) before anything else.

**4. Name the inputs** (optional, but worth it). Save a snapshot on the console, get the
`.snap` file onto the computer (see [Getting a snapshot off the console](#getting-a-snapshot-off-the-console)), then:

```bash
./wing names "/Volumes/WING_DATA/MY SHOW.snap"
```

That writes `channels.json` and `names.txt` next to the tools. Without them everything
still works; inputs are just called "USB 1", "USB 2" and files "Track 01", "Track 02".

**5. Start the dashboard**

```bash
./wing dash
```

Open the address it prints. It prints a second address for phones and tablets on the same
network.

## Show day

1. **Plug in early and run `./wing list`.** If the WING is missing, you want to find out
   while there is still time to reboot the console.
2. **`./wing dash`** and leave it open.
3. **Mic check: `./wing check`.** Anyone under "Nothing on" has a pack that is off,
   unplugged or not patched.
4. **Record.** In a second terminal window:

   ```bash
   ./wing rec "/Volumes/MY DRIVE/WING Recordings"
   ```

   Press Ctrl+C when the show ends, and wait for the "Stopped" line before unplugging the
   drive. Leave the folder out and it records to `~/Music/WING Recordings`.
5. **Afterwards, if something sounded wrong:** `./wing scan "<the take folder>"`.

The recorder and the dashboard can run at the same time; the Mac lets both listen to the WING.

### How much disk does a recording take?

All 48 channels at 24-bit is about **25 GB per hour**. A 2 h 45 min show came to 64 GB.
Use an external SSD formatted exFAT or APFS. The recorder prints the time left on the disk
and stops cleanly if it is about to fill up.

## Reading the dashboard

Each tile is one input: console channel number, name, a level meter with peak hold, and a
green edge while there is signal. Buttons at the top: **Problems first**, **All inputs**,
**Reset counts**. Alerts stay on the tile for a few seconds, then move to the running count
and the log at the bottom.

| Alert | What it means | Usual cause |
|---|---|---|
| **POP** (red) | A sudden jolt that leaves the signal sitting off-centre | Bad cable or connector, a pack being switched on, phantom power thump, mic hit |
| **CRACKLE** (orange) | Three or more sharp ticks within 15 seconds | Failing cable, loose connector, sweat in a mic |
| **CLIP** (red) | Samples pinned at full scale | Preamp gain too high |
| **HOT** (amber) | Peaks above −3 dBFS | Close to clipping; consider backing the gain off |

Things worth knowing:

- **The levels ignore the console's mutes and faders.** You are seeing the raw input, so a
  muted channel still shows its mic. That is what makes it useful for spotting a problem
  before you unmute someone.
- **Packs being switched on will show as POP.** Expect a burst of alerts at power-up; press
  **Reset counts** once everyone is on.
- **Mix outputs** (matrix, main) routed to USB are analysed like mics, so music on them can
  raise alerts that mean nothing. Ignore those tiles or leave them off USB.
- If the banner says **NO AUDIO ARRIVING** or **WAITING FOR 'WING'**, the console has dropped
  off USB. The dashboard reconnects by itself when it comes back.

## Getting a snapshot off the console

1. Save a snapshot on the console.
2. Switch on the console's USB data access (ours calls it "WING data"). The console now
   appears on the computer as a drive called `WING_DATA`.
3. Run `./wing names "/Volumes/WING_DATA/<name>.snap"`.
4. **Switch data access off again.** While it is on, the console is *only* a drive: it sends
   no audio, so the dashboard and recorder get nothing. Never do this during a show or a
   recording.

A USB stick works too: save the snapshot to the stick and plug the stick into the computer.

`./wing names <file> --show` prints the tables without writing anything. It lists every
console channel in order with the input it is patched to (for example stagebox `B 12`),
preamp gain, phantom power and mute, and tells you which named channels are *not* routed to
USB, since the tools cannot hear those.

Re-run it whenever the USB routing or the channel names change, then restart the dashboard.
The previous files are kept as `channels.prev.json` and `names.prev.txt`. Recordings made
under an old routing keep their old file names, so keep a copy of the old `channels.json`
if you want to replay them in the dashboard.

## Troubleshooting

**The WING is not in `./wing list`.**
Work through these in order.

1. Is USB data access ("WING data") switched on at the console? Switch it off. This is the
   most common cause, and audio comes back within a few seconds.
2. Is the cable in the square USB-B socket on the rear panel? The flat sockets are for
   sticks only.
3. **Reboot the console.** This is what fixed it for us after ninety minutes of swapping
   cables: the console's USB port had simply stopped answering. We used the console's
   shutdown, then its reboot. It drops all audio for about a minute, so do it before the
   house opens.
4. Only then suspect cables, hubs and adapters. Plugging straight into the computer rules
   out a hub.

On a Mac you can tell a dead console port from a dead cable: if the computer notices the
cable but no device ever appears, the cable and the computer's port are fine and the
console is not answering.

**The dashboard shows one input with sound and everything else completely dead.**
The console dropped off USB and macOS quietly swapped in the computer's own microphone. The
dashboard detects this and goes back to waiting; `./wing check` refuses to report it. The
recorder does **not** detect it, so a recording running at that moment will contain the
laptop microphone on track 1 from then on.

**The names are wrong or shifted.**
The USB routing on the console changed since `channels.json` was made. Save a new snapshot
and run `./wing names` again.

**`./wing check` says "nothing" for a mic that works at the desk.**
That channel's input is probably not routed to a USB output. `./wing names <file> --show`
lists the channels that are not sent to USB.

**The recording has "dropouts".**
The disk could not keep up. Use an SSD, not a spinning drive or a slow stick, and plug it
straight into the computer.

**A recording was cut off (power loss, drive pulled).**
The audio is there but the files were never closed, so players show them as empty.
`./wing scan` can still read them.

## What is in this folder

| File | |
|---|---|
| `wing` | The launcher. `./wing help` lists the commands. |
| `wingdash.py` | Dashboard. Options: `-p PORT`, `--local-only`, `--replay "<take>"` to play a recording back through the detector. |
| `wingcheck.py` | Mic check. Options: `-t SECONDS`, `--missing`, `--all`. |
| `wingrec.py` | Recorder. Options: `-c 1-16,41-48` to record only some inputs, `--bits 16`, `-t SECONDS`, `--drop-silent`. |
| `wingsnap.py` | Snapshot reader. Options: `--show`, `-o FOLDER`. |
| `popcheck.py` | Offline scan of a take. Options: `--json out.json`. |
| `examples/` | What `channels.json` and `names.txt` look like, if you would rather write them by hand. |
| `channels.json`, `names.txt` | Yours. Made by `./wing names`, not kept in git. |

Every tool can also be run directly, for example `uv run wingcheck.py --help`.

## How the detection works

Audio is looked at in 10 ms frames, per input. The thresholds live in the `TH` table near the
top of `wingdash.py`; `popcheck.py` uses the same rules offline.

- **Tick:** a spike in the second difference of the signal more than 40× the level just
  before *and* just after it, much sharper than noise, with a sample-to-sample jump above
  −40 dBFS. Word beginnings and endings fail the before-and-after test.
- **CRACKLE:** three or more ticks within 15 seconds.
- **POP:** the frame's average (its content below roughly 50 Hz) jumps past 0.05 of full
  scale and 8× what it was in the previous quarter second, with a hard edge, **and** the
  signal ends up sitting off-centre: the offset is more than half the frame's overall level.
  That last condition is what separates an electrical pop from a keyboard note or a shouted
  line, which are loud but stay centred.
- **CLIP:** any sample at full scale. **HOT:** a peak above −3 dBFS.

The POP rule was tuned on real recordings of this rig: it caught every bout of one actor's
failing mic at a mic check (77 of 79 pops, missing two inside bursts) and raised no alarms on
the keyboard or the loudest voice across a 2 h 46 min show, where the first version had
raised over a hundred.

## Limits and notes for whoever works on this next

- Nothing here talks to the console. Mute state, scene recall and channel names come only
  from a snapshot file. Reading them live would need the console on the same network.
- `wingsnap.py` reads the snapshot's JSON as found on one console and firmware. Mix outputs
  (matrix, main, bus) used as USB sources are assumed to be numbered in left/right pairs;
  that was inferred from one snapshot, not from Behringer's documentation.
- The console we used keeps its clock a day ahead, so do not trust snapshot file dates.
- `wingrec.py` only finishes the WAV headers when it is stopped cleanly (Ctrl+C).
- The dashboard has no password. Anyone on the same network can open it; use
  `--local-only` to keep it to the one computer.
- The reboot fix and the "WING data" behaviour in Troubleshooting are what we observed on
  one console, not manufacturer guidance.

## License

MIT. See [LICENSE](LICENSE).
