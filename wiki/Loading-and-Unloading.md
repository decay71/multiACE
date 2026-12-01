# Loading and unloading

This page covers the everyday handling of filament on the Dashboard: loading a head, unloading it, ejecting spools and saving your loadouts. The Dashboard looks a little different in multi and head mode, and the differences are explained as they come up.

![Dashboard in head mode](images/ui/dashboard-head.png)

## Reading the Dashboard

The MMUs appear as cards at the top, each with its four slots. A slot shows the material and colour it holds, and where that information came from: **RFID** from a tag, **SET** if you set it by hand, **SPOOL** if it is bound to a spool in your table. In multi mode every MMU is shown. In head mode each MMU sits above the head it feeds.

The four heads are at the bottom. Each head card shows what is loaded, which MMU and slot it came from, and the remaining weight of a bound spool.

If you have the paxx firmware, the **Display** button opens a floating mirror of the printer's own screen.

## Setting the filament of a slot

Click a slot to set or change its material, colour and vendor, or to bind a spool from your table. Spools with a tag fill this in themselves.

## Loading

**Load** on a slot sends that filament to its head. In multi mode, slot N always goes to head N. In head mode it goes to the head the MMU is wired to. **Load All** on an MMU card loads every filled slot of that MMU, one per head, in multi mode.

You rarely need to load before a print. The preflight loads exactly what the print needs when it starts, several heads at once where it can.

If a load doesn't reach the head, the head card shows **load FAILED**. Press the slot's **Load** button again. You don't need to unload first. multiACE+ already retries on its own before it gives up (`load_retry`, 3 by default). If loads keep failing, see [Troubleshooting](Troubleshooting.md#a-load-fails).

## Unloading

**Unload** on a head card forms a tip, pulls the filament back to its MMU and parks it. **Unload All** in the Toolheads bar unloads every head one after the other. You can cancel it after the current head.

After **Unload All**, filament types and colours that were set by hand on the printer display are cleared on purpose. Set them again after the next load.

## Reloading after a runout

When a spool runs out mid-print and nothing can take over automatically, the head card shows **Reload**. Put new filament into the slot, click **Reload**, then press Resume on the printer. To have multiACE+ refill from a matching spool on its own, switch on [Quad Replenish](Print-Safety-and-Recovery.md#quad-replenish).

## Taking a head away from the MMUs

Sometimes a head should be fed by hand or from its side feeder, for example for TPU. In head mode, set the head to **Feeder**. It then loads and unloads through its stock side feeder, and the MMU never touches it. In multi mode, tick **Manual**. That head then gets no MMU feed, retract, feed assist or tag reading, and you load it through the side feeder or by hand from the display.

Unload the head before you change either setting, and connect the tubes to match.

In head mode, the gear icon on a head card chooses which MMU feeds that head. If that MMU was wired to another head, the two heads swap MMUs.

## Ejecting spools

**Eject** winds a spool completely out of its MMU slot, so you can take it off. If a head was fed from that slot, it is unloaded first. **Eject all**, on the Toolheads bar or on an MMU card, does the same for every spool. Units that can move their lanes independently eject in parallel.

You can **lock** a slot against eject, for example for the support filament that always stays loaded. A locked slot is skipped by Eject all, and ejecting it on its own asks for confirmation first. The print optimiser leaves locked spools where they are and plans around them.

If a slot still reports filament after the eject, it shows *still reports filament after … mm*. Check the spool and pull the filament out by hand.

## Filament snapshots

A snapshot saves the current loadout, meaning which material and colour sits in which slot, under a name. Below the heads, pick **Select / New**, then **Save current…**, and give it a name. To restore it later, choose it and press **Apply**. Snapshots are useful when you switch between a few standard setups.

## From the console

All of this works from G-code too. Numbers count from 0 here.

```
ACE_LOAD_HEAD HEAD=0 [ACE=0] [SLOT=0]
ACE_UNLOAD_HEAD HEAD=0
ACE_UNLOAD_ALL_HEADS
ACE_EJECT ACE=0 SLOT=2
ACE_SET_EJECT_LOCK ACE=0 SLOT=0 LOCK=1
ACE_SET_HEAD_MANUAL HEAD=3 ENABLE=1
ACE_SET_HEAD_FEEDER HEAD=3 ENABLE=1
```

There are also ready-made Fluidd macros. See [G-code commands](G-code-Commands.md).
