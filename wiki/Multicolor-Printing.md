# Multicolor printing

There are four ways to turn a slicer file into a print that uses more filaments than you have heads. The recommended way, the web preflight, needs nothing special in your slicer. The others save a step or suit special cases.

| Route | You do in the slicer | You do in multiACE+ | Best for |
|---|---|---|---|
| [Web preflight](#web-preflight-recommended) | slice normally, export G-code | upload, check, Print | most prints |
| [Orca profile](#orca-profile-with-virtual-tools) | use the multiACE+ printer profile | nothing | printing straight from Orca |
| [Orca plugin](#orca-plugin) | send from the plugin window | nothing | assigning spools inside Orca |
| [By hand](#by-hand) | insert a command at a layer | nothing | one or two accent colours |

## Web preflight (recommended)

1. Slice in Snapmaker Orca as usual, then **export** the G-code instead of sending it to the printer.

   ![Exporting the G-code from Snapmaker Orca](images/ui/slicer-export.png)

2. On the Dashboard, click **G-code** at the top right and choose the file.

   ![The G-code button in the top bar](images/ui/gcode-button.png)

3. The preflight opens. It matches every slicer colour to a loaded spool, plans each swap and shows a 3D preview.
4. Check the assignment, then click **Print**, or **Add to queue** to start it later.

The needed spools don't have to be loaded beforehand. The preflight loads them at print start, several heads at once where it can.

A file the preflight has already processed can be uploaded again (files from 1.99 on). The preflight turns it back into the slicer export and plans it fresh, for example after you changed the loaded spools. Older processed files are refused; upload the original slicer export instead.

### What the preflight shows

![The G-code preflight, with the loadout, the slicer colours and the plan options](images/ui/preflight.png)

The estimate shows the print time and number of swaps. It learns from the swaps your printer actually performs, so it gets more accurate over time. A swap timeline shows where in the print each swap happens. In the **Printer** section you assign materials, just as in the slicer.

Below that are the print options. These include **Bed mesh**, the timelapse camera, and **Skip bed leveling, flow calibration & timelapse** for quick test prints. You also choose what happens after the print: *Unload* unloads the heads and leaves the spools in the MMUs. *Eject* also winds every spool out, except slots locked against eject. Pressure advance can be set by hand, or [PA sync](Spool-Management.md#pressure-advance-per-spool) applies each spool's stored value.

**Enclosure fans** (new in 1.99) is a collapsible section below the print options. *Auto* keeps the enclosure mode from the slicer profile. *Off* keeps both enclosure fans off. *Custom* shows two sliders, exhaust and recirculation, and both fans run at that speed for the whole print. The fans turn off when the print ends. It needs an attached enclosure; without one the setting is skipped and the console says so. The choice is remembered on the printer, so the web preflight and the Orca plugin start from the same values.

### Optimize layout and loadout

**Optimize Layout & Loadout** suggests which spools to put where so the print needs fewer swaps and less time. Re-sort your spools to match the suggestion. Spools without RFID take the new colours when you press **Apply**. Locked slots stay where they are.

![A suggested loadout with its estimate and the slot assignment](images/ui/optimize.png)

With **max. copies per colour** set to 2 or more, a second spool of the same colour on another head can stand in and save swaps. **exact colour only** limits this to identical colours.

## Orca profile with virtual tools

This route skips the export and upload steps.

1. In Config → Settings → **Snapmaker Orca profile (virtual tools)**, press **Download profile**.
2. In Orca, import it via *File → Import → Import Configs*.
3. Slice with it and send the file straight to the printer.

In this profile, filaments 1 to 4 are the four heads, and every further filament is one MMU slot. Filament 5 is MMU 1 slot 1, filament 6 is MMU 1 slot 2, filament 9 is MMU 2 slot 1, and so on, up to filament 20. The printer loads each slot the first time it is used. If your spools sit in other slots, change the mapping in the table **Slicer filament → MMU / Slot** in the same section. **Back to the default slot** resets a row. You can't change the mapping during a print.

![The slicer filament to MMU slot table](images/ui/slot-mapping.png)

A file sliced with the *stock* profile and sent straight to the printer isn't enough with several MMUs or in head mode. multiACE+ can't tell which slot a head should use, and it tells you to send the file through the preflight.

## Orca plugin

The [multiACE+ plugin](https://cloud.orcaslicer.com/app/plugins/plugin-hub/3a9455df-8d2c-45a1-b95b-e3fa7e2d85f8) for OrcaSlicer runs the preflight inside Orca. It shows what is loaded on the printer and offers plans: as loaded, optimised, by layer or by colour. It previews the result in the colours of your real spools and warns when a spool would run short. Then it sends the file. The send window has the same print options as the web preflight, including the enclosure fans, and it can send to another U1. Install it from the Orca plugin hub, or with **Open plugin page** under Config → Settings → **OrcaSlicer plugin**. It needs multiACE+ 1.94 or newer; the enclosure fans need 1.99.

[FOrca Slicer](https://github.com/jiyang1018/FOrcaSlicer), a community fork of Orca, also works. Upload its files through the preflight, or send them directly.

## By hand

For one or two accent colours you don't need to slice again. Use your slicer's *Insert Custom G-code at Layer* feature and put a swap command at the layer where the colour should change:

```
ACE_SWAP_HEAD HEAD=<0..3> ACE=<0..3> [SLOT=<0..3>]
```

This swaps the filament in head `HEAD` to the given MMU (and slot), using the same load and unload logic as every other change. The numbers count from 0, so this example swaps head 1 to MMU 2 at layer 42:

```
; layer 42
ACE_SWAP_HEAD HEAD=0 ACE=1
```

## Purge

After every swap the head purges, to clean the old colour out of the nozzle. With **Per-pair purge** on, the preflight sizes each purge from your slicer's flushing volumes, so dark-to-light changes purge more than light-to-dark. The **Purge amount** slider scales every purge, from 25 % (faster, with some risk of colour carry-over) to 200 % (cleaner colours). 100 % is the standard amount. The slider applies at once, and also to the purge in the dock during [background swaps](Background-Swaps.md).

## How many swaps to expect

multiACE+ is not built for prints with hundreds of swaps. Each swap takes time and some filament. With well-tuned [tips](Tip-Forming-and-Temperatures.md), 100 to 200 swaps without trouble are realistic. See [Reliability and expectations](Reliability-and-Expectations.md).
