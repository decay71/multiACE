# ACE firmware flashing

You can update or replace the firmware of your ACE units from the web UI, without an Anycubic printer. Each unit has an **Update firmware** button on its card in Config → Devices.

> [!CAUTION]
> Never flash during a print. Flashing can brick a unit and may affect its warranty. The community firmwares (ACE2-Open, ace2k, OpenCubic) are not official and have had limited testing. multiACE+ takes no responsibility for the result. It also doesn't ship or link any stock Anycubic firmware. You supply that file yourself.

## The options

| Unit | Firmware | What it gives you | How to go back |
|---|---|---|---|
| ACE 2 Pro | Anycubic stock (1.1.31 or newer) | the minimum multiACE+ needs | flash an older stock file |
| ACE 2 Pro | ACE2-Open by Simon-CR | stock plus reading and writing foreign tags and any tag UID | flash stock 1.1.31 |
| ACE 2 Pro | ace2k by tobecwb | Klipper-style control: feed assist that follows the extruder, every lane moves on its own, background swaps in multi mode | flash stock 1.1.31 |
| ACE Pro | community firmware such as OpenCubic | tag reading on the ACE Pro, and more | flash the stock image the same way |

## Flashing an ACE 2 Pro

1. Open Config → Devices and press **Update firmware** on the unit's card.
2. Choose the firmware source.
   - **Anycubic Stock**: choose the `.bin` or `.swu` file and enter the target version (for example 1.1.31). If the `.swu` is encrypted, also enter its **.swu password**.
   - **ACE2-Open**: upload the stock 1.1.31 file and tick **Patch to ACE2-Open**. The file is converted to ACE2-Open before it is flashed.
   - **ace2k**: press **Download ace2k … from GitHub** to fetch a released image. Before the first write, the unit's factory calibration is backed up. You can download that backup later as *ace2k calibrations*.
3. Press **Dry run** first. It checks that the file can be read and the unit answers, without writing anything.
4. Press **Flash…** and confirm. The progress shows on the card. Don't unplug or power off the unit while it runs.

![The ACE firmware panel](images/ui/flash.png)

When the unit reports the new version, you're done. After flashing ace2k, the port is handed to the ace2k driver and Klipper restarts. You don't need to switch the driver on yourself, because the flash already writes `enable_ace2k` and `ace2k_ports` before Klipper restarts.

**Force** flashes even when the unit already reports the target version, which is useful for testing or repair. If you don't use it, a unit already on the target version is skipped.

More background is in [ACE2_FLASH.md](https://github.com/decay71/multiACE/blob/main/multiace/docs/ACE2_FLASH.md).

## Flashing an ACE Pro

The ACE Pro is flashed through its bootloader. Only images on the tested list can be flashed, and multiACE+ checks each one by md5. Today that is Godless50's CV1.3.871 (an OpenCubic base with a UID stub and tag tunnel) and the stock 1.3.863, which you flash to go back. A plain OpenCubic file is refused. Details are in [GEN1_FLASH.md](https://github.com/decay71/multiACE/blob/main/multiace/docs/GEN1_FLASH.md).

## If a unit stays in its bootloader

If a flash is interrupted, a unit can be left answering only as a bootloader. multiACE+ then holds it, sends it no commands, and says so in the console. Flash it again, or power-cycle it. If that port isn't an MMU at all, list it under `exclude_ports`.
