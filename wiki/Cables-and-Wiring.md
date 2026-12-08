# Cables and wiring

Every MMU needs a data connection to one of the U1's USB ports. The units have their own power supplies, so the cable carries data only. The cable depends on the unit type. ACE units need a small USB-to-Molex adapter, and a CFS Nano needs an RS485 adapter plus a 24 V supply.

> [!CAUTION]
> Wrong wiring can damage the MMU, the adapter or the printer's USB port. Building your own cable is at your own risk. Check every connection with a multimeter before you power anything up.

## ACE Pro and ACE 2 Pro

Both ACE generations use the same adapter. It is a USB plug wired to a 2×2 Molex socket, which plugs into the 4-pin end of the unit's own connection cable.

![The ready-made universal ACE USB cable](images/hardware/cable.jpg)

You can buy the adapter [ready-made](https://postapocalyptic-diy.com/shop/). It is shielded and works with both generations. You can also build it yourself, as described further down.

What it plugs into differs per generation. An ACE Pro (first generation) takes the adapter on the 4-pin end of the 6-to-4-pin connection cable that comes with the unit. An ACE 2 Pro takes it on the 4-pin end of the K3 / K3M / S1 adapter cable. Only retail units ship with that cable. If yours didn't come with one, Anycubic sells it as the [ACE 2 Pro USB to RS485 signal cable](https://de.anycubic.com/products/ace-2-pro-usb-to-rs485-signal-cable).

An ACE 2 Pro also needs firmware 1.1.31 or newer. You can flash it from the web UI later, see [ACE firmware flashing](ACE-Firmware-Flashing.md).

### Connecting more than one unit

ACE Pro units can be daisy-chained with the cables they come with, so one adapter serves the whole chain. ACE 2 Pro units normally get one adapter cable each, and all of them go into a USB hub on the printer.

```
ACE Pro (daisy chain)                 ACE 2 Pro (USB hub)

U1 USB ── MMU 1 ── MMU 2 ── MMU 3     U1 USB ── [ USB hub ]
                                                 │   │   │
                                              MMU 1 MMU 2 MMU 3
```

From multiACE+ 1.99 on, several ACE 2 Pro units can also share one adapter cable. Connect them unit to unit through their chain ports, then switch on **ACE 2 daisy chain** in Config → Devices and restart the firmware. Each unit in the chain keeps its own place, MMU 1 to 4, and a unit that loses power comes back by itself while the others keep running. A chained unit cannot be flashed; connect it alone on its cable for that. The switch is off by default, and it can't be switched off while a cable still carries more than one unit.

### Building the adapter yourself

You need a USB-A cable with screw or solder terminals and a 2×2 Molex Micro-Fit connector. Keep the wires as short as possible.

1. Find the three contacts you need on the USB side: **GND (−)**, **D−** and **D+**. Leave the 5 V line unconnected.

   ![USB terminal with labelled contacts](images/hardware/usb.jpg)

2. Wire the Molex socket using the table below. Twist the D− and D+ wires around each other.

   | Molex pin | Signal | USB wire |
   |---|---|---|
   | 1 | D− | D− |
   | 2 | D+ | D+ |
   | 3 | - | **never connect** (this would be VCC) |
   | 4 | GND | GND (−) |

   The pin numbers are as seen in the picture, with the latch on top: pins 2 and 1 in the top row from left to right, pins 4 and 3 in the bottom row.

   ![Molex pin scheme, latch on top](images/hardware/scheme.png)

   ![Molex connector wiring](images/hardware/molex.jpg)

3. Plug the adapter into the 4-pin end of the unit's connection cable, and the USB end into the U1.

   ![The finished adapter](images/hardware/adapter.jpg)

Here is the assembled cable on an ACE 2 Pro:

![Assembled cable on an ACE 2 Pro](images/hardware/v2.jpg)

## Creality CFS Nano

The CFS Nano has no ready-made cable, and the ACE adapter doesn't fit it. You need three things:

- A USB-RS485 adapter with a CH340 or CH341 chip and screw terminals labelled A+, B− and GND.
- A 6-pin CFS 485 cable with one end cut off. The cable that comes with the Nano works.
- A 24 V DC power supply that gives at least 1 A. The Nano draws about 15 W through this cable, and the U1 has no CFS port to supply it.

![USB-RS485 adapter with screw terminals](images/hardware/rs485.png)

### Pinout

These are community measurements (source: [creality-cfs-klipper](https://github.com/gitstonelabs/creality-cfs-klipper/blob/main/docs/hardware.md)). Wire colours can differ, so check yours with a multimeter.

| Pin | Colour | Signal | Connect to |
|---|---|---|---|
| 1 | red | RS485-A | adapter A+ |
| 2 | white | buffer | nothing, insulate |
| 3 | black | buffer | nothing, insulate |
| 4 | yellow | +24 V | power supply +24 V **only** |
| 5 | green | GND | adapter GND **and** power supply − |
| 6 | blue | RS485-B | adapter B− |

![CFS Nano 485 cable pinout](images/hardware/cfs-pinout.png)

### Wiring it up

1. Cut one end off the cable and strip the six wires. Insulate the white and black wires separately.
2. Connect red (pin 1) to A+ and blue (pin 6) to B−, and twist the two wires together.
3. Connect green (pin 5) to GND on the adapter and to the − terminal of the power supply.
4. Connect yellow (pin 4) to +24 V on the power supply.

   > [!CAUTION]
   > Never connect pin 4 (24 V) to the adapter. It destroys the adapter and can damage the U1's USB port.

5. With the power supply off, plug the cable into the Nano and the adapter into the U1 (or the hub). Then switch the supply on.
6. In the web UI, open Config → Devices and switch on the **CFS Nano** driver, which is off by default. Then restart the firmware. The Nano stays silent for about 30 seconds after power-on and then shows up in the Devices tab. If it never appears, swap the A and B wires.

Generic RS485 adapters need a udev rule so that Klipper may open them. The installer adds it (`99-multiace-rs485.rules`). If you installed by hand and the adapter isn't found, see [Troubleshooting](Troubleshooting.md#an-mmu-is-not-detected).

### What the CFS Nano can do

The Nano detects which slots hold filament, loads and unloads, and lets the filament run freely while printing. It has no feed assist and no tag reader, so set its spools by hand.
