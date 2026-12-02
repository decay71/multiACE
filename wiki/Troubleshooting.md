# Troubleshooting

This page is organised by what you see. Find your symptom, try the fix, and if it doesn't help, collect the logs described in [Logs and bug reports](Logs-and-Bug-Reports.md) and open an issue.

The messages quoted here are the ones the printer shows. They name MMUs, slots and heads counted from 1.

## Klipper won't start after installing

First check that `ace.cfg` is included in your printer config:

```sh
grep ace.cfg /home/lava/printer_data/config/printer.cfg
```

Then check that `printer_data/config/extended/multiace/ace_vars.cfg` exists. `printer_data/logs/multiace_install.log` shows what the installer did. If something is missing, run the uninstaller, then install again (see [Installation](Installation.md)).

If you installed a Snapmaker firmware update without uninstalling first, you are now running half stock and half multiACE+ files. Uninstall, then install again.

## An MMU is not detected

1. Open Config → Devices. Is the unit listed, and does it have a place? A unit without a place isn't used. See [Devices and drivers](Devices-and-Drivers.md).
2. Is the right driver switched on? CFS Nano and ace2k are off by default.
3. Is the unit on USB at all? Over SSH, run `ls /dev/serial/by-path/`. If nothing new shows up when you plug the unit in, check the cable. On a home-made cable, check the wiring against [Cables and wiring](Cables-and-Wiring.md).
4. A CFS Nano needs about 30 seconds after power-on before it answers. If it never shows up, swap the A and B wires.
5. A generic RS485 adapter needs the udev rule `/etc/udev/rules.d/99-multiace-rs485.rules`, or only root can open it. The installer adds it. Without the rule, the adapter appears but multiACE+ can't open it.
6. Power-cycle the unit.

