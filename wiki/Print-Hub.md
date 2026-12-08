# Print Hub

The Print Hub tab groups everything about a running or past print. It has four sub-tabs: Control, History, Queue and Favorites.

## Control

Control is the cockpit for a running print.

![Print Hub → Control](images/ui/control.png)

**Webcam.** Pick a camera, and optionally a second tile next to it. The cameras come from Moonraker (crowsnest). If none is configured, the tile says so.

**Print.** Pause, Resume and Cancel, plus sliders for speed, flow and the part fan. Next to each slider you can type an exact value.

**Temperatures.** Nozzle and bed targets, and **Z offset** in small steps for adjusting the first layers.

**Chamber.** The enclosure fans, the chamber modes (cooling, preheating, hot chamber) and the light. During a print the light stays on, because the printer's defect detection needs it for its camera check.

**Console.** The printer's console output. Tick **Follow** to keep it scrolled to the end. The **Restart Firmware** and **Restart Printer** buttons are here as well.

## History

History lists every print. For each one it shows the date, the file, the duration next to the preflight's estimate, the colours used per head, the number of swaps, the filament used and how the print ended. Hover over a colour to see which MMU and slot it came from.

![Print Hub → History](images/ui/history.png)

**Reprint** prints the same file again exactly as it is on the printer, without a new preflight. It shows that print's loadout next to what is loaded now, so you can see whether anything needs to change. To change the colour assignment first, press **Reopen in Preflight** in the same dialog: the file goes back into the preflight and is planned again (files processed by multiACE+ 1.99 or newer). Printing from there is a new print. The **star** adds a print to Favorites.

At the top, **Measured swap time** shows how long your swaps really take, broken down by kind: first load, same MMU, across MMUs, background and head change. The preflight estimate learns from these numbers, so estimates get better the more you print.

## Queue

The queue holds prints you've prepared but not started. **Add to queue** in the preflight prepares a file and puts it here. Nothing in the queue starts on its own.

![Print Hub → Queue](images/ui/queue.png)

Each entry offers these actions:

- **Launch** asks before it starts the file and checks that the spools the print needs are still loaded. If any are missing, it shows which ones to put back. When a spool holds less filament than the file needs, it warns with **Low filament** before the print starts. If the loadout changed since the file was prepared, **Reopen in Preflight** plans it again.
- **Preview** shows the estimated time, swaps and needed spools, even while another print runs.
- **Reassign** opens the file again so you can change the colour assignment.
- **Replace entry** swaps in a different file.
- **Remove** deletes the prepared file from the printer.

## Favorites

Favorites lists the prints you've starred in History. A favourite can still be reprinted after it has dropped out of History, as long as its file is still on the printer.

![Print Hub → Favorites](images/ui/favorites.png)

## 3D preview

The preflight and the queue show a 3D preview of the G-code. You can view it isometric, from the top or from the front. Colour it by filament, feature type, speed, line width or layer height. Toolchange markers and travel moves can be switched on and off. You can step through the layers or let them play.

## Notifications

Errors and warnings can also reach you outside the browser tab, as browser notifications or pushed to your phone. See [Web UI tour](Web-UI-Tour.md#notifications).
