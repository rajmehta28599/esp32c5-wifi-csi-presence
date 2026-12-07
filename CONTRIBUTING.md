# Contributing

Thank you. Start with [`docs/COMMUNITY.md`](docs/COMMUNITY.md): it lists the most
useful contributions (a measured run in your room comes first) and where to ask.

## Rules this repo keeps

- **Never invent a number.** Every claim in the docs cites a file and line, a doc
  section, or a dated measurement. Log every run in
  [`docs/TESTING.md`](docs/TESTING.md) §5 (the §5.2 table has four columns).
- **Never call anything validated** unless it was checked against a reference
  (a person writing down who is in the room, a chest strap, a radar).
- **One decision, one entry** in [`docs/DECISIONS.md`](docs/DECISIONS.md)
  (D-numbers): what, why, what was rejected.
- **Copies are deliberate.** Each step folder builds on its own; when you fix
  boilerplate, find its copies by function name
  ([`docs/ARCHITECTURE.md`](docs/ARCHITECTURE.md) §7.6).
- **No FPU on the C5:** float only, no per-sample `sinf`/`expf`, at most one FFT
  per packet.
- **JSON keys are append-only.**
- **No secrets:** never commit `sdkconfig`, keys, Wi-Fi names, router BSSIDs, or
  logs that contain them ([`SECURITY.md`](SECURITY.md)).

## Checks before a pull request

```bash
bash step10_recognise_count_vitals/test/run_tests.sh     # firmware host tests (gcc -Werror)
python3 -m unittest tools/count_lab/test_count_lab.py    # count_lab host tools
bash tools/linux_idf.sh build <step>                     # 0 warnings expected
```

The per-change checklist is [`docs/TESTING.md`](docs/TESTING.md) §2.0.

By contributing you agree that your contribution is licensed under the MIT
licence of this repository ([`LICENSE`](LICENSE)).
