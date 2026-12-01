# Reliability and expectations

multiACE+ is not an AMS-style system built for prints with thousands of swaps. It is built for clean filament handling: switching materials, adding a handful of colours on top of a multi-material print, and refilling on a runout. Within that range it runs reliably, if the filament is dry and the hardware is set up well.

## What to expect

With well-tuned [tip forming](Tip-Forming-and-Temperatures.md), 100 to 200 swaps without trouble are realistic. Testers have reported runs of more than 140 swaps in a row without an error. When a swap does fail, the print stops in a pause you can resume. You fix the load and continue, and the print isn't lost.

## What decides how well swaps work

**Filament.** Dry filament on plastic spools of standard size works best. Cardboard spools soak up humidity, swell and jam in the ACE, while the feed wheel still registers motion because only the spool turns. Rewind them onto plastic, or print an adapter. Spools far from the standard 1 kg size bind just as easily.

**The Bowden path.** Use tubes of sensible length, a sturdy splitter, and joints pushed fully home with the collets locked. Run the [Bowden calibration](Bowden-Calibration.md) after every change.

**Configuration.** Temperatures, tip forming and the retry counts all play a part. The defaults are a good start. Tip forming is where most of the improvement comes from.

**Hardware quirks.** ACE Pro spools tend to jam. Printed roller guides, such as the newer Kobra 3 / S1 guide parts, help. The ACE 2 Pro struggles to transport some filaments. The U1's stock tip forming leaves unclean tips after many swaps, which is why custom tables exist.

A larger purge bin is also worth having, since multicolour prints make more purge than single-colour ones.

## Help make it better

If you've tuned a material well, or found a combination that fails, please share it in the pinned issue on [GitHub](https://github.com/decay71/multiACE/issues). Your results help the defaults get better for everyone.
