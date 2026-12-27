# Example channel files

`./wing names <file.snap>` writes the real ones for you. These show the format in case you
would rather write them by hand; copy them next to the tools as `channels.json` and `names.txt`.

**`channels.json`** — one entry per USB input you want named. Read by the dashboard and the mic check.

| Field | Meaning |
|---|---|
| `usb` | USB input number, 1–48 |
| `ch` | Console channel number shown on the tile, or `null` |
| `name` | Name shown on the tile; `""` leaves the input unnamed |
| `dup` | `true` hides an input that repeats one already listed |
| `src` | Where it is patched from (information only) |

**`names.txt`** — line N names USB input N for the recorder's files. A blank line keeps the
default name (`Track 07.wav`).
