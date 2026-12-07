# Count lab: label who is in the room while the C5 records

The count lab records the board's CSI over Wi-Fi (UDP) while a person in
the room taps how many people are there, how many are walking and which
seats are taken. The recordings plus labels are the training data for a
people-count model.

**Status (2026-12-01):** recorded from two real C5 boards on an office AP
since 2026-11-20 (docs/TESTING.md §5.1); since 2026-11-30 the boards can also
keep a night in their own flash (`flog_export.py`, DECISIONS D-179). No
labelled session has been recorded yet, so no presence or count accuracy has
been measured. One C5 link can learn a rough count, not exact
seats. Seat clicks are kept for when more nodes are added.

## Files

| File | What it is |
|---|---|
| `lab_server.py` | subscribes to the board's stream, records sessions, serves the page |
| `lab.html` | the labelling page (one file, works offline, phone-friendly) |
| `csi_record.py` | reads a session folder: `iter_records`, `decode_amplitude`, `load_labels`, `label_at`, `load_meta`, `load_layout` |
| `fake_board.py` | a UDP stand-in for the board (synthetic CSI, seeded hidden people schedule) |
| `count_train.py` | trains / evaluates an experimental count model on session folders |
| `js11_to_log.py` | writes a session's JS11 detect lines and labels as a log for `tools/session_score.py` (presence scoring, below) |
| `range_map.py` | a measured disturbance map from a walk-test session: how much the CSI moved while one person moved at each spot (below) |
| `range_dashboard.py` + `range_dashboard.html` | one page for every board: placement, each link's model zone, each board's live `dist`, and every board's measured map (below) |
| `flog_export.py` | a Step 11 flash-log dump (`esptool read-flash 0x210000 0x5F0000`, CONFIG_CSI_FLASH_LOG, DECISIONS D-179) to a session folder: JS11 rebuilt exactly, sparse CS11 frames, `--empty-window` for ASSUMED empty labels |
| `presence_dashboard.py` + `presence_dashboard.html` | one page for every board (`127.0.0.1:8830`): room verdict, per-board status, motion/deviation timelines, CSI waterfall, overnight shares from `flog_export.py` sessions incl. the D-180 shadow debounce table. Detector output, **not an accuracy** |
| `flog_fetch.py` | downloads a board's flash log over Wi-Fi (`--board-mac MAC OUT.bin`, then `flog_export.py`); needs a firmware built with `CSI_FLASH_LOG_DL_KEY` and the same key in `~/.config/esp32c5_csi/flog.key`, mode 600 (DECISIONS D-182). Not encrypted on the network; don't run it while a board calibrates |
| `board_ctl.py` | a board over Wi-Fi, no cable: `status`, `logs` (download + export + report), `calibrate --at HH:MM` (empty room), `upload FIRMWARE.bin`, `reboot`; firmware built with `CSI_REMOTE_CTL` (DECISIONS D-183), same key file, boards listed in `~/.config/esp32c5_csi/boards` |
| `shadow_report.py` | per-N report from shadow-debounce logs (D-180): bit-0 self-check, blips in an assumed-empty window, onset delay and missed episodes outside it; says which nights it scored and when the newest is missing. Not an accuracy |
| `test_count_lab.py` | host tests: `python3 -m unittest tools/count_lab/test_count_lab.py -v` (88 on 2026-12-04) |

Python 3 with numpy only.

## How to use it

1. **Flash the streaming firmware.** Run these for `step11_count_extender`:
   - `tools/linux_idf.sh menuconfig step11_count_extender` to set the
     Wi-Fi. This keeps the `sdkconfig` with the credentials in the build
     folder, outside the repo. Never run plain `idf.py menuconfig` in the
     step folder.
   - `tools/linux_idf.sh build step11_count_extender`
   - `tools/linux_idf.sh flash step11_count_extender`
2. **Find the board's IP.** Read it from the boot log
   (`tools/linux_idf.sh monitor step11_count_extender`). Look for the line
   `board IP a.b.c.d - stream: waiting for HELLO on udp/5011`.
   Close the monitor afterwards.
3. **Start the server** on a PC in the same network:
   `python3 tools/count_lab/lab_server.py --board a.b.c.d`
4. **Open the page** at `http://localhost:8811/`. By default the server
   listens on this PC only (`127.0.0.1`). To label from a phone, start it
   with `--bind 0.0.0.0` **on a trusted network only** and open the
   `http://<PC IP>:8811/` address it prints: the page and its write API
   have no password, so anyone who can reach the port could start or stop
   recordings and write labels (the server prints a WARNING line).
   The header turns green ("streaming") once CSI arrives.
5. **Draw the room** on the **Layout** tab:
   - Set the grid size and the cell size in metres.
   - Tap cells to place seats (S1, S2, ...), the C5 board and the AP/router.
   - Name seats if you like, then press **Save layout**.

   The last layout is kept for the next session.
6. **Start recording** on the **Label** tab. Add a note (room, door, who is
   labelling) and press **Start recording**.
