# Security and secrets

## What must never be in this repo

| Secret | Where it lives instead |
|---|---|
| Wi-Fi name and password (`CONFIG_CSI_WIFI_SSID`, `CONFIG_CSI_WIFI_PASSWORD`) | `sdkconfig`, git-ignored; builds on Linux keep it under `~/esp-build*/` |
| Router BSSID pins | the same `sdkconfig` |
| The Step 11 flash-log / board-control key | `~/.config/esp32c5_csi/flog.key` and the build-dir `sdkconfig` (both outside the checkout) |
| Board names and addresses for `board_ctl.py` | `~/.config/esp32c5_csi/boards` |
| Recordings (raw CSI, session folders, flash-log exports) | outside the repo (e.g. `~/ESP32C5_CSI_logs_local/`) |

`.gitignore` also blocks `*.key`, `*.pem` and `.env` files as a second guard.
`sdkconfig.defaults` is tracked and carries no credentials.

Before you push, search the files you add for your Wi-Fi name, your router's
name and your user folder. If a secret was pushed, change it (new Wi-Fi
password; for the key, a new key built into new firmware for every board):
deleting it from the repo does not remove it from the history or from copies
already made.

## Reporting a vulnerability

The Step 11 firmware accepts control commands and firmware uploads over the
local network, authenticated with the shared key above (HMAC-SHA256
challenge-response; DECISIONS D-182, D-183). If you find a way around that, or
any other security problem, open an issue that says only "security report,
please contact me" (no details) and wait for a private channel.
