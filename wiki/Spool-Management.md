# Spool management

The **Spools** tab keeps a table of your spools, with material, colour, vendor and remaining weight, and links them to the slots they sit in. As you print, the filament used is deducted from each spool automatically.

How it behaves depends on the **Spool mode** in Config → Settings:

- **Local** keeps the spool table on the printer, and multiACE+ does the counting.
- **Spoolman** uses your [Spoolman](https://github.com/Donkie/Spoolman) server as the source. multiACE+ sets which spool sits where and reports the usage. It needs a live connection.
- **SpoolLink (paxx)** leaves identity and counting to the paxx firmware's SpoolLink. multiACE+ only binds and displays.

> [!WARNING]
> Switching between Local and Spoolman drops all bindings between spools and slots. Set them again afterwards.

## Local mode

![The Spools tab](images/ui/spools.png)

Here you view, edit and create spools, and assign them to slots. A slot refers to a spool, so a spool you take out and put back keeps its remaining weight. **New spool from this slot** creates an entry from what a slot already knows: material, colour and the SKU from its tag. **Export** and **Import** back up the table or move it to another printer.

Spools assigned this way show as **SPOOL** on the Dashboard, with their remaining weight.

![An MMU card on the Dashboard, with SPOOL, SET and RFID slots](images/ui/spool-dashboard.png)

Only in Local mode is the weight deducted live during the print.

The weight is an estimate based on the extruded length, purge included. Now and then, weigh a spool and enter the real value with **Correct weight**.

## Spools that identify themselves

A tag-carrying spool binds to its table entry automatically in one of two ways.

**By SKU.** If the tag carries a SKU, it is matched to the SKU field of a spool in your table. For an unknown SKU, create the entry through the Dashboard's filament editor.

![The filament editor for a slot](images/ui/spool-add.png)

**By card UID.** Every tag has a unique chip ID, whether it is a Bambu, Snapmaker, Anycubic, OpenSpool or blank tag. When you assign a spool with an unknown chip by hand, multiACE+ offers to remember the UID, so the spool binds itself next time. This also works on a head with a stock side feeder: the UID its reader sees is offered when you assign the spool to that head (from 1.99 on). One tag code can belong to only one spool. A tag without any readable code has to be assigned by hand each time.

## Reading and writing tags

The filament picker has **Read tag** and **Write to tag** buttons, so you can write your own tags for third-party spools. Two formats are available. **OpenSpool** is the open standard. **Anycubic** is the format every Anycubic unit reads natively. With **Anycubic: write card UID as SKU**, the tag's own serial number goes into the SKU field. The defaults are set under Config → Settings → **Tag write**.

Reading foreign tags and writing tags on an ACE 2 Pro needs the [ACE2-Open firmware](ACE-Firmware-Flashing.md). An ACE Pro can read tags with community firmware, see [GEN1_TAG_TUNNEL.md](https://github.com/decay71/multiACE/blob/main/multiace/docs/GEN1_TAG_TUNNEL.md).

## Pressure advance per spool

With **PA sync** on (the default), the result of the printer's own flow calibration is stored on the spool, separately for each nozzle size. It is then applied every time that spool is loaded into a head. **Calibrate** on a spool runs the calibration on its head and saves the value. You can copy values from one spool to another. From the console, `ACE_PA_CALIBRATE [HEAD=n] [FORCE=1]` measures every loaded head whose spool has no value yet.

In SpoolLink mode, SpoolLink handles pressure advance instead.

## Spoolman and SpoolLink

Set the **Spoolman URL** (for example `http://192.168.1.50:7912`, and the `http://` may be left out). From then on Spoolman leads. The Spools tab only shows and re-assigns spools. You create and edit them in Spoolman, and only the weight deduction comes from the printer. **Import from Spoolman** and **Sync now** refresh the table. With **Spoolman sync** on, multiACE+ syncs after every finished print. If Spoolman is unreachable, for example because your NAS is asleep, the usage is kept and sent later.

For automatic binding, the tag's SKU must carry the Spoolman ID, or its card UID must be listed in the spool's `card_uids` field in Spoolman. When you assign a spool by hand, multiACE+ offers to write the UID there. SpoolLink reads the same field.

On the Dashboard, these spools are marked **SM** (Spoolman) or **SL** (SpoolLink).

## Remembering an empty slot

By default, a slot that runs empty forgets its label. With **Remember last filament** on, it keeps the hand-set label and the spool binding, so a refill of the same spool needs no new setup. A fresh RFID read still replaces it.

Be careful with this setting. If you put a *different* untagged spool into that slot, multiACE+ takes it for the old one, both in the preflight and in the weight counting.
