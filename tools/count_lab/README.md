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
| `live_view.sh` | `bash tools/count_lab/live_view.sh [start\|stop\|status]`: one `lab_server.py` per board in `~/.config/esp32c5_csi/boards`, the range page (8820) and the presence page (8830). The computer must be on the boards' network. Stop it before a calibration: the stream is extra traffic |
| `flog_export.py` | a Step 11 flash-log dump (`esptool read-flash 0x210000 0x5F0000`, CONFIG_CSI_FLASH_LOG, DECISIONS D-179) to a session folder: JS11 rebuilt exactly, sparse CS11 frames, `--empty-window` for ASSUMED empty labels; since D-184 also record types 7 (detect line with the re-anchor shadow), 8 (BASE: the calibration's numbers) and 9 (re-anchor events), see *Baseline and re-anchor shadow* below. Logs without them export byte for byte as before |
| `presence_dashboard.py` + `presence_dashboard.html` | one page for every board (`127.0.0.1:8830`): room verdict, per-board status, motion/deviation timelines, CSI waterfall, overnight shares from `flog_export.py` sessions incl. the D-180 shadow debounce table. Detector output, **not an accuracy** |
| `flog_fetch.py` | downloads a board's flash log over Wi-Fi (`--board-mac MAC OUT.bin`, then `flog_export.py`); needs a firmware built with `CSI_FLASH_LOG_DL_KEY` and the same key in `~/.config/esp32c5_csi/flog.key`, mode 600 (DECISIONS D-182). Not encrypted on the network; don't run it while a board calibrates |
| `board_ctl.py` | a board over Wi-Fi, no cable: `status`, `logs` (download + export + report), `calibrate --at HH:MM` (empty room; `--board NAME ... --nightly` = the board repeats it every day by itself, D-195 firmware), `upload FIRMWARE.bin`, `reboot`, `identify` (D-186 RGB LED); firmware built with `CSI_REMOTE_CTL` (DECISIONS D-183), same key file, boards listed in `~/.config/esp32c5_csi/boards`; since D-184 `status` adds one line with the baseline's M and D mean +/- std, its subcarrier count and the re-anchor shadow's L and S, and the flash ring holds about 14 h instead of 16.6 h (estimate): run `logs` within about 14 h of the night's start (*Baseline and re-anchor shadow* below) |
| `nightly_calibrate.sh` | nightly recalibration (D-194): run by the user's cron every hour at :17 (`17 * * * * /bin/bash .../tools/count_lab/nightly_calibrate.sh`); outside 03:00-06:59 tells every board in `detect` with nothing scheduled to calibrate at the next 04:00 (not after 06:00) via `board_ctl.py calibrate`; at 03:xx stops the live view if it runs; boards booting, calibrating, without a clock or unreachable are retried an hour later. Log `~/ESP32C5_CSI_logs_local/nightly_cal/log.txt`. Off: delete the cron line, then `board_ctl.py calibrate --cancel`. Books only while the laptop is on the office network; a board with D-195 firmware and `--nightly` needs no cron |
| `shadow_report.py` | per-N report from shadow-debounce logs (D-180): bit-0 self-check, blips in an assumed-empty window, onset delay and missed episodes outside it; says which nights it scored and when the newest is missing. Not an accuracy; since D-184 a *Re-anchor shadow* section when the log has one |
| `pir_view.html` | `/pir` on the presence dashboard (`http://localhost:8830/pir`): each board used like a PIR, MOTION while a detect line's motion peak (`m_max`) reached 5 sigma in the last 5 s, a 2-min strip of those readings, optional beep. Movement only; needs `lab_server.py` with `m_hist` (2026-12-07) |
| `field3d.html` | `/3d` on the range dashboard (`http://localhost:8820/3d`): the AP, the boards and each link's first Fresnel ellipsoid in 3D (positions from the 2D floor plan, heights assumed AP 2.4 m / boards 0.8 m), frames flowing AP -> board, zone fill and pulse from the live motion score vs the sensitivity slider (shared with `/pir`), a motion column per board, and a **motion cloud** (model estimate, on by default): per 0.25 m floor cell, fit = product over links of (u s + (1-u)(1-s)) with s = exp(-excess path / assumed width, slider 0.3-3 m) and u = the link's activation (log scale: half the sensitivity 0, the sensitivity 0.5, twice it 1); columns = activity x fit. Two links can only say near link 1 / near link 2 / both (at the AP) / neither; the peak is a best fit, not a measured position, not validated. Drag to rotate |
| `csi3d.html` | `/csi3d` on the range dashboard (`http://localhost:8820/csi3d?board=0`): the board's **measured CSI amplitude** in 3D, subcarriers across, time (last 20 s, 10 frames/s) in depth, amplitude as height, colour = distance from each subcarrier's own mean over the window; the firmware's motion score as a ribbon on the same time axis. Data: `lab_server.py` `/api/amp3d` (AP frames of the most common length, full resolution), passed through by `range_dashboard.py`. Raw input, gives no position |
| `field3d.html` signal field (D-193) | the default layer of `/3d`: per link the chance that a moving person at each 0.25 m cell and height changes it (bistatic radar reflection + first-Fresnel blocking, assumed person cross-section 0.5 m², smallest noticed ratio 0.15), drawn as soft splats brightened by the live motion; the one-mover fit only when exactly one link is busy ("one link", with its area in m² as the uncertainty); "several links" = not resolvable; "no live data" for stale boards. `/api/field?thr=&t=&static=1` (`central_map.field_static` / `field_live`). A model, not validated; the motion cloud above is kept, off by default |
| `central_map.py`, `central.html` | the **central system** (inside `range_dashboard.py`): every board's highest motion score and `present` per second, 24 h in memory and one JSONL per day (`--record-dir`, default `~/ESP32C5_CSI_logs_local/central/`); the 3D motion cloud for any second (`/api/cloud?t=&thr=&w=`: activation averaged over 6 s, best-fit peak with hysteresis on 0.5 / off 0.35, per-board state moving / still / empty), `/api/timeline`; page `http://localhost:8820/central` = 3D room + both boards' raw-wave surfaces + a 24 h timeline that replays any moment. Model estimate: the figure is a symbol, posture and position are not measured |
| `auto_learn.py` | learns without labels (D-188): per board the quiet hours (found in the data) and a sensitivity that keeps quiet-hour motion at or below 0.5 %, checked on the later half of the quiet seconds (held out); run by `range_dashboard.py` every 3 h (`/api/learned`, `learned.json`), or `python3 tools/count_lab/auto_learn.py`. Controls false alarms only; a still person is not learned |
| `/central` details line | per board: link length and first-Fresnel width (floor plan + assumed heights), RSSI → radio-distance range (ASSUMED 20 dBm AP, exponent 2-3), frames/s, dominant movement frequency (`/api/spectrum` `dom_hz`) → reflected-path speed f·λ; channel from the boards (`freq_from`) |
| `multiref.py` | second detector inside each `lab_server.py` (D-189), after Espressif's esp-radar: per 1 s a jitter (movement) and a wander (distance to the nearest of up to 10 empty-room references); learns the references and levels by itself at quiet times (motion below `auto_learn`'s sensitivity for 30 min, in its quiet hours once they rest on 3 nights; busy-room guard) or on "Train now" (`/central`); files `~/ESP32C5_CSI_logs_local/central/multiref_<board>.json`. Not validated |
| `room_editor.html` | `/room` on the range dashboard: the room size, walls and furniture, the router's and each board's position (x, z, height y) and angle (0° = +x, clockwise from above; origin = the plan's top-left corner), and candidate spots for a board; "Score candidate spots" calls `/api/placement` (D-190: share of drawn seats / free floor inside each link's zone, strict = 1st Fresnel zone, wide = 1 m; geometry only). Saved in the range dashboard's config (`room`); `/3d` and `/central` use it. Walls and furniture are drawn by the user: the boards do not sense them |
| `walk_test.py`, `walk_test.html` | `/walk` on the range dashboard (D-191): a guided ~4½-minute test, spoken cues; you stand still and walk in turns (3 × 15 s each) at each board, named by the identify flashes. The server owns the clock and scores your walking against your standing still at the same spot (per-block median/p90, P(walk second > still second), a suggested motion level, reaction and release times in whole seconds); saved to `~/ESP32C5_CSI_logs_local/walktest/`. One run = a contrast in that room, not an accuracy |
| `/api/spectrum` (`lab_server.py`) | amplitude spectrogram of the last 30 s per board: every AP frame of the main length resampled to 50 Hz, relative amplitude of the 16 most varying subcarriers, Hann STFT 64 / hop 16, mean power in dB; shown under each board on `/central` (0-12.5 Hz, fixed scale -18..+22 dB). Movement = power at 0.3-5 Hz |
| `ref_ld2410.py` | logs an HLK-LD2410C radar beside a board as a **reference** (read only, one JSON line per second, `~/ESP32C5_CSI_logs_local/ref_ld2410/ref_YYYY-MM-DD.jsonl`); refuses Espressif ports (DECISIONS D-185) |
| `ref_score.py` | a board's detect lines vs the reference, second by second: agreement, present-while-no-one, empty-while-someone (moving / still), 5-min windows, arrival delay, per hour; also the D-184 shadow bits. Agreement, not accuracy |
| `test_count_lab.py` | host tests: `python3 -m unittest tools/count_lab/test_count_lab.py -v` (93 on 2026-12-07, 89 on 2026-12-04); Step 11's C module: `bash step11_count_extender/test/run_tests.sh` |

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

