# Bowden and splitters

This page shows how to route the PTFE tubes between the MMUs and the printer. How you route them depends on the mode you plan to use. [Concepts](Concepts.md#the-three-modes) explains the modes.

## Multi mode

In multi mode the MMUs are wired in parallel. Slot 1 of every MMU goes to head 1, slot 2 of every MMU to head 2, and so on. In front of each of the U1's four rear inputs sits a splitter, with one input per MMU and one output to the head.

![Two MMUs wired in multi mode through four splitters](images/hardware/bowden-overview.png)

With two MMUs that means four 2-way splitters, and with three MMUs four 3-way splitters. Connect each splitter to the printer's rear input with a short piece of tube.

![Splitters on the U1's rear inputs, each joined with a short tube](images/hardware/splitter.jpg)

## Head mode

In head mode, one MMU feeds one head. A 4-to-1 combiner joins the four outputs of that MMU into the rear input of the head it serves. That head can then reach all four of its MMU's slots. Heads without an MMU keep using their stock side feeders.

Which MMU feeds which head is set in the web UI, from the gear icon on each head card. If you assign an MMU that is already wired to another head, the two heads swap MMUs.

## Use splitters even if you don't strictly need them

Splitters, joined to the printer's inputs with a short tube, let you switch between multi mode, head mode and normal mode without re-plugging. Use a sturdy splitter that doesn't flex under feed pressure. Bambu Lab's current splitter model works well. Its previous version caused problems.

Whatever you use, push every tube fully into its fitting and lock the collets. A joint sitting a millimetre or two short costs you loads with no obvious cause.

## Fewer than four MMUs

With fewer MMUs than heads, the free splitter inputs can stay connected to the stock side feeders. Or plug a short open tube into a free input and feed that head by hand, which is handy for TPU. For long prints, keep any spool that isn't inside an MMU in a dry box.

The original side spool holders can come off. There are [printable covers](https://makerworld.com/de/models/2091194-snapmaker-u1-mounting-hole-cover-for-spool-holders) for the mounting holes, and a [direct-feed holder for TPU](https://makerworld.com/de/models/2126744-snapmaker-u1-direct-feed-multi-spool-holder-tpu).

## After routing

Run the [Bowden calibration](Bowden-Calibration.md) once everything is connected. It measures each tube path with the MMU's own encoder, so you never need to measure or guess tube lengths. Run it again whenever you change a tube or a splitter.
