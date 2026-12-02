# Concepts

This page explains the handful of ideas the rest of the wiki relies on. If you know how the U1 handles filament and what an MMU is, it takes about five minutes.

## The parts

The Snapmaker U1 has four **heads** (toolheads), T1 to T4, and each one has its own extruder and a filament sensor. On a stock printer each head is fed from a spool on its side feeder.

multiACE+ adds up to four **MMUs**, which means filament changers such as an ACE Pro, an ACE 2 Pro or a CFS Nano. The wiki also calls a connected MMU a **unit**. Each MMU has four **slots**, so you can have up to 16 spools. Every unit gets a **place**, MMU 1 to MMU 4, in the [Devices tab](Devices-and-Drivers.md). The unit keeps that place even if you plug it into a different USB port.

The filament runs from a slot through a PTFE tube to a head. When several tubes join into one on the way, the junction is called the **hub**. In practice that is a splitter or a combiner. When an MMU pulls filament back far enough that the tip waits inside the MMU, the filament sits at its **park position**.

## The three modes

The mode decides how slots and heads are wired. You choose it under Config → Settings → Mode, or with `SET_ACE_MODE MODE=normal|multi|head`. Filament must be unloaded before you can switch.

**Multi mode** wires all MMUs in parallel. Slot 1 of every MMU feeds head 1, slot 2 feeds head 2, and so on, with a splitter in front of each head. Each head can choose between as many spools as you have MMUs. This mode suits switching whole filament sets, such as a PLA set and a PETG set, and adding colours through swaps.

```mermaid
flowchart LR
  A1[MMU 1 slot 1] --> S1((splitter)) --> H1[Head 1]
  B1[MMU 2 slot 1] --> S1
  A2[MMU 1 slot 2] --> S2((splitter)) --> H2[Head 2]
  B2[MMU 2 slot 2] --> S2
```

**Head mode** gives one head its own MMU. A 4-to-1 combiner joins the four slots of that MMU into the head's rear input, so that head can reach all four spools. Heads without an MMU keep their stock side feeder. On the dashboard a head like that is marked **Feeder**.

```mermaid
flowchart LR
  M[MMU 1 slots 1-4] --> C((4:1 combiner)) --> H1[Head 1]
  F2[side feeder] --> H2[Head 2]
  F3[side feeder] --> H3[Head 3]
  F4[side feeder] --> H4[Head 4]
```

**Normal mode** is stock Snapmaker behaviour, with no multiACE+ code running. If you installed splitters, you can return to it without re-plugging any tubes.

In multi mode you can also take a single head away from the MMUs and feed it by hand or from its side feeder. It is then marked **Manual**. This is the usual way to print TPU. *Feeder* (head mode) and *Manual* (multi mode) mean almost the same thing: the MMU leaves that head alone.

## Swaps

A **swap** replaces the filament in a head during a print. The head unloads its current filament, forms a clean tip, pulls it back past the hub, loads the new slot and purges. multiACE+ can swap at a layer change or in the middle of a layer. The [preflight](Multicolor-Printing.md) plans swaps for you from a normal slicer file.

A **background swap** happens while the head is parked in its dock and another head keeps printing, so the swap costs almost no print time. It needs two small hardware changes and is still experimental. See [Background swaps](Background-Swaps.md).

When something fails during a swap, the print stops in a **resumable pause**. You fix the cause, then press Resume.

## Counting from 0 or from 1

The web UI, the console messages and the logs count from 1 (MMU 1, slot 1, head 1). G-code parameters always count from 0. So `ACE_SWAP_HEAD HEAD=0 ACE=1` means head 1, MMU 2. The setting *Display index base* (`display_index_base`) changes only what the UI shows. The G-code numbers never change.

## Three different restarts

Three kinds of restart come up, and they do different things:

- **Restart Firmware** (a button in the Devices tab and in Fluidd) restarts Klipper's firmware side. It applies changes to unit places and drivers.
- **Klipper restart** (a service restart) reloads Klipper's Python code. You need it after an update, because a firmware restart does *not* load new code. After editing `[ace_tipform]` by hand, `ACE_TIPFORM_RELOAD` or a firmware restart is enough, since the config is read again.
- **Printer reboot** (full power off and on) is needed after enabling persistent updates (`/oem/.debug`), when clearing calibration values, and as the last step of a [clean reset](Troubleshooting.md#reset-to-a-clean-state).

## Spool identity

A slot knows what it holds in one of three ways. An RFID tag on the spool can tell it. You can set it by hand on the printer display or in the web UI. Or it can be bound to a spool from your spool table. The dashboard shows which: **RFID**, **SET** or **SPOOL**, and **SM** or **SL** when the spool comes from Spoolman or SpoolLink. See [Spool management](Spool-Management.md).

## Where things are stored

Most settings live in `printer_data/config/extended/ace.cfg`. The web UI writes them there for you. The mode, the head wiring and the auto-dry settings for each unit are kept in `extended/multiace/ace_vars.cfg`. The [Settings reference](Settings-Reference.md) lists every option.
