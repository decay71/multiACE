# Print safety and recovery

multiACE+ is built so that a problem stops the print in a pause you can resume, instead of ruining it. This page covers the switches that control that behaviour and what to do when a pause happens. They are all in Config → Settings.

## What a pause looks like

When a load, an unload or a swap fails, or a lane stops feeding, the print pauses. The console and the web UI show a message that names the head, the MMU and the slot, and says what to do. The heads are parked and their temperatures remembered. Fix what the message describes, then press **Resume** on the printer or in [Print Hub → Control](Print-Hub.md#control). A swap that failed repeats itself on resume.

Every possible message, with its cause and fix, is listed in [Troubleshooting](Troubleshooting.md#the-print-paused-with-a-message).

Before a pause is raised, multiACE+ has usually already retried several times. A load retries if the filament doesn't reach the sensor (`load_retry`, 3 by default). After the load, the flow check retries (`extrusion_retry`, 7 by default). An unload retries if the head's sensor still reads filament (`unload_retry`, 3 by default). Many soft failures, such as a loose strand or a slipping gear, are cleared this way without you noticing. On a difficult spool or setup, raise these values. See the [Settings reference](Settings-Reference.md#load-and-unload).

## Quad Replenish

When a spool runs out mid-print, **Quad Replenish** reloads the head from another slot that holds the same declared material and colour, then continues the print. In head mode it uses the other slots of the head's own MMU. In multi mode it uses the same slot on another MMU.

Without it, a runout pauses the print and the head card shows **Reload**, see [Loading and unloading](Loading-and-Unloading.md#reloading-after-a-runout).

The sub-option **Switch heads first** changes the order in which the two strategies are tried:

- **Off** (the default): the head refills from its own MMU first. Each reload takes about 90 seconds.
- **On**: the printer's stock behaviour comes first. If another head already holds the same filament, the print switches to that head at once. That rewrites the tool mapping for the rest of the print, and it can't switch between heads with different nozzle sizes.

## Air-Print Detection

**Air-Print Detection** watches whether each lane really flows. After every load it compares the measurement with that lane's own baseline, per lane and per head. While printing, it watches the back-pressure. Two suspects on the same lane or the same head count, even with healthy readings in between, and five healthy readings in a row clear them. It only pauses, in a resumable state, on back-pressure: a measurement after a load, or sustained chewing while printing. That happens before the nozzle prints air or the extruder grinds the filament. The no-flow check only writes to the log.

Warnings are always written to the log. This switch only decides whether they also pause the print. It is off by default. In `ace.cfg` the switch is called `resistance_pause`.

## Confirm commands

With **Confirm commands** on, the web UI asks before every load, unload, load all and unload all. It doesn't affect G-code, the printer display or prints. Use it if the web UI runs on a shared screen.

## Remember last filament

**Remember last filament** keeps a slot's hand-set label and spool binding when the slot runs empty, so a refill of the same spool needs no new setup. Be careful: a *different* untagged spool put into that slot is taken for the old one. See [Spool management](Spool-Management.md#remembering-an-empty-slot).

## If USB or an MMU drops out

Short serial errors are retried, and the unit reconnects automatically. An MMU that stops answering only pauses the print when it is feeding a loaded head. The message tells you to check USB and power, or to power-cycle the unit, and you resume when it is back. Otherwise the unit reconnects in the background.

If the units drop out repeatedly, look at cables, the hub and power before anything else. See [Troubleshooting](Troubleshooting.md#usb-or-serial-errors).
