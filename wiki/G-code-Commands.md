# G-code commands

Almost everything in the web UI can also be done from the Fluidd or Mainsail console, from your own macros, or from the slicer. This page lists the commands you're most likely to use. The complete contract, including the `ace` status object and the push events, is in [ENGINE_API.md](https://github.com/decay71/multiACE/blob/main/multiace/docs/ENGINE_API.md).

All numbers in G-code count from 0: `HEAD=0` is head 1 and `ACE=1` is MMU 2. That doesn't change with *Display index base*.

## Fluidd and Mainsail macros

multiACE+ groups these macros for you in Fluidd and Mainsail. In Mainsail you need Expert Mode to see the groups. The numbers in the names count from 0 too, so `_0` is MMU 1 and `T0` is head 1.

| Macro | What it does |
|---|---|
| `ACEA__Switch_0..3` | make MMU 1-4 the active MMU (no load) |
| `ACEB__Load_0..3` | switch to an MMU and load all its filled slots |
| `ACEC__Unload_All` | unload every head that holds filament |
| `ACEC__Unload_T0..T3` | unload one head back to its MMU |
| `ACEC__Load_T0..T3` | load one head from the active MMU |
| `ACED__Dry_Start_0..3` | start drying an MMU with the default temperature and duration |
| `ACED__Dry_Stop` | stop drying on the active MMU |
| `ACEF__Mode_Normal`, `_Multi`, `_Head` | switch the mode |
| `ACEG__Status` | show the active MMU, detected units, head mapping and build |
| `ACEG__List` | list all detected units |
| `ACEH__Update_Check` | check GitHub for a newer release |
| `ACEH__Update_Apply` | download and install the latest release |

If you'd rather arrange the macros yourself, set `macro_layout_enabled: false`.

## Loading, unloading and swapping

```
ACE_LOAD_HEAD HEAD=0 [ACE=0] [SLOT=0]
ACE_UNLOAD_HEAD HEAD=0
ACE_UNLOAD_ALL_HEADS
ACE_UNLOAD_ALL_CANCEL
ACE_SWAP_HEAD HEAD=0 ACE=1 [SLOT=0]
ACE_SWITCH TARGET=0 [AUTOLOAD=1]
ACE_CLEAR_HEADS [HEAD=0]
```

`ACE_SWAP_HEAD` is the mid-print swap you can insert at a layer, see [Multicolor printing](Multicolor-Printing.md#by-hand).

```
ACE_ENCLOSURE_FANS EXHAUST=60 INNER=0    ; enclosure fans in %, for this print
```

The preflight writes `ACE_ENCLOSURE_FANS` into the file when you choose *Custom* or *Off* for the [enclosure fans](Multicolor-Printing.md#what-the-preflight-shows). It sets the enclosure to idle and runs both fans at the given speed until the end macro turns them off. Without an attached enclosure it only logs a line; the print never stops on it. `ACE_CLEAR_HEADS` forgets which slot each head was loaded from, along with the display info. It is part of the [clean reset](Troubleshooting.md#reset-to-a-clean-state).

## Ejecting

```
ACE_EJECT ACE=0 SLOT=2 [PULL=<mm>] [FORCE=1]
ACE_EJECT_ALL [ACE=0] [PULL=<mm>]
ACE_SET_EJECT_LOCK ACE=0 SLOT=0 LOCK=1
```

## Mode and heads

```
SET_ACE_MODE MODE=normal|multi|head [HEAD=n]
ACE_SET_HEAD_MANUAL HEAD=3 ENABLE=1     ; multi mode: hand-fed head
ACE_SET_HEAD_FEEDER HEAD=3 ENABLE=1     ; head mode: stock side feeder
```

`SET_ACE_MODE` refuses with *Cannot switch mode! Filament still loaded in: …* while any head holds filament. Unload first.

## Drying

```
ACE_DRY ACE=0 [TEMP=55] [DURATION=240]
ACE_STOP_DRYING [ACE=0]
ACE_SET_AUTO_DRY ACE=0 ENABLE=1 [RH_START=45] [RH_END=35] [TEMP=50] [MASTER=0|1] [ADD_TIME=60]
```

## Settings

These change a setting live and write it to `ace.cfg`. Add `PERSIST=0` to change it only until the next restart.

```
ACE_SET_PURGE SCALE=120            ; purge amount in %
ACE_SET_PURGE MATRIX=0|1           ; per-pair purge
ACE_BG_SET_MODE MODE=full|transport|unload
ACE_BG_SET_INITIAL_LOAD ENABLE=0|1
ACE_SET_AIRPRINT_DETECTION ENABLE=0|1
ACE_SET_QUAD_REPLENISH ENABLE=0|1
ACE_SET_REMEMBER_FILAMENT ENABLE=0|1
MULTIACE_SET_LANGUAGE LANG=en|de|zh|tr
```

## Units, tags and calibration

```
ACE_LOCATE ACE=0                   ; blink or jog a unit
ACE_SET_DAISY_CHAIN ENABLE=0|1     ; ACE 2 daisy chain, from the next firmware restart
ACE_TAG_READ ACE=0 SLOT=0          ; read the tag of a slot and bind its spool
ACE_TAG_WRITE ACE=0 SLOT=0 [FORMAT=openspool|anycubic] [UID_SKU=0|1] [SKU=<text>] [SUBTYPE=<text>] [WEIGHT=<g>]
                                   ; write a tag from the bound spool, in the format of tag_write_format unless FORMAT= says otherwise
ACE_PA_CALIBRATE [HEAD=0] [FORCE=1]
ACE_TIPFORM_RELOAD                 ; reload [ace_tipform] after a hand edit
```

## Diagnostics

| Command | What it shows |
|---|---|
| `ACE_HEAD_STATUS` | the active MMU, detected units and the head-to-slot mapping |
| `ACE_LIST` | all detected units |
| `ACE_USB_STATS` | USB connection statistics |
| `ACE_DEBUG ENABLE=0\|1` | switch state, telemetry and retry logging on or off |
| `ACE_USB_DEBUG ENABLE=0\|1` | switch USB logging on or off |

`HELP` in the console lists every command with a one-line usage. The [logs](Logs-and-Bug-Reports.md) record what each command did.