## Baseline and re-anchor shadow (D-184, log only)

Built and host-tested 2026-12-07; **not run on a board yet**. Firmware built
with it reports the calibration it detects with, and runs a nightly
re-anchor of `motion_sd` beside the detector without changing `present`, the
LED or the stream (DECISIONS D-184).

- **Detect lines** gain `ra_L`, `ra_S` (the shadow's offset and scale; 0 and
  1 until an anchor is applied) and `ra` (bit 0: re-anchored motion or the
  live static branch, so it equals `present` while L = 0 and S = 1; bit 1:
  re-anchored motion only; bit 2: raw motion only, the control). Null when
  the firmware is built without `CSI_REANCHOR_SHADOW`. When L and S return
  to 0 and 1 the firmware copies the live state into bit 0's (and bit 2's
  into bit 1's), so the equality should hold on every such line (by
  design; checked by reading and building only, not run on a board).
- **`flog_export.py`** writes two extra JS11 line kinds that the board never
  streams: `"state":"base"` (after every calibration and every accepted
  stored baseline: `nsub`, `n_selected`, channel, `rate_hz`, `m_mean`,
  `m_std`, `d_mean`, `d_std`, and after a calibration the mean `rssi_cal` /
  `nf_cal` of phase B) and `"state":"ranch"` (every 30-min block, anchor,
  reset and restore). `presence_dashboard.py` skips them, `js11_to_log.py`
  passes them on as non-detect rows (the scorer only counts those). An older `flog_export.py` skips types 7-9 and so drops every
  detect line of a new log: export with this one.
