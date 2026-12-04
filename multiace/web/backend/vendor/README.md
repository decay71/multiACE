# Vendored tools

## ace2k_flash.pyz

The flasher of ace2k by tobecwb (<https://github.com/tobecwb/ace2k>), GPL-3.0
like multiACE. It flashes an ACE 2 Pro with an ace2k image or with the factory
image. The multiACE web backend runs it unchanged (`ace2k_flasher.py`); the
user guide is the project's `docs/flashing.md`.

| | |
|---|---|
| Version | ace2k v0.17.1 (finds a bootloader at 230400 or 1000000 baud) |
| Source | tag `v0.17.1`, commit `6bb56ec9b6fc537165dd638bb6ecc0463dd9e92c`, `firmware/tools/ace2k_flash` |
| sha256 | `9b194003afd1fb97a61719f13f4a545c93c8bcd03e5f6fabd80592cb05c1e466` (= the release's SHA256SUMS) |

The file is byte-reproducible. Rebuild it from a checkout of the tag:

```
python3 firmware/scripts/build_pyz.py firmware/tools/ace2k_flash ace2k_flash.pyz
```

When you replace it, update the version, commit and sha256 here and the
constants `FLASHER_VERSION` and `FLASHER_SHA256` in `ace2k_flasher.py`.
