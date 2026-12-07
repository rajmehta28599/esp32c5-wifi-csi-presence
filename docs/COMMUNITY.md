# Open source, community and the path forward

This project is MIT-licensed ([`LICENSE`](../LICENSE)). It is a tutorial and a
working lab, not a finished product: **no accuracy has been measured yet** (the
record of what is verified is [`TESTING.md`](TESTING.md) §5). This page says
where to get help, which open-source work to learn from, how to contribute, and
the complete path from a first board to a measured detector.

Written 2026-12-07. Every project link below is already cited, with what was
checked, in [`REFERENCES.md`](REFERENCES.md) or [`COMPARISON.md`](COMPARISON.md);
read those sections before relying on a claim. Espressif's forum (`esp32.com`)
is the one address not cited elsewhere in this repo.

---

## 1. Where to get help

| Question about | Ask here | Before asking |
|---|---|---|
| This repo (a step does not build, a tool fails, a doc is wrong) | this repo's GitHub Issues | say which step, OS, ESP-IDF version (`idf.py --version`), board module, and paste the log |
| ESP-IDF, the Wi-Fi driver, the CSI API | Espressif's ESP-IDF GitHub Issues (`github.com/espressif/esp-idf/issues`), Espressif's forum (`esp32.com`) | search first: a C5 CSI issue on ESP-IDF ([`REFERENCES.md`](REFERENCES.md) §1.3) and one on esp-csi (§2.5) are already known |
| Espressif's sensing examples (`esp-radar`, `esp_wifi_sensing`) | <https://github.com/espressif/esp-csi> Issues | note that `esp_radar_motion_dec` ships as a prebuilt binary ([`DECISIONS.md`](DECISIONS.md) D-189) |
| ESPectre (the most complete third-party C5 motion detector) | <https://github.com/francescopace/espectre> Issues | it is HT20-only on 2.4 GHz ([`COMPARISON.md`](COMPARISON.md) §8) |
| Home Assistant integration | the Home Assistant community threads in [`REFERENCES.md`](REFERENCES.md) §5 | |

**Never paste** `sdkconfig` (it holds your Wi-Fi name and password), a key file,
your router's name or BSSID, or a log line that shows them. See
[`../SECURITY.md`](../SECURITY.md).

---

## 2. Open-source work to learn from

What each one gives this project. Claims are the projects' own; none was re-run
here unless [`TESTING.md`](TESTING.md) says so.

| Project | Learn from it | Where it is discussed |
|---|---|---|
| Espressif `esp-csi` (<https://github.com/espressif/esp-csi>) | the vendor's CSI receive examples and the `esp-radar` structure (several empty-room references, wander/jitter) that `tools/count_lab/multiref.py` follows | [`REFERENCES.md`](REFERENCES.md) §2.2-2.4 |
| `espressif/esp_wifi_sensing`, `espressif/esp-radar` (Espressif component registry) | a C5-capable presence pipeline to compare against; Step 09 runs it as a benchmark | [`REFERENCES.md`](REFERENCES.md) §2.1-2.2 |
| ESPectre (<https://github.com/francescopace/espectre>, GPL-3.0) | motion features, Home Assistant packaging, how a project publishes its test files | [`REFERENCES.md`](REFERENCES.md) §2.6, [`COMPARISON.md`](COMPARISON.md) §8 |
| `PeterkoCZ91/esphome-wifi-csi` (<https://github.com/PeterkoCZ91/esphome-wifi-csi>) | an ESPectre fork with C5 hardware | [`REFERENCES.md`](REFERENCES.md) §2.7 |
| `esp-csi-rs` (<https://github.com/csi-rs/esp-csi-rs>) | independently measured C5 CSI rates and lengths, in Rust | [`REFERENCES.md`](REFERENCES.md) §1.2 |
| WaveSight (<https://github.com/ErfanDL/WaveSight>) | a jitter metric and a live web dashboard (no C5; no licence stated, so read, do not copy) | [`REFERENCES.md`](REFERENCES.md) §5 |
| RuView (<https://github.com/ruvnet/RuView>, MIT) | an example of claims without published validation: what this repo avoids | [`REFERENCES.md`](REFERENCES.md) §5, [`COMPARISON.md`](COMPARISON.md) |

Licences matter when you reuse code: MIT and Apache-2.0 code can be copied with
its notice; GPL-3.0 code (ESPectre) would make the copied part GPL; code with no
licence (WaveSight) may be read but not copied.

**Research and standards** (the ideas, not code): the single-link papers this
project implements, the counting and vital-sign ceilings, IEEE 802.11bf (the
Wi-Fi sensing standard) and public datasets are in [`REFERENCES.md`](REFERENCES.md)
§3 and §4. Prior art and products are compared in [`COMPARISON.md`](COMPARISON.md)
and [`MARKET_COMPARISON.md`](MARKET_COMPARISON.md).

---

## 3. How to contribute (most useful first)

1. **A measured run in your room.** Run Step 08 or Step 11, calibrate with the
   room empty, then the walk test (`tools/count_lab`, page `/walk`) and a
   labelled session (`lab.html`). Share the result numbers, the board module,
   the router's band and channel, and the room size, **not** the raw logs if
   they could identify a place or a person. One room is one data point; ten
   rooms start to say something.
2. **Reproduce a number** from [`TESTING.md`](TESTING.md) §5 on another board and
   say whether you got the same.
3. **Fix a doc that lags the code** ([`DECISIONS.md`](DECISIONS.md) Appendix A
   lists the known ones).
4. **Code:** read [`ARCHITECTURE.md`](ARCHITECTURE.md) §7 ("How to change X
   safely") and [`../CONTRIBUTING.md`](../CONTRIBUTING.md) first.

---

## 4. The complete path

Where the project stands (2026-12-07) and what each next level needs. A level
is done only when its check is logged in [`TESTING.md`](TESTING.md) §5.

| Level | Goal | How | Status |
|---|---|---|---|
| 0 | A board runs and sees CSI | Steps 01-04 | done on silicon (TESTING §5.1) |
| 1 | Presence on one board, chip-only | Step 08: calibrate in an **empty** room, then detect | runs on two boards; calibrations drift over days ([`DECISIONS.md`](DECISIONS.md) D-184) |
| 2 | Know what the board sees | flash log, Wi-Fi control, live views, walk test (`tools/count_lab`) | built; walk test not yet run with a person |
| 3 | A first accuracy | a labelled session with someone writing down who is in the room, scored with `tools/session_score.py` | **not done: no accuracy exists yet** |
| 4 | Stable over weeks | nightly re-anchor (D-184, logging only today), learned quiet hours and sensitivity (D-188) | under test |
| 5 | Better signal | a second board as a fixed transmitter, or more links ([`README.md`](../README.md) "Where to go next") | not started |
| 6 | Counting | Step 11 count lab: labelled counts, then `count_train.py`; published counting results used four crossing links ([`REFERENCES.md`](REFERENCES.md) §3.4) | tools built, no labelled data |
| 7 | Experimental extras | gait, breathing, heart rate (Step 10) | built, **never validated** |

**What would make it better, in order:** an empty-room calibration that holds;
one labelled session; the walk test in a quiet room; then more links. More
visualisation does not add accuracy: only measured, labelled data does.

---

## 5. Privacy

Wi-Fi sensing sees people who did not agree to be measured. Tell the people in
the room, keep recordings on your own machine, do not publish raw CSI from a
shared space, and do not capture other people's phone traffic: that needs their
consent and, in an office, the IT department's.
