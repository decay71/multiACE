# Devices and drivers

The **Devices** tab (Config → Devices) lists every unit the printer has found, decides which place each one gets, and holds the switches for the drivers. Each unit's firmware is also flashed from its card here, see [ACE firmware flashing](ACE-Firmware-Flashing.md).

## Giving units their places

Each unit gets a fixed place, MMU 1 to MMU 4, and keeps it even when you plug it into another USB port. multiACE+ recognises the unit itself, not the port. A unit that is unplugged keeps its place and its spool assignments until it comes back.

Each unit card shows these fields and buttons:

- **Place** is MMU 1 to 4, or *none* to leave the unit out.
- **Driver**, **Key** and **Status** show which driver serves the unit, its identity and whether it is connected.
- **Name** is a free name, such as "PLA box" or "left".
- **Locate** makes the unit blink, or on an ACE Pro jog a slot, so you can see which physical box it is.
- **Forget** removes a unit that is gone for good and frees its place.

Changes to places take effect at the next firmware restart. When one is needed, a **Restart Firmware** button appears at the top of the tab.

From the console, the same actions are `ACE_UNIT_ASSIGN`, `ACE_UNIT_NAME`, `ACE_UNIT_FORGET` and `ACE_LOCATE ACE=<n>`. G-code numbers count from 0.

## Drivers

Each unit type has a driver, and each driver has an on/off switch here:

| Driver | Serves | Default |
|---|---|---|
| AceV1 | ACE Pro | on |
| AceV2 | ACE 2 Pro on stock firmware or ACE2-Open | on |
| CFW - Ace2k | ACE 2 Pro on the ace2k firmware | off (opt-in) |
| CFS Nano | Creality CFS Nano | off (opt-in) |

A driver that is off doesn't probe or connect anything. Switch off the drivers you don't use. That makes startup faster and stops multiACE+ from opening serial ports that belong to other devices.

At least one driver must stay on. You can't switch a driver off while a head still holds filament from one of its units. Driver changes take effect at the next firmware restart.

## ACE 2 daisy chain

Right under the AceV2 driver sits the switch **ACE 2 daisy chain (several units on one cable)**, new in 1.99 and off by default. With it on, the AceV2 driver talks to every ACE 2 Pro on a cable by its own address, so several units can share one adapter cable (see [Cables and wiring](Cables-and-Wiring.md#connecting-more-than-one-unit)). It needs the AceV2 driver and takes effect at the next firmware restart. It can't be switched while printing, and not off while a cable still carries more than one unit. The places work as usual: each chained unit keeps its own place, and a unit that loses power comes back by itself while the others stay connected. A chained unit gets no flash button.

## Ports multiACE+ should leave alone

If another USB serial device is connected, such as a camera board or a second controller, multiACE+ may probe it at startup. To keep it away, list its path under `exclude_ports` in `[ace]`, for example `/dev/serial/by-id/usb-foo`. The printer's own `[mcu]` ports are always excluded.

## Startup

At startup multiACE+ waits up to `startup_wait` seconds (20 by default) for the units it expects. When fewer show up, it continues with the ones it found and keeps scanning. A unit you plug in later is picked up while the printer is idle.
