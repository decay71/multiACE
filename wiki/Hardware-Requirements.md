# Hardware requirements

## Printer

You need a Snapmaker U1 running stock Snapmaker firmware 1.4 to 2.1 or the [paxx Extended Firmware](https://github.com/paxx12-snapmaker-u1/SnapmakerU1-Extended-Firmware). paxx is optional. It adds a mirror of the printer display in the web UI and SpoolLink, which are handy but not needed.

## Filament changers

You can connect up to four units in total, mixed in any combination. Each unit type is handled by a **driver**, which you can switch on or off in the [Devices tab](Devices-and-Drivers.md).

| Unit | Driver in the Devices tab | Notes |
|---|---|---|
| Anycubic ACE Pro | AceV1 | On by default. Several units can be daisy-chained on one USB cable. |
| Anycubic ACE 2 Pro, stock firmware 1.1.31+ or ACE2-Open | AceV2 | On by default. One USB connection per unit, so you need a hub for more than one, or the opt-in daisy chain (several units on one cable, see [Cables and wiring](Cables-and-Wiring.md#connecting-more-than-one-unit)). |
| Anycubic ACE 2 Pro on the ace2k firmware | CFW - Ace2k | Opt-in. Lets every lane move on its own, which makes background swaps in multi mode possible. |
| Creality CFS Nano | CFS Nano | Opt-in. Needs an RS485 adapter and a 24 V supply. No feed assist and no tag reading. |

An ACE 2 Pro with firmware older than 1.1.31 has to be updated first. You can do that from the Devices tab once multiACE+ runs, see [ACE firmware flashing](ACE-Firmware-Flashing.md).

You can start with a single unit. multiACE+ still manages loading, unloading and the retry and resume logic for it.

## Cables

The units don't use a normal USB cable. See [Cables and wiring](Cables-and-Wiring.md) for what each one needs. With more than one ACE 2 Pro, or a mix of unit types, you also need a USB hub, unless your ACE 2 Pro units share one cable through the daisy chain.

## Tubes and splitters

In multi mode, each head needs a **splitter** with one input per MMU. In head mode, each MMU-fed head needs a **4-to-1 combiner**. Splitters are worth fitting even in head mode, because they let you go back to normal mode without re-plugging anything. Have some spare PTFE tube (4 mm outer diameter) and a tube cutter ready. See [Bowden and splitters](Bowden-and-Splitters.md).

## Optional extras

The extras depend on which features you want:

- RFID tags (NTAG 213 or 215) for third-party spools, so they identify themselves. You can write them with apps such as TagMySpool (iPhone) or RFID ACE (Android), or from the web UI on supported units.
- A larger purge bin. Multicolour prints make more purge than single-colour ones.
- For [background swaps](Background-Swaps.md), a printed waste bin and four adapted nozzle wipers.
- A [Spoolman](https://github.com/Donkie/Spoolman) server, if you already use one.

## Typical setups

| MMUs | Use | What to buy |
|---|---|---|
| 1 | Clean loading, refill on runout | 1 cable, combiner for head mode |
| 2 | Two materials (e.g. PLA and PETG), or 8 colours | 2-way splitters, direct USB or a small hub |
| 3-4 | Many materials and colours | 3- or 4-way splitters, USB hub |