7. **Label continuously.** Whenever the room changes:
   - Tap the people count `0`-`6` (keys `0`-`6`). For 7 or more, use the
     `-` / `+` stepper under the buttons (keys `+` and `-`): the exact
     number up to 50 is stored and shown.
   - Use **Walking** `-`/`+` (keys `W` and `S`).
   - Tap occupied seats (on a phone, the big seat buttons under the map;
     keys `Shift`+`1`-`9` toggle S1-S9).
   - **Undo** is `U`, **Not sure** is `X`.

   The count is everyone in the room, seated plus walking. Until you tap a
   count, seats plus walkers set it. Once you tap a count, your count wins
   and the page shows both. If you are not sure, press **Not sure: unlabel**:
   that stretch is left unlabelled.

   **Undo** records the previous label again (after **Not sure**, the label
   from before it). It never deletes anything.
8. **Stop** when done. Short labelled stretches in many configurations
   (empty, 1, 2, 3+ people, seated and walking) are worth more than one
   long one.

Every label is stamped with the server PC's clock when it arrives, which
is the same clock as the CSI records. Labels tapped before **Start** are
held and written at the start.

## Where the data goes

Sessions are written outside the repo, in
`~/ESP32C5_CSI_logs/count_lab/YYYY-MM-DD_HHMMSS/` (`--root` changes this).
Each session folder holds:

| File | Contents |
|---|---|
| `meta.json` | board IP, start/stop time, host, notes, `firmware`: Step 11's detect line carries `"fw"` (app version and the first 4 bytes of the ELF SHA-256), copied here from the first JS11 detect line. It stays null until a detect line arrives (e.g. while the board calibrates). |
| `csi.bin` | records of `u32 record_len, f64 host_time, raw CS11/JS11 datagram` |
| `labels.jsonl` | one `{"t","count","walking","seats","event"[,"note"]}` per event |
| `layout.json` | the room drawing used |

Quick summary of a session:
`python3 tools/count_lab/csi_record.py <session folder>`

**Privacy:** the lab records radio measurements and what you tap: counts,
seat ids and free-text notes. There are no images and no audio, and no
names are needed. Do not type people's names into notes or seat names if
the data may be shared.

## Scoring a session for presence

`tools/session_score.py` scores the TESTING §4 presence marks (1a walking,
1c still, 1d empty) from a text log. `js11_to_log.py` turns a session
folder into such a log, so the board's serial port is never opened (on
Linux that resets the C5, TESTING G23):

    python3 tools/count_lab/js11_to_log.py ~/ESP32C5_CSI_logs/count_lab/<session> /path/session.log
    python3 tools/session_score.py /path/session.log --grace 30

- Each JS11 detect line becomes a `"%7.2f JSON {...}"` row, timed by the
  lab PC's receive clock (the labels' clock), in seconds from the session
  start.
- Each labelled stretch becomes a `# SEGMENT` pair: count 0 is `empty`;
  count 1 or more with walking 1 or more is `walk`; count 1 or more with
  walking 0 is `still`. A stretch with no label, with "Not sure" or with no
  count tapped is not scored. A seat-only change does not start a new
  segment.
- An overnight empty run: tap `0` when the room is left and **Stop** when
  someone comes back. Nothing checks that the room really was empty.
- The board re-sends its last JSON line every second when it makes no new
  one (for example when CSI stops). Repeats are dropped, and the log's
  header counts them. A board clock (`t_ms`) that goes backwards is
  counted as a possible restart, because JS11 carries no boot lines.
- JS11 rows arrive at about 1 Hz, against about 0.5 s on serial, so the
  smallest nonzero rate the scorer can show is coarser (TESTING §4).
- `--grace 30` leaves the first 30 s of each segment out, which is the
  transition exclusion in TESTING §4 Phase 5. The scorer's default is 10 s.
- Tested on synthetic sessions only (`TestJs11ToLog`, 2026-11-19); never
  on a real recording.

## Where does the board sense? (walk-test disturbance map)

One AP-to-board link has no range circle and gives no position: a person
changes the CSI most near the straight AP-board line (the Fresnel zones)
and less elsewhere, through reflections, walls included. How much depends
on the room, so it is measured:

1. **Layout tab:** set columns, rows and cell size so the grid covers this
   room and the neighbouring rooms; place the board and the AP; add a seat
   at every spot to test (name it, for example `R2 door`; no people's
   names). Save.
2. **Start recording.** Everyone else stays seated and still.
3. Every tap writes the page's whole state as one label, so keep this
   order. **Walker still:** Walking `0` for 30 s (seat taps are ignored
   while Walking is 0). **Change the spot only while Walking is 0:**
   untap the old spot, tap the new one, walk there, then Walking `1`
   while the walker makes the same movement at every spot (step in place,
   swing the arms) for 30-60 s, then Walking `0` again before they leave.
   Tap **only** the walker's spot, never the seated people's seats: a
   moving stretch with 0 or 2+ seats tapped is not used. Alternate still
   and moving; visit every spot 2-3 times in a different order (a spot
   with one visit gets `one visit only`). The walker cannot tap from a
   phone unless `lab_server.py` runs with `--bind 0.0.0.0` (no password),
   so a second person taps at the PC. Put "walk test" in the session
   note: its counts are not head counts, so **never give a walk-test
   session to `count_train.py`**.
