# Quickstart

This page gets you from unboxed hardware to a first multicolour print. Each step is short and links to the page with the detail, so skip ahead wherever you are already set up. Plan for about an hour, plus whatever time cable building takes.

If the words *multi mode*, *head mode* or *park position* mean nothing to you yet, read [Concepts](Concepts.md) first.

## 1. Check that you have everything

You need a Snapmaker U1 on stock firmware 1.4 to 2.1 or on the paxx Extended Firmware, and one to four MMUs: ACE Pro, ACE 2 Pro or CFS Nano. An ACE 2 Pro must run firmware 1.1.31 or newer. If yours doesn't, [flash it](ACE-Firmware-Flashing.md) once multiACE+ is running. For multi mode you also need one splitter per head. The full list is in [Hardware requirements](Hardware-Requirements.md).

## 2. Connect the MMUs over USB

Each MMU talks to the printer over USB, but not with a standard USB cable. ACE units use a small adapter cable, which you can buy ready-made or build. A CFS Nano needs an RS485 adapter and its own 24 V supply. Follow [Cables and wiring](Cables-and-Wiring.md) for your unit. Don't connect the power line of the USB side.

## 3. Route the PTFE tubes

Decide between multi mode and head mode, then route the tubes as shown in [Bowden and splitters](Bowden-and-Splitters.md). Push every tube fully into its fitting and lock the collets. A tube sitting one or two millimetres short causes failed loads that are hard to trace.

## 4. Install multiACE+

There are two ways to install. The simplest is to flash a U1 firmware image that already contains multiACE+ from a USB stick, with no terminal needed. The other is to copy the files over SSH and run the installer. Both are described step by step in [Installation](Installation.md). Before you start, unload any filament that is still in the heads.

## 5. Open the web UI

In a browser, go to `http://<printer-ip>/multiace/`. You should see the Dashboard with your MMUs as cards and the four heads underneath. The [Web UI tour](Web-UI-Tour.md) explains what everything is.

## 6. Give each unit its place

Open Config → **Devices**. Every unit the printer found is listed there. Give each one a place (MMU 1 to MMU 4) and, if you like, a name. **Locate** makes a unit blink so you can tell which is which. Press **Restart Firmware** when the button appears. Details are in [Devices and drivers](Devices-and-Drivers.md).

## 7. Choose the mode

Open Config → **Settings** and pick *multi* or *head* under **Mode**, whichever matches the tubes you routed in step 3. In head mode, the gear icon on each head card chooses which MMU feeds that head.

## 8. Calibrate the Bowden paths

Open Config → **Calibration** and measure each route once. The printer feeds the filament cold to the head and you mark where the tip clears the hub. The printer then knows the exact tube lengths, and you never have to measure them. Follow [Bowden calibration](Bowden-Calibration.md).

## 9. Put in your spools

Insert spools into the MMU slots. Spools with an RFID tag identify themselves. For the others, click the slot on the dashboard and pick material and colour. Press **Load** on a slot to test it: the filament should travel to the head and the head card should show it as loaded. Then unload it again. See [Loading and unloading](Loading-and-Unloading.md).

## 10. Print in colour

Slice your model in Snapmaker Orca as usual and **export** the G-code instead of printing it. On the Dashboard, click **G-code** at the top right and choose the file. The preflight matches the slicer colours to your spools, plans the swaps and shows an estimate. Click **Print**. [Multicolor printing](Multicolor-Printing.md) covers the options, plus two ways to skip the export step: the Orca profile and the Orca plugin.

## Next steps

Once the first print works, these pages are worth a look. [Print safety and recovery](Print-Safety-and-Recovery.md) covers runout refill and clog detection. [Spool management](Spool-Management.md) shows how to track remaining weight. [Tip forming and temperatures](Tip-Forming-and-Temperatures.md) helps if your swaps leave strings or blobs. If anything goes wrong on the way, [Troubleshooting](Troubleshooting.md) is organised by symptom.
