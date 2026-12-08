# Settings reference

Every multiACE+ setting lives in `printer_data/config/extended/ace.cfg`. Most of them are also in the web UI under Config → Settings. The web UI writes the file for you, and so do the `ACE_SET_*` commands (add `PERSIST=0` to change a value only until the next restart). This page lists the options in the same groups and order as the file. The defaults are the values shipped in `ace.cfg`. A dash in the UI column means the option is only in the file.

The settings page has a **Form view** and a **Raw view**. In the raw view (the **Raw editor**) you edit the whole file as text. **Save** first shows a summary of your changes so you can review them.

## Drivers and ports

| UI label | Option | Default | What it does |
|---|---|---|---|
| Devices → Drivers | `enable_ace_v1` | true | ACE Pro driver |
| Devices → Drivers | `enable_ace_v2` | true | ACE 2 Pro driver |
| Devices → Drivers | `v2_chain` | false | ACE 2 daisy chain: several ACE 2 Pro units on one cable (from 1.99). Takes effect at the next firmware restart. |
| Devices → Drivers | `enable_cfs` | false | CFS Nano driver. With it on, leave `v2_extra_usb_ids` and `v2_probe_generic_usb` unset. |
| - | `cfs_usb_ids` | 1a86:7523 | USB ID of the CFS Nano's adapter |
| Devices → Drivers | `enable_ace2k` | false | ACE 2 Pro on ace2k firmware |
| - | `ace2k_ports` | | `/dev` paths of ace2k units, which no other driver opens |
| - | `v2_extra_usb_ids` | | extra USB IDs treated as an ACE 2 (RS485 adapters) |
| - | `v2_probe_generic_usb` | | probe generic RS485 adapters for an ACE 2 |
| - | `exclude_ports` | | `/dev` paths never opened |
| - | `startup_wait` | 20 | seconds to wait for units at startup (0 = don't wait) |

## Language and display

| UI label | Option | Default | What it does |
|---|---|---|---|
| language picker | `language` | en | en, de, zh or tr |
| Display index base | `display_index_base` | 1 | count MMUs, slots and heads from 1 or from 0 in the UI and messages. G-code always counts from 0. |
| - | `macro_layout_enabled` | true | group the macros in Fluidd and Mainsail. Set false to keep your own layout. |
| - | `inbox_max_mb` | 256 | size limit of the slicer upload inbox |

## Load and unload

| UI label | Option | Default | What it does |
|---|---|---|---|
| Feed speed (mm/s) | `feed_speed` | 80 | load speed (the ACE 2 takes at most 100) |
| Retract speed (mm/s) | `retract_speed` | 80 | unload speed |
| - | `unload_probe_speed` | 0 | speed of the first 150 mm of an unload, while the tip leaves the head (0 = `retract_speed`) |
| Load length (mm) | `load_length` | 2100 | fallback distance from MMU to head sensor, for routes that aren't [calibrated](Bowden-Calibration.md) |
| Retract length (mm) | `retract_length` | 1950 | how far a full unload pulls back |
| Seat press length (mm, 0 = off) | `seat_overshoot_length` | 30 | short hot press of the tip into the gears at the end of a load |
| - | `load_feed_temp_drop` | 50 | °C below the load temperature that the nozzle waits at while the MMU feeds |
| - | `unload_cut_macro` | | macro that cuts filament at the head (cutter mod), called instead of tip forming with `HEAD=n` |
| - | `unload_cut_heads` | all | heads with a cutter, for example `0,1` |
| Load retry count | `load_retry` | 3 | feed attempts until the head sensor triggers |
| - | `load_retry_retract` | 50 | mm pulled back between load attempts |
| Extrusion retry count | `extrusion_retry` | 7 | flow-check attempts after the load |
| - | `extrusion_retry_retract`, `_a` | 30, 50 | mm pulled back per flow retry (extruder only / with MMU push) |
| - | `wiggle_scheme` | EAEAEAE | E (extruder) or A (with MMU push) for each flow retry |
| Unload retry count | `unload_retry` | 3 | unload attempts before the print pauses |
| - | `eject_pull` | 50 | mm pulled past the point where an ejected slot reads empty |
| - | `v2_feed_check_check_length`, `_error_length` | 254, 254 | ACE 2 jam check in mm |

Lengths for single MMUs or slots go into `[ace N]` sections, which the Calibration tab writes. They are also editable under **Per-slot bowden overrides**.

## Swap

| UI label | Option | Default | What it does |
|---|---|---|---|
| - | `swap_default_temp` | 250 | swap temperature when neither the print nor the material gives one |
| Swap retract length (mm) | `swap_retract_length` | 900 | how far a swap pulls back (0 = `retract_length`). No upper limit since 1.99, so long routes can be calibrated. |
| Per-pair purge | `purge_matrix` | true | size each purge from the slicer's flush matrix |
| Purge amount | `swap_purge_scale` | 100 | % of the standard purge after every swap, at the chute and in the dock (25-200) |
| - | `swap_dwell_fan` | 0 | part fan while a head waits in the dock (1-255, 0 = off) |
| Pickup-Cleaning (Open Dock) | `pickup_cleaning` | false | nozzle wipe after a pickup without a swap |
| - | `stock_pull_table` | true | run the firmware's stock pull move by move, with the MMU coordinated |
| - | `lean_flush` | false | swap flush with `ACE_LEAN_FLUSH`: no cooldown, one brush pass |

Leave the ACE 2 feed-assist options `v2_print_assist_mode`, `v2_constant_assist_speed` and `v2_assist_confirm_time` at their defaults.

## Heads and slicer tools

| UI label | Option | Default | What it does |
|---|---|---|---|
| Manual box on the head card | `head_manual_0..3` | False | hand-fed head at boot (the web box wins) |
| Slicer filament → MMU / Slot | `tool_map` | | slicer tool to MMU slot, for example `5=1:0` (0-based) |

The mode itself is set in the web UI or with `SET_ACE_MODE`, and is stored in `ace_vars.cfg`.

## Preflight

| UI label | Option | Default | What it does |
|---|---|---|---|
| max. copies per colour | `preflight_max_copies` | 1 | spools per slicer colour (1-4). 2+ lets a second spool on another head save swaps. |
| exact colour only | `preflight_copies_strict` | false | copies only on an exact colour match |

## Spools

| UI label | Option | Default | What it does |
|---|---|---|---|
| Spool mode | `spool_mode` | local | local, spoolman or spoollink |
| - | `spool_db` | persistent/multiace_spools.json | the local spool table |
| Spoolman URL | `spoolman_url` | | address of your Spoolman. Once set, Spoolman leads. |
| Spoolman sync | `spoolman_auto_sync` | false | sync after every finished print |
| PA sync | `pa_sync` | true | store and apply pressure advance per spool |
| Remember last filament | `remember_filament` | false | an empty slot keeps its hand-set label and binding |
| Tag write | `tag_write_format` | openspool | openspool or anycubic |
| Anycubic: write card UID as SKU | `tag_write_uid_sku` | true | card UID as SKU instead of the spool's SKU |

## Drying

| UI label | Option | Default | What it does |
|---|---|---|---|
| - | `max_dryer_temperature` | 70 | upper limit for any drying temperature |
| Dryer temp default (°C) | `dryer_temp` | 55 | default temperature for manual drying |
| Dryer duration default (min) | `dryer_duration` | 240 | default duration for manual drying |
| dryer controls | `auto_dry` | false | humidity-controlled drying (per unit in the web) |
| dryer controls | `auto_dry_rh_start`, `auto_dry_rh_end` | 45, 35 | start above and stop below this % RH |
| dryer controls | `auto_dry_temp` | 50 | auto-dry temperature |
| dryer controls | `auto_dry_add_time` | 60 | minutes a follower keeps drying after its master |
| - | `auto_dry_while_printing` | false | allow auto-dry during a print |
| - | `dry_auto_roll` | false | ACE 2: turn empty lanes while drying |
| - | `dry_exhaust_delay` | 20 | seconds until the ACE 2 exhaust flap opens |

Per-MMU drying values are set under **Per-MMU overrides**.

![Per-MMU overrides for one MMU](images/ui/per-mmu-overrides.png)

## Print safety

| UI label | Option | Default | What it does |
|---|---|---|---|
| Air-Print Detection | `resistance_pause` | false | pause on sustained back-pressure (the extruder chewing on a lane). The no-flow check only writes to the log. |
| Quad Replenish | `quad_replenish` | false | on runout, reload from a matching slot |
| Switch heads first | `quad_first` | true | the inverse of the UI switch: true (switch off) refills from the head's own MMU first, false (switch on) lets stock switch heads first. See [Quad Replenish](Print-Safety-and-Recovery.md#quad-replenish). |
| Confirm commands | `confirm_commands` | false | web UI asks before load and unload |
| - | `trsync_timeout` | 0 | multi-MCU homing window in s. Set `0.250` against homing error 0003-0528. It has nothing to do with "Timer too close". |

## Debug

| UI label | Option | Default | What it does |
|---|---|---|---|
| Debug logs | `state_debug`, `usb_debug`, `fa_debug` | false | extra log channels. Switch them on only when asked to, see [Logs and bug reports](Logs-and-Bug-Reports.md). |
| - | `airlog` | false | coil flow sampler |
| - | `stall_watchdog` | false | reactor stall watchdog |

## Updates

These are read from `[ace]` but not listed in the shipped file:

| Option | Default | What it does |
|---|---|---|
| `update_prerelease` | false | also offer pre-releases in the update check |
| `update_repo` | decay71/multiACE | the GitHub repository updates come from |

## Other sections

**`[ace_tipform]`** holds the tip-forming tables, see [Tip forming and temperatures](Tip-Forming-and-Temperatures.md).

**`[ace_bg_swap]`** controls [background swaps](Background-Swaps.md). Most of it is set from the web UI.

| Option | Default | What it does |
|---|---|---|
| `heads` | empty | heads allowed to swap in the background (the BG boxes). Empty means no head swaps in the background. The `3` in `ace.cfg` is only the commented example. |
| `load_enabled` | True | True = Full, False = Unload only, `transport` = Transport |
| `initial_load` | True | load every second head in the background at print start |
| `pick_gate` | True | pause when there is no flow on arrival (False = log only) |
| `arrival_check` | False | flow check at the chute on every arrival |
| `arrival_wait` | True | wait for a running background operation before the toolchange |
| `pull_early_start` | 0 | start the cold pull this many degrees early (10 saves about 2.5 s per swap; not yet proven on hardware) |
| `pull_push` | 0 | length of the pull's opening push (0 = stock 57 mm) |
| `swap_queue` | False | queue a swap behind a running background operation |
| `debug` | False | show arrival decisions in the console |

**`[ace_macro_layout]`** sets how multiACE+ reaches Moonraker to group the Fluidd and Mainsail macros (`moonraker_url`, `request_timeout`, `watch_window`, `poll_interval`). The defaults are fine on a U1.

**`[ace N]`** holds the per-MMU and per-slot lengths written by the [Bowden calibration](Bowden-Calibration.md#how-this-relates-to-the-settings).