- **`shadow_report.py`** shows, per assumed-empty / assumed-occupied window,
  the share of lines with `present` and with each `ra` bit, the self-check
  (bit 0 = `present` while L = 0, S = 1), the BASE records and the anchors.
  Shares of lines under an assumed occupancy, **not an accuracy**.
- **`board_ctl.py status`** prints `baseline M ... +/- ..., D ... +/- ...,
  N subcarriers; re-anchor shadow L ... S ... (log only; last anchor ...)`,
  or says that the firmware predates D-184 or has no baseline yet. The
  numbers are those of the board's last BASE record; during a calibration
  they are still the previous baseline's (`(the previous one: calibrating
  now)`).

The shadow anchors at most once per local night, after 3 h of quiet 30-min
blocks between 00:00 and 07:00 local time (`CSI_LOCAL_UTC_OFFSET_MIN`,
default 330). If the calibration no longer fits (|offset| > 1 or scale
outside 0.75-1.33) it sets L and S from that night; if it fits, it sets
L = 0 and S = 1 again (which also undoes an earlier night's L and S). It
needs the board's clock (SNTP). A person who stays still in the room
through those hours looks like an empty room to it.

- **Reboots:** the 3-hour run is kept in RAM only. A reboot inside
  00:00-07:00 (an upload, a brownout, a power blip) starts it again: a
  reboot at 02:30 gives the anchor at 05:30 at the earliest, a reboot after
  04:00 none that night (`test_reanchor.c`, `test_reboot_in_window`). Do
  not upload at night. L, S and the date used survive in NVS.
- **Reading the log:** type 7 detect records make the flash ring shorter,
  about 14 h at 2 lines/s instead of about 16.6 h (estimate, not measured;
  DECISIONS D-184 Limits). With this firmware run `board_ctl.py logs`
  within about 14 h of the start of the night you want (before about
  14:00 for a night from 00:00), and check the hours on the first dump.

## PIR view (live demonstration)

`bash tools/count_lab/live_view.sh start`, then open `http://localhost:8830/pir`
(office network). Each board is shown like a PIR sensor: **MOTION** while any
detect line of the last 5 s had a motion peak (`m_max`, the highest
`motion_sd` since the previous line) of 5 sigma or more, the firmware's own
motion trigger; **NO MOTION** otherwise; **NO DATA** when a board has sent
nothing for 5 s. `lab_server.py` keeps every detect line of the last 15 s
(`m_hist` in `/api/state`), so none is missed between the dashboard's 1 s polls.

