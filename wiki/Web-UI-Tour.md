# Web UI tour

The web UI runs on the printer at `http://<printer-ip>/multiace/`. It works in any modern browser, on a phone too, and it updates live. This page is a map of it. Each area has its own page with the detail.

![The Dashboard in multi mode](images/ui/dashboard-multi.png)

## The top bar

**Dashboard** shows your MMUs as cards with their slots, and the four heads underneath. You'll do most day-to-day work here: loading, unloading, ejecting, drying, setting filament. See [Loading and unloading](Loading-and-Unloading.md) and [Drying](Drying.md).

**Print Hub** groups everything about printing: **Control** (camera, temperatures, pause and resume, console), **History**, **Queue** and **Favorites**. See [Print Hub](Print-Hub.md).

**Spools** is your spool table, with Spoolman or SpoolLink if you use them. See [Spool management](Spool-Management.md).

**Config** has three sub-tabs. **Settings** holds every option, explained in the [Settings reference](Settings-Reference.md). **Devices** is where units get their places and firmware, see [Devices and drivers](Devices-and-Drivers.md). **Calibration** measures the Bowden paths, see [Bowden calibration](Bowden-Calibration.md). It is hidden in normal mode.

On the right of the bar are the connection indicator (it reads **live** when everything is fine), the language picker (English, German, Chinese or Turkish) and the **G-code** button, which starts the [preflight](Multicolor-Printing.md) for a sliced file.

The UI also accepts plugins, which add their own tabs to this bar.

## Design

Under Config → Settings → **Design** you choose between Dark, Light and Classic. The choice is stored in your browser only, so each device can use its own.

![Config → Settings](images/ui/settings.png)

## Notifications

Under Config → Settings → **Notifications** you can switch on browser notifications. They pop up for errors and warnings while the multiACE+ tab is in the background. Browsers only allow this on `https` or `localhost`.

You can also push messages to your phone. Enter an [ntfy](https://ntfy.sh)-style **push URL**, choose **Errors only** or **Errors and warnings**, and press **Send test** to try it. Anyone who knows an ntfy topic can read it, so use a long random topic name or your own ntfy server.

## The compact panel in Fluidd

multiACE+ has a compact view of the MMU status that fits in a Fluidd dashboard card. To add it, open Config → Settings → **Fluidd panel** and press **Add as a camera in Fluidd**. Then show the camera card in Fluidd. If a camera with the same name already exists, it is left unchanged.

![The compact panel](images/ui/panel.png)

You can also open the panel directly at `http://<printer-ip>/multiace/?panel=1`.

## Asking before every move

If you'd rather not start a load with a stray click, switch on **Confirm commands** in Settings. The web UI then asks before every load, unload, load all and unload all. It doesn't affect G-code, the printer display or prints.