If the console says the MMU *answers as … a bootloader*, the unit's firmware isn't running. That is usually the result of an interrupted flash. Flash it again from the Devices tab, see [ACE firmware flashing](ACE-Firmware-Flashing.md#if-a-unit-stays-in-its-bootloader). If that port isn't an MMU at all, list it under `exclude_ports`.

## A load fails

A failed load shows **load FAILED** on the head card. Press the slot's Load button again. You don't need to unload first. If loads fail over and over, go through this list:

- **The filament never reaches the head.** Check the spool. It mustn't be tangled, and cardboard spools are a common cause. Check the tube path, because a joint that isn't fully seated or a flexing splitter stops filament. Check that the route is [calibrated](Bowden-Calibration.md).
- **The MMU motor turns, but the filament doesn't move.** It slips at the MMU. Seat the spool properly, check the path into the MMU, and push the filament into the inlet by hand if needed.
- **The filament arrives, but the nozzle doesn't extrude.** The nozzle is probably clogged. Unloading and reloading won't fix that, so clear the clog.
- **The touchscreen refused the load.** The message says *the stock feed channel REFUSED the load*. That means automatic feeding (AutoLoad) is off on the touchscreen for that head's port. Switch it back on. multiACE+ needs it.

If the failures only happen on one spool or setup, raise `load_retry`, `extrusion_retry` and `unload_retry`. See [Print safety and recovery](Print-Safety-and-Recovery.md).

## The print paused with a message

Every pause can be resumed. Do what the message says, then press **Resume**. A swap that failed repeats itself on resume.

### Swap and load

| Message starts with | What happened | What to do |
|---|---|---|
| *No status from MMU … for Head …* | the MMU stopped answering | check its USB and power, then resume |
| *MMU … not connected* | the MMU the swap needs is gone | check USB and power, then resume |
| *Slot empty for Head …* | the slot the swap wants is empty | load filament into that slot, then resume |
| *Unload jam on Head …* | the old filament didn't come out | unload by hand, load the new slot, resume |
| *Head … is empty, but MMU…/Slot… did not pull the filament all the way back* | the strand is still in the tube or splitter | pull it back to the MMU, then resume |
| *… a piece broke off and sits at the head inlet* | the sensor still reads filament after the unload | push a short piece into the inlet and pull it out until the sensor clears, then resume |
| *Head … still holds filament, but MMU…/Slot… is empty* | the strand broke above the MMU | heat the head, open the Bowden coupling, pull the rest out by hand, then resume |
| *Head … holds filament of MMU…/Slot… staged at the sensor* | the wrong filament is waiting at the head | unload the head, then resume |
| *Load slip on Head …* | the load slipped | fix the cause, then resume |
| *Load failed … NO TRANSPORT* | the filament never reached the head | check the spool, tube and MMU path, then resume |
| *Load failed … NO FLOW* | the filament arrived but doesn't extrude | clear the nozzle clog, then resume |
| *Load failed … SLIP AT THE MMU* | the MMU motor turned but the filament didn't | seat the spool, push at the inlet, then resume |
| *Load failed … NO EXTRUSION* | it arrived but doesn't extrude | check the nozzle for a clog and the spool for a tangle, reload, then resume |
| *Load jam on Head …* / *Feed error on Head …* | the load or feed failed during the print | reload via the display or web, then resume |
| *Runout on Head …* | the spool is empty | reload filament, then resume. [Quad Replenish](Print-Safety-and-Recovery.md#quad-replenish) can do this automatically. |

A message that says *the filament end has left the MMU* is only a note, not a pause. The spool is empty or the strand broke. The rest of the filament in the tube is still printed, and the pause comes later as a runout at the head.

### Flow while printing

| Message starts with | What happened | What to do |
|---|---|---|
| *Sustained back-pressure on Head …* | the lane resists feeding (chewing or a clog building up) | check the spool, tube and nozzle, then resume |
| *Head … is printing against heavy resistance* | the filament is grinding instead of flowing | check the spool, tube and nozzle, then resume |
| *Feed-assist could not be armed* / *feed assist stopped* | the ACE can't push this lane (an ACE 2 can't freewheel) | fix the MMU (jam, busy, empty slot), then resume |
| *the buffer plunger of this lane stays at its full end* | the buffer plunger is stuck | make sure the plunger moves freely |

These pauses come from [Air-Print Detection](Print-Safety-and-Recovery.md#air-print-detection) and the feed-assist watch.

### Background swaps

| Message starts with | What happened | What to do |
|---|---|---|
| *Pick check on Head …: no filament flow detected after the background load* | the parked head didn't prime | check the head and nozzle, reload if needed, then resume |
| *Head …: the background load could not be verified* | no flow even after re-gripping | check the nozzle and filament, purge by hand, then resume |
| *Head …: marked loaded by the background swap but the toolhead sensor reads NO filament* | the load was lost on the way | load the head by hand, then resume |
| *Head … is printing, but its filament … is only staged* | the head is about to print with filament that is only fed to the sensor | unload the head, load the expected slot, then resume |

See [Background swaps](Background-Swaps.md).

### Communication

| Message starts with | What happened | What to do |
|---|---|---|
| *MMU … comms lost* | the USB link dropped | check USB and power, then resume |
| *MMU … is not responding (stuck in status=…)* | the unit hangs | power-cycle the MMU, wait for it to reconnect, then resume |
| *MMU … unresponsive - reconnect failed* | the reconnect failed | check USB and power, power-cycle, then resume |

## The print says it needs the preflight

The message is *this print was sent straight from the slicer, without multiACE loads*. With several MMUs or in head mode, a file sliced with the stock profile doesn't say which slot each head should use. Send it through the [web preflight](Multicolor-Printing.md#web-preflight-recommended), or slice with the multiACE+ Orca profile.

## USB or serial errors

Short serial errors in the console are normal. multiACE+ retries and reconnects on its own. If they keep coming, or you see *USB unstable, expected … MMUs, found …* or *CASCADE detected*, the cause is almost always physical: a cable, the hub or power. Try a powered hub, shorter cables, and on home-made cables twisted data wires. `ACE_USB_STATS` shows connection counts, and `multiace_usb.log` records every connect and disconnect.

## Homing error 0003-0528

Homing error 0003-0528 comes from timing between the printer's controllers, and it is more likely on a busy system. Set `trsync_timeout: 0.250` under `[ace]` and restart Klipper. That setting only covers this homing error. "Timer too close" is a different problem. multiACE+ also preloads Klipper into memory at boot to avoid this (`S59multiace-prewarm`). To switch that off, create the file `printer_data/config/extended/multiace/prewarm.disabled`.

## Old code still runs after an update

New code needs a Klipper service restart or a reboot. A firmware restart from Fluidd doesn't load it. The startup line in the console (`[multiACE] … build=…`) shows which build is running. If the update vanished after a reboot, persistent updates weren't enabled, see [Installation](Installation.md#updating).

## A mode switch is refused

`SET_ACE_MODE` says *Cannot switch mode! Filament still loaded in: …*. Unload those heads first. Switching between multi and head takes effect at once. Only a switch to or from normal needs a printer reboot, because the stock files are swapped. The web UI says so.

## The display shows the wrong filament

Run the [clean reset](#reset-to-a-clean-state) below. After **Unload All**, filament info set by hand on the display is cleared on purpose, so set it again after loading.

## Don't switch off automatic loading on the display

multiACE+ uses the touchscreen's automatic loading. With it off, loads are refused (see [A load fails](#a-load-fails)).

## Reset to a clean state

If things get out of step, for example a wrong filament is shown or the behaviour seems strange, reset everything:

1. Unload all heads from the display. Make sure no filament is stuck in any head.
2. In the console, run `ACE_CLEAR_HEADS`.
3. Power-cycle the printer, a full off and on, not just a Klipper restart.
4. After the reboot, load again from the web UI.

Do the same after a fresh install if a head still held filament from before.
