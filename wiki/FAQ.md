# FAQ

## Do I need the paxx firmware?

No. Stock Snapmaker firmware 1.4 to 2.1 works. paxx adds a mirror of the printer display in the web UI, so you can do everything from your computer, plus SpoolLink. It's convenient, not required.

## Which firmware image should I download?

Take the newest one on the [download page](https://postapocalyptic-diy.com/mult1ace-multi-ace-pro-software-for-snapmaker-u1/). The older images exist for people who need to stay on an older paxx base. Or skip the images and use the SSH installer on your current firmware. Both routes are in [Installation](Installation.md).

## Which repository is which?

[decay71/multiACE](https://github.com/decay71/multiACE) is multiACE+ itself: the code, the releases, the issues and these docs. [decay71/SnapmakerU1-Extended-Firmware](https://github.com/decay71/SnapmakerU1-Extended-Firmware) builds the firmware images that have multiACE+ already inside. The [official site](https://postapocalyptic-diy.com/multiace/) hosts the guide, the image downloads and the ready-made cable.

## Can I use it with just one ACE?

Yes. With a single unit, multiACE+ still handles loading, unloading and the retry and resume logic. No extra setup is needed. Head mode with one MMU gives one head four filaments.

## Does it work with the ACE 2, CFS or other changers?

ACE Pro and ACE 2 Pro (stock 1.1.31+, ACE2-Open or ace2k) run side by side, and the Creality CFS Nano has an opt-in driver. Other changers need a driver. The [driver guide](https://github.com/decay71/multiACE/blob/main/multiace/docs/DRIVER_GUIDE.md) shows how to write one, and pull requests are welcome.

## Do I need RFID tags?

No. Spools with and without tags can be mixed. Untagged spools get their material and colour from the dashboard or the printer display. Anycubic tags work out of the box. You can write your own OpenSpool or Anycubic-format tags, and with community firmware other tags work too. See [Spool management](Spool-Management.md).

## Can I still print TPU?

Yes. In multi mode, set one head to **Manual** and feed it by hand. In head mode, leave a head on its stock **Feeder**. Or switch to normal mode. See [Loading and unloading](Loading-and-Unloading.md#taking-a-head-away-from-the-mmus).

## Will a failed load ruin my print?

Normally not. multiACE+ retries first, and many problems clear up on their own. If it still fails, the print pauses with a message that says what to do, and you resume after fixing it. See [Print safety and recovery](Print-Safety-and-Recovery.md).

## How many colours can one print have?

Up to 16 filaments at once: four heads times up to four MMUs. But multiACE+ isn't designed for prints with hundreds of swaps. It is meant for clean material handling with a handful of extra colours. See [Reliability and expectations](Reliability-and-Expectations.md).

## What does "managed by the platform" mean?

Your multiACE+ came with a firmware image, so the firmware handles installs and updates. The SSH installer and the in-app update button step aside. To update, install a newer image.

## How do I go back to stock?

For a while: switch to **normal** mode, and the printer behaves like stock without any re-plugging if you used splitters. For good: run the uninstaller, see [Installation](Installation.md#uninstalling).

## Why are G-code numbers one lower than in the UI?

G-code counts from 0 and the UI counts from 1, so `HEAD=0` is head 1. See [Concepts](Concepts.md#counting-from-0-or-from-1).