Each board's tile also shows its live **Wi-Fi signal** (dBm): to tell the
boards apart without the LED, cover one board with your hand for 10 s,
three times; only a drop well beyond its own wobble (board 1 moved 5 dB
untouched on 2026-12-07) that repeats counts. Never unplug or move a board
to identify it. A **sensitivity slider** per board (3-60 sigma, kept in the
browser only, the board is not changed) sets the threshold: lower reaches
further and gives more false alarms. Walk away from a board and note where
MOTION stops: that is its reach at that setting (a walk-test map is in the
range view, `http://localhost:8820/`).

With the D-186 firmware the board's own RGB LED shows the same:
yellow blinking = calibrating, dim green = empty, red = motion, blue =
present without motion, magenta blinking = no CSI;
`python3 tools/count_lab/board_ctl.py identify` flashes board 1 white once,
then board 2 twice (`--together`, `--seconds N`, `--off`).

Like a PIR it ignores a person sitting still (the presence page's static
branch is not used). It is only as good as the board's calibration: a
calibration that no longer fits reads above 5 sigma all the time (board 2 on
2026-12-07 16:00, every reading). Not an accuracy.

## Reference sensor (D-185)

Every board number so far rests on "the office was empty from 00:00 to 08:00".
An HLK-LD2410C 24 GHz radar beside a board says, every second, whether it sees
someone, so the board can be compared with something other than a guess.

1. **Wire it** to a USB-to-TTL adapter (3.3 V logic): radar VCC to 5 V, GND to
   GND, radar TX to adapter RX, radar RX to adapter TX. The radar talks at
   256000 baud (vendor protocol v1.00, Table 7); check that your adapter
   supports that rate.
2. **Place it** next to board 1, facing the same part of the room, and note
   where (the `--note` text is stored in every file). The radar and its cable
   change what the board's Wi-Fi link sees: place it on a day, schedule a
   calibration for that night (`board_ctl.py calibrate --at 04:00`), and do
   not move it afterwards. Not during nights kept untouched for a drift test.
3. **Find its port** without opening anything: `python3 tools/count_lab/ref_ld2410.py --list`.
   The boards show as "ESPRESSIF BOARD - never use"; the tool refuses them.
4. **Log**: `python3 tools/count_lab/ref_ld2410.py --port /dev/ttyUSB0 --note "beside board 1, facing the desks"`.
   It prints a status line every minute; "no valid frame yet" means check
   TX/RX, 5 V and the baud rate. It only listens: the radar keeps its factory
   settings (6 m, 5 s hold). Keep the laptop awake: a gap is a gap, not "empty".
5. **Compare** after `board_ctl.py logs`:
   `python3 tools/count_lab/ref_score.py --ref ~/ESP32C5_CSI_logs_local/ref_ld2410 <export>/b1_session`
   (add `--from "2026-12-09 10:00" --to ...` for one stretch, `--json` to keep it).

What the comparison means: where the two agree, both are probably right;
where they disagree, look at that hour. "Board empty while the radar saw only
a still target" is the number to watch for a person sitting still. The radar
has its own misses and a different field of view, so none of this is an
accuracy.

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
