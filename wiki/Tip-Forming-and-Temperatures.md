# Tip forming and temperatures

Before a filament is pulled out of a head, its end is shaped into a clean, thin tip, so that it slides back through the tube and the hub. A bad tip is the most common cause of failed swaps. Hairs, blobs and strings jam the next load. multiACE+ lets you set the tip-forming moves and the swap temperatures for each material.

## Where to edit

In the web UI, open Config → Settings → **Tip forming (per material)**. Set **Mode** to *custom* to use your own tables. *stock* uses the firmware's built-in pull. Each row is one table and has these fields:

- a material
- an optional vendor
- an optional device
- a **Stock** button, which inserts the firmware's stock pull as a starting point
- a wrench button, which opens a visual step builder

**Apply** takes effect immediately, without a restart. Tables are checked before they are saved, so a broken table can't stop Klipper.

You can also edit the `[ace_tipform]` section of `printer_data/config/extended/ace.cfg` by hand and restart Klipper. The web editor rewrites that section, so any comments you put inside it are lost.

## How a table looks

A table is one line: a key, a colon, then a comma-separated list of steps and parameters.

```ini
[ace_tipform]
mode: custom
pla:  unloadtemp:215, loadtemp:215
petg: unloadtemp:240, loadtemp:240
```

These two tables contain only parameters, so they keep the stock pull and only change the temperatures. That is the shipped default, and a good place to start.

### Steps

| Step | Meaning |
|---|---|
| `<mm>@<feedrate>` | extruder move, feedrate in mm/min. Positive pushes, negative retracts. |
| `pause:<ms>` | wait, after the moves before it have finished |
| `temp:<C>` | set the nozzle target, don't wait |
| `waittemp:<C>` | set and wait, up or down (100–350 °C) |
| `fan:<0-255>` | part fan. Skipped in background swaps. |

### Parameters

Parameters aren't steps. They set temperatures and priming for the whole swap.

| Parameter | Range | Meaning, and what applies without it |
|---|---|---|
| `unloadtemp:<C>` | 175–350 | temperature for the unload. Without it: the firmware's filament database (firmware 2.1+), else the load temperature. |
| `loadtemp:<C>` | 175–350 | temperature for the load. Without it: the database, else 250. |
| `bgtemp:<C>` | 175–350 | load temperature for [background swaps](Background-Swaps.md) only |
| `bgprimespeed:<mm/min>` | 60–1200 | background prime feedrate. Without it: 240 (4 mm/s). |
| `prime:<mm>[@<f>]` | 1–200 mm | hot purge before the tip is formed, default feedrate 300 |
| `primetemp:<C>` | | temperature for `prime` (needs `prime`) |

### Rules

A table must end net-retracted, meaning its moves have to add up to a negative number. A table with steps needs at least one move. Moves after a `waittemp` below 175 °C are rejected, because the extruder refuses to move cold filament. Each single move is capped at 200 mm, each feedrate at 6000 mm/min, and each pause at 60 s. If a tip is stuck, the retry still raises the temperature to the database load temperature.

## Which table is used

For a slot, multiACE+ looks for a table in this order:

1. `<vendor>_<material>` (for example `sunlu_pla`)
2. `<material>`
3. `soft` (only for materials the filament database marks as soft)
4. `default`
5. the stock pull

The material is the slot's declared type in lower case. The vendor prefix only applies when the slot carries that brand.

You can also limit a table to one driver by adding `@ace_v1`, `@ace_v2` or `@cfs` to the key. Such a table is tried first:

```ini
pla@cfs: unloadtemp:215, loadtemp:220
```

Feed assist is armed around pushes automatically on every unit that doesn't freewheel, which means the ACE 2 and units on ace2k, and a matching unwind runs with every retract of 3 mm or more. The CFS Nano freewheels, so it needs none.

## Starting points

The stock pull of firmware 1.5, written as a table:

```ini
default: 57@400, 3@1500, -27@2700, -5.5@40, -37.5@1500
soft:    5@600, -27@2700, -5.5@40, -37.5@1500
```

Firmware 1.6 and later use a different stock sequence. With `stock_pull_table` on, multiACE+ reads it at runtime from `CONTROL_RETRACT_ACTION`, so you don't need to copy it. From 1.99 on, the **Stock** button in the web editor inserts the installed firmware's sequence. Older versions insert the 1.5 sequence above.

A Prusa-style ramming sequence. It is a starting point, not a calibrated profile:

```ini
petg: 30@400, 0.7@1600, 0.7@2200, 0.7@2800, -27@2700, pause:200, 2@600, -2@600, 2@600, -2@600, -35@1500
```

The community "SkinnyDip" technique dips the hot tip back into the melt zone to strip off hairs. The dip depth depends on your hardware, so start around 25–30 mm:

```ini
pla: 30@400, 0.7@1600, 0.7@2400, -27@2700, fan:255, waittemp:180, 2@600, -2@600, 2@600, -2@600, 28@2000, pause:100, -28@2000, waittemp:220, fan:0, -35@1500
```

A hot purge before the tip, and separate background values:

```ini
petg: unloadtemp:235, loadtemp:240, prime:30, primetemp:250
petg: unloadtemp:240, loadtemp:240, bgtemp:250, bgprimespeed:360
```

## Tuning workflow

1. Set the mode to *custom* and add a table for one material.
2. Press **Apply**.
3. Load and unload a head with that material, for example with `ACE_UNLOAD_HEAD HEAD=0` from the console.
4. Check the console for `custom tip form (<material>, N tokens)`. If that line is missing, your table didn't run. Check the key and the lookup order.
5. Pull the tip out and look at it. Then change one thing at a time.

| What you see | Try |
|---|---|
| long hair on the tip | more cooling moves, or SkinnyDip |
| blob on the tip | more purge or `prime`, a faster pull |
| strings | a cooler toolchange, a lower `unloadtemp` |
| the next load jams | check that the table ends net-retracted, lower the temperatures |

A bad table costs a retry, not a print.

## Related settings

On the load side, `seat_overshoot_length` (*Seat press length*, 30 mm by default) gives the tip a short hot press into the extruder gears at the end of a load. `swap_default_temp` (250 °C) is the swap temperature used when neither the print nor the material gives one. If your heads have a filament cutter, `unload_cut_macro` and `unload_cut_heads` replace tip forming with a cut. See the [Settings reference](Settings-Reference.md#swap).
