# Installation

There are two ways to install multiACE+. Choose one:

- **Route A, the firmware image.** You flash a U1 firmware that already contains multiACE+ from a USB stick. You don't need a terminal, and updates come with new images. Choose this if you aren't comfortable with SSH.
- **Route B, the SSH installer.** You copy the multiACE+ files onto your existing firmware and run the installer. This works on stock firmware 1.4 to 2.1 and on paxx, and you can update from the web UI afterwards.

Before either route, unload the filament from all four heads. multiACE+ knows nothing about filament that was loaded before it was installed.

> [!WARNING]
> Flashing firmware or replacing system files can fail and leave the printer unusable until you recover it. It may also affect your warranty, and Snapmaker support generally can't help with a modified printer. Make sure you're comfortable with that before you continue.

## Route A: firmware image

The images are based on the paxx Extended Firmware with multiACE+ added. They are listed on the [official download page](https://postapocalyptic-diy.com/mult1ace-multi-ace-pro-software-for-snapmaker-u1/), newest first. Take the newest one unless you have a reason to stay on an older paxx base. The source of these builds is [decay71/SnapmakerU1-Extended-Firmware](https://github.com/decay71/SnapmakerU1-Extended-Firmware).

1. Download the image. It comes as a `.zip`. Unzip it and copy the `.bin` file inside onto a USB stick formatted as FAT32.
2. Put the stick into the **rear** USB port of the U1.
3. On the printer display, tap **Settings** (the icon on the left, in the middle).

   ![Settings icon](images/install/settings.png)

4. Scroll down and tap **About**.

   ![About in the settings menu](images/install/about.png)

5. Tap the number next to **Firmware Version**.

   ![Firmware version](images/install/firmware.png)

6. Tap **Local Update** at the top right.

   ![Local Update](images/install/localupdate.png)

7. Select the `.bin` file.

   ![Choose the file on the USB stick](images/install/file.png)

8. Tap **Confirm** and wait. The printer installs the image and reboots.

   ![Confirm](images/install/confirm.png)

9. After the reboot, open **Settings** again and scroll to **Maintenance**.

   ![Maintenance](images/install/maintenance.png)

10. Tap **Advanced Mode**.

    ![Advanced Mode](images/install/advancedmode.png)

11. Select **Agree**, then tap **Open**.

    ![Agree and open](images/install/open.png)

multiACE+ is now installed. Continue with [Check that it works](#check-that-it-works).

## Route B: SSH installer

### Enable root access and SSH

1. On the printer display, go to Settings, unlock **Advanced Mode** and enable **Root Access**.
2. Connect over SSH or a serial console and run:

   ```sh
   touch /oem/.debug
   ```

3. Reboot the printer. Afterwards you'll have to enter the Wi-Fi password on the display again.
4. Check from your computer that you can log in:

   ```sh
   ssh root@<printer-ip>
   ```

### Install

1. Download the latest release from the [Releases page](https://github.com/decay71/multiACE/releases), or clone the repository.
2. Copy the `multiace/` folder to the printer:

   ```sh
   scp -r multiace/ root@<printer-ip>:/tmp/multiace/
   ```

   On Windows, WinSCP does the same job.

3. Log in and run the installer. `--install-web` also installs the web UI, which you almost certainly want:

   ```sh
   bash /tmp/multiace/install_multiace.sh --install-web
   ```

4. Reboot the printer.

The installer backs up every stock Klipper file it replaces as `*_pre_multiace.py`. It adds `[include extended/ace.cfg]` to the end of `printer.cfg`, before any `SAVE_CONFIG` block. It writes its log to `printer_data/logs/multiace_install.log`.

When you run it again over an existing install, it merges your settings into the new `ace.cfg`. To leave `ace.cfg` completely untouched instead, add `--keep-config`.

If the installer stops with *"multiACE is managed by the platform"*, your multiACE+ came with a firmware image (route A). Update it by installing a newer image instead.

## Check that it works

After the reboot, open `http://<printer-ip>/multiace/`. You should see the Dashboard. multiACE+ starts in multi mode.

To see exactly which build is running, look in the Fluidd console or run this on the printer:

```sh
grep -h -m1 "\[multiACE\] Version" /home/lava/printer_data/logs/klippy.log
```

The line looks like `[multiACE] Version <number> build=… core=… file=…`. Then continue with step 6 of the [Quickstart](Quickstart.md#6-give-each-unit-its-place).

## Updating

Open Config → Settings and scroll to **multiACE updates**. **Check for updates** compares your version with the latest release, and **Install update** downloads and installs it, then restarts Klipper. Never update during a print.

> [!IMPORTANT]
> Updates only survive a reboot if **persistent updates** are enabled. You'll find the switch in the same section, or you can run `touch /oem/.debug` over SSH and reboot. On a firmware-image install (route A), the panel says that updates are managed by the platform. Flash a newer image instead.

To get pre-releases as well, add `update_prerelease: true` under `[ace]` in `ace.cfg` and restart Klipper.

The updater also runs from the console with the macros `ACEH__Update_Check` and `ACEH__Update_Apply`. Over SSH you can call it directly as `multiace_update.sh check` or `multiace_update.sh apply`.

## Before a Snapmaker firmware update

A Snapmaker firmware update overwrites the Klipper files that multiACE+ replaces. If you update without uninstalling first, you end up with half stock and half multiACE+ files, and neither works reliably. Follow these steps in order:

1. Uninstall multiACE+, as shown below.
2. Install the Snapmaker update.
3. Install multiACE+ again.

## Uninstalling

Run the uninstaller that the installer placed on the printer, then reboot:

```sh
bash /home/lava/printer_data/config/extended/multiace/uninstall_multiace.sh
```

It restores the stock Klipper files from their backups and removes the include from `printer.cfg`. The printer then behaves exactly like stock again. To go back to stock behaviour only temporarily, switch to **normal** mode in the web UI instead.
