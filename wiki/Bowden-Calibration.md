# Bowden calibration

The Calibration tab measures the tube path from each MMU slot to its head, and saves the lengths multiACE+ needs for loading, unloading and swaps. After calibration you never have to measure a tube or guess a `load_length`. Run it once after setting up the hardware, and again whenever you change a tube, a splitter or a head.

The calibration was built by [physicsG](https://github.com/physicsG).

## The terms

**Park position** is where the MMU holds the filament after pulling it in. All distances are measured from there.

**Hub** is the junction where the slot tubes join into one tube to the head, which in practice is your splitter or combiner.

**Toolhead distance** is the length from the park position to the head's filament sensor. It is also how far a full unload pulls back.

**Hub clearance** is how far a swap pulls back so that the tip is clear of the hub. That lets another slot feed through the hub.

**Margin** is a small extra length added when the values are saved.

## Before you start

The printer must be idle and nothing else may be moving filament. Nothing is heated during calibration. The head you measure must be unloaded, with its sensor clear. The slot you measure through must hold filament at its park position. If you're not sure it does, pull the filament out of the MMU inlet a little, push it back in, and wait until the MMU draws it in.

## Step 1: Setup

Choose the MMU, the slot to measure through and the toolhead it feeds. Each slot shows its state: *not calibrated*, *own values* or *uses the MMU values*.

![Calibration, step 1: choosing the route](images/ui/calibration-setup.png)

## Step 2: Calibrate

**Measure this route** runs three stages:

1. **Feed to toolhead.** The filament is fed cold until the head's sensor triggers.
2. **Clear the hub.** You pull the filament back in small steps, using the marker or the mm buttons, until the tip is out of the hub on the MMU side. Then press **Mark here and go to park**.
3. **Return to park.** This runs automatically.

The tip position comes from the unit's encoder or measuring wheel. A unit without one shows a time-based estimate.

![Calibration, step 2: pulling the filament back until the tip is clear of the hub](images/ui/calibration-calibrate.png)

## Step 3: Results

The Results panel shows the measured toolhead distance, hub clearance and margin next to the values currently saved. Under **Save for**, choose **Only Slot n** or **All slots of MMU n**. The second choice usually makes sense, because all slots share the tube from the hub to the head. **Save to config** writes the values into an `[ace N]` section of `ace.cfg` and keeps a backup of the old config.

![Calibration, results: measured values, margins and what will be saved](images/ui/calibration-results.png)

## Step 4: Verify

**Verify** feeds once to the sensor and pulls back once by the hub clearance. Then it stops so you can look at the tip. If the tip is clear of the hub, the filament returns to park. If it isn't, pull back further. Each extra step is added to the hub clearance.

If a route was calibrated before, run **Verify** first. Only measure again if a tube, the hub or the head has changed.

## If a run is stopped

If a calibration run is interrupted, the tab offers three ways out. **Carry on** continues the run. **Return filament to the MMU** pulls the filament back to park. Choose **I pulled it out by hand** if you already removed it yourself. Make sure the filament is back at park before you load anything else.

## Clearing saved values

You can remove a slot's own values or the shared values of an MMU. Before it clears anything, the tab shows which slots will fall back to the MMU value or to the global default, and so become *not calibrated*. The change takes effect at the next printer restart. **Undo** brings the old values back.

## How this relates to the settings

The global settings **Load length** (`load_length`), **Retract length** (`retract_length`) and **Swap retract length** (`swap_retract_length`) are only the fallback for routes that haven't been calibrated. A calibration saves three values: `load_length`, `retract_length` (the toolhead distance) and `swap_retract_length` (the hub clearance). They are stored per MMU or per slot as `<key>_<slot>` in `[ace N]` sections, and all three take precedence over the global ones. N and the slot count from 0 here:

```ini
[ace 0]
load_length: 2100
retract_length: 2050
swap_retract_length: 900
load_length_2: 2200   # MMU 1, slot 3
retract_length_2: 2150
swap_retract_length_2: 950
```

You can also edit these under Config → Settings → **Per-slot bowden overrides**.

![Per-MMU overrides, with the per-slot bowden overrides folded open](images/ui/per-mmu-overrides.png)
