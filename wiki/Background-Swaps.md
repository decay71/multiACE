# Background swaps

A normal swap happens in the head that is about to print, and the print waits for it. A background swap uses the time a head spends parked in its dock. While another head prints, the parked head unloads its old filament and loads the next one, so when it is picked up again it is ready to go. On prints with many swaps this saves a lot of time.

> [!NOTE]
> Background swaps are still experimental. Purge from the park position can build up and, if the wipers aren't kept clean, end up on the print. They need two hardware changes to the printer, which affect your warranty. Use them at your own risk.

## Where they work

Background swaps work in head mode with any ACE unit. In multi mode they only work between units on the [ace2k firmware](ACE-Firmware-Flashing.md), because only those can move a single lane while the others are in use.

## Hardware changes

Two changes make the dock usable for purging.

**A new waste bin.** The scraps from the dock have to land somewhere. This [printable waste bin](https://makerworld.com/en/models/3040955) collects them at the park position.

![The waste bin at the park position](images/hardware/bin.jpg)

**Four adapted nozzle wipers.** Each one combines parts of the original wiper with an extra cleaning pad from Snapmaker, using [these printed parts](https://makerworld.com/en/models/3084827). One left and three right wipers are replaced. The printed parts are marked.

![Original wiper parts and the extra cleaning pad](images/hardware/parts.jpg)

![An assembled adapted wiper](images/hardware/wiper.jpg)

This setup was refined by [docx-tech](https://github.com/docx-tech).

## Software settings

1. On the Dashboard, tick **BG** on every head card whose dock has the open bottom. This tells multiACE+ the tip-forming purge can fall through it.
2. In Config → Settings, pick the **Background swap mode**:
   - **Full** does the unload, load and prime in the background. It needs the open dock, because the prime runs through it.
   - **Transport** does the unload and feeds the new filament to the head's sensor. Gripping and priming happen when the head is picked up.
   - **Unload only** does only the unload in the background. The load happens when the head is picked up.

   Transport and Unload only don't need the open dock, but they still need something that catches the purge. The unload forms the tip in the dock (the forward pushes of the pull and the cold pull), so a small chute is enough, and a closed dock is not. Only Full adds the larger prime purge.

   You can't change the mode during a print. Run the preflight again after changing it.
3. If you like, switch on **Background load at print start**. Every second head then loads in the background while the head before it loads normally, which shortens the start of a print.

An arriving head waits in the dock until the grip is done, instead of crossing the bed half-loaded. It doesn't wait for the prime to finish. The rest of the prime is cut short at the pick and topped up at the chute. The wait also has a time limit.

## Keeping it clean

The **Purge amount** slider sets the purge in the dock as well as the purge at the chute, see [Multicolor printing](Multicolor-Printing.md#purge).

**Pickup-Cleaning (Open Dock)** adds a short nozzle wipe at the discard position after a pickup that had no swap and no purge. This catches ooze that collected while the head was parked. It costs one trip to the discard position per pickup, and it applies from the next preflighted print.

Each material can have its own background temperature and prime speed, using `bgtemp` and `bgprimespeed` in its tip-forming table. A parked head cools down passively, so a temperature drop there can take minutes. See [Tip forming and temperatures](Tip-Forming-and-Temperatures.md#parameters).

## When a background swap fails

Before a head that was swapped in the background prints, it is checked. If the nozzle shows no flow, or the head's sensor reads no filament, the print pauses before the head can print dry. You'll see one of the pause messages listed under [Troubleshooting](Troubleshooting.md#background-swaps). Fix the head, purge by hand if needed, and resume.
