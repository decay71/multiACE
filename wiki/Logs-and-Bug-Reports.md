# Logs and bug reports

If [Troubleshooting](Troubleshooting.md) didn't solve it, a good bug report gets you help fastest. This page explains which build you run, which logs to send, and how to fill in the issue form.

Only the current release line is supported, installed with the SSH installer or from an official firmware image. If your multiACE+ came inside a third-party firmware image, report the problem to that image's maintainer instead. Fixes released here don't reach those builds.

## Which build you run

Every report needs the startup banner. Run this on the printer:

```sh
grep -h -m1 "\[multiACE\] Version" /home/lava/printer_data/logs/klippylogs/klippy.log /home/lava/printer_data/logs/klippy.log 2>/dev/null
```

It prints a line like `[multiACE] Version <number> build=a1b2c3d4 core=a1b2c3d file=…`. The `build=` part identifies the exact build. `ACEG__Status` shows the same information in the console.

## The logs

All logs are in `/home/lava/printer_data/logs/`. You can download them in Fluidd or Mainsail, or with `scp`.

| Log | What it holds | Send it for |
|---|---|---|
| `klippy.log` | Klipper's own log, with the multiACE+ banner and events | every report |
| `multiace_state.log` | every action multiACE+ took: toolchanges, loads, unloads, feed assist | every report |
| `multiace_usb.log` | USB connects, disconnects and scans | units missing or dropping out |
| `multiace_fa.log` | feed assist | feed-assist pauses |
| `multiace_wiggle.log` | load and flow retries | failed loads |
| `multiace_telemetry.log` | timing data | slow swaps, wrong estimates |
| `multiace_web.log` | the web UI's backend | web UI problems, preflight errors |
| `multiace_install.log`, `multiace_uninstall.log` | installer runs | install problems |
| `ace_mode_switch.log` | mode switches | a mode switch that went wrong |
| `multiace_postprocess.log` | the slicer post-processor | slicer files not processed |
| `multiace_prewarm.log` | the boot preload | slow startup |

For `klippy.log`, the part around the time of the problem is enough. On the printer:

```sh
tail -200 /home/lava/printer_data/logs/klippy.log
```

## Extra logging

Some problems only show with more detail switched on. Do this only when asked to, because the extra logs grow quickly.

- **Debug logs** in Config → Settings turns on the `state_debug`, `usb_debug` and `fa_debug` channels.
- `ACE_DEBUG ENABLE=1` switches on state, telemetry and retry logging from the console.
- `ACE_USB_DEBUG ENABLE=1` switches on USB logging.
- `[ace_bg_swap] debug: True` shows the arrival decisions of background swaps in the console.

Switch them off again afterwards.

## Filing the issue

Open a [bug report](https://github.com/decay71/multiACE/issues/new/choose) and fill in every field:

- How you installed: SSH installer, official firmware image, or a third-party image.
- The startup banner line from above.
- The mode: multi, head or normal.
- Which units you have, for example "2× ACE 2 Pro, 1× ACE Pro".
- What you triggered (button, macro or G-code), what happened instead of what you expected, and what was going on before (mid-print, during a load, after a restart).
- The exact time it happened, with your time zone, so it can be found in the logs.
- The logs from the table above.

It also helps to say whether your spools have RFID tags, and whether persistent updates are on (`ls /oem/.debug`).
