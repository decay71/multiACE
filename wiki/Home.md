# multiACE+ wiki

multiACE+ lets a Snapmaker U1 use up to four external filament changers at once: Anycubic ACE Pro, ACE 2 Pro and Creality CFS Nano, mixed however you like. Your four toolheads get up to sixteen filaments to choose from. The printer can swap colours in the middle of a print, refill an empty spool from another slot, and keep track of your spools. A web UI at `http://<printer-ip>/multiace/` shows all of it.

This wiki covers the current release. It is a step-by-step companion to the [official guide](https://postapocalyptic-diy.com/multiace/) and the [README](https://github.com/decay71/multiACE#readme), and it covers the same ground in the order you'll need it.

## Where to start

**New to multiACE+?** Read the [Quickstart](Quickstart.md). It takes you from a box of parts to your first multicolour print in about ten steps, and every step links to the page with the detail. If words like *head mode*, *slot* or *park position* are new to you, read [Concepts](Concepts.md) first. It takes five minutes.

**Already printing and want to use a feature?** The sidebar lists one page per feature. The pages you'll probably use most are [Multicolor printing](Multicolor-Printing.md), [Loading and unloading](Loading-and-Unloading.md), [Spool management](Spool-Management.md) and the [Print Hub](Print-Hub.md).

**Something went wrong?** Go to [Troubleshooting](Troubleshooting.md). It is organised by what you see, including every pause message the printer can show. If that doesn't solve it, [Logs and bug reports](Logs-and-Bug-Reports.md) explains what to send.

## What you need

You need a Snapmaker U1 on stock firmware 1.4 to 2.1 or on the paxx Extended Firmware, plus one to four supported filament changers. Each changer needs a USB connection and PTFE tubes to the printer. [Hardware requirements](Hardware-Requirements.md) has the full list.

> [!WARNING]
> multiACE+ is a community project. It replaces stock Klipper files on your printer and needs root access, which may affect your warranty. Snapmaker, Anycubic and Creality do not support it. It comes with no warranty (GPL-3.0). A failed swap normally ends in a pause you can resume, but you use it at your own risk.

## About this wiki

The pages live in the [`wiki/` folder](https://github.com/decay71/multiACE/tree/main/wiki) of the repository, and every change merged into `main` is published here. To fix a mistake, open a pull request against `main`. Edits made directly in the Wiki tab are overwritten by the next publish.