4. Stop, then:

       python3 tools/count_lab/range_map.py ~/ESP32C5_CSI_logs/count_lab/<session> /path/map.html --json /path/map.json

**Two boards:** run one `lab_server.py` per board (its own `--board`,
`--http-port` and `--root`), start both recordings, and tap labels on
board 1's page only. Board 2's map uses board 1's labels and layout plus
its own cell:

    python3 tools/count_lab/range_map.py <board 2 session> /path/map_b2.html --labels-from <board 1 session> --board-at COL,ROW

**All boards on one page:** with one `lab_server.py` per board running,

    python3 tools/count_lab/range_dashboard.py --board "board 1=http://127.0.0.1:8811" --board "board 2=http://127.0.0.1:8812" [--map "board 1=/path/map1.json"]

and open http://localhost:8820/ (this PC only). A new board is one more
`--board`. Place the AP and each board with the buttons above the plan;
the grid and spots come from board 1's Layout tab (the AP and board 1 are
written into that layout, other boards into
`~/ESP32C5_CSI_logs/range_dashboard/config.json`). The dashed ellipses
are a model; line width is each board's live `dist` (lab_server's
`/api/state`, the last second of the AP's frames of one size) against its
own quiet level: which link is disturbed, not where, and not presence.
Measured dots appear per spot and board once `--map` files exist.

The page colours each spot by the share of its 1 s windows above the 95th
percentile of the still windows (display bands: `clear` >= 50 %, `weak`
>= 20 %, else `not distinguishable today`; 2+ visits needed), and draws the first Fresnel
zone of the AP-board path as a dashed model when the AP is placed. It is a
disturbance map for one placement on one day: not a detection range, not
an accuracy and not a position. Tested on synthetic sessions only
(`TestRangeMap`, and labels sent through `lab_server.py` from
`fake_board.py`, 2026-11-20).

## Testing without a board

    python3 tools/count_lab/fake_board.py --truth /tmp/truth.jsonl &
    python3 tools/count_lab/lab_server.py --board 127.0.0.1 --root /tmp/count_lab_test

`fake_board.py` follows a seeded schedule of (count, walking). Its
amplitude variance grows with the count, and walkers add a ~1 Hz swing.
`make_schedule()` / `truth_at()` give the truth, and `--truth` logs it in
unix time. The data is synthetic and says nothing about real CSI.

Add `?poll` to the page URL to poll `/api/state` once a second instead of
using Server-Sent Events. Headless browsers need this for screenshots.

## Security

- No password. The server listens on `127.0.0.1` unless you pass
  `--bind`. It refuses requests whose `Host` is not `localhost` or an IP
  address (DNS rebinding), requests whose `Origin` is another site, and
  POST/PUT without `Content-Type: application/json`.
- **The board's stream is open to its network (contract A).** Any host
  that reaches the board's udp/5011 takes the stream over with one HELLO
  (latest HELLO wins), and the board sends to the HELLO's source address,
  so a spoofed HELLO can aim ~800 B x 50-290 datagrams/s at a third party
  for 10 s. Two lab servers aimed at one board take turns every 2 s. With
  the extender on, HELLOs from the extender's own AP subnet are refused.
  Run the lab on a network you trust.

## Known limits

- The page's amplitude waterfall averages every AP frame, whatever its
  size: on 2026-11-20 about 15 % of the office AP's frames were 212 B
  (`bb_format` 5) next to the 490 B ones, so the waterfall partly shows
  the size mix, not movement. `/api/state` `dist` (since 2026-11-20)
  uses one frame size only.

- **One link, one number.** A single C5 link sees how much the channel is
  disturbed, not where people are. Seat labels are recorded for a future
  multi-node setup.
- **The clock is the server's.** If the page is slow to send a tap (for
  example on a phone on weak Wi-Fi), the label lands a moment late.
- **L-LTF with `first_word_invalid`:** a 106-byte L-LTF frame is decoded
  as 26 subcarriers even when `first_word_invalid` is set (the contract
  skips 4 bytes only for int8 shapes). Step 10's `csi_nsub` would skip
  them.
- **Dropped-packet estimate:** it comes from `seq` gaps, i.e. datagrams
  lost after they left the board. Frames the board dropped itself (queue
  full, rate cap, control frames) never get a `seq`; only the board's
  status line counts them. A jump of more than 5000, or the board clock
  going back, counts as a board restart, unless the next packet continues
  the old sequence (then it was one stray datagram, counted out of order).
- **Flag bit1** means the frame was *queued* to the board's detector; the
  detector may still discard it (a length other than its locked shape).
- **Stream holes:** `count_train.py` drops windows with a hole longer
  than `--max-gap` (default 1 s), e.g. a board outage, which would
  otherwise look like a quieter, emptier room.
