# Integrations and API

multiACE+ works alongside the tools you probably already use, and anything that can talk to Moonraker can drive it. This page lists the existing integrations and points developers at the API documents.

## Fluidd and Mainsail

multiACE+ groups its macros in Fluidd and Mainsail by itself (see [G-code commands](G-code-Commands.md#fluidd-and-mainsail-macros)). In Mainsail the groups only show in Expert Mode. If the grouping got lost, you can re-apply it over SSH:

```sh
python3 /home/lava/klipper/klippy/extras/ace_macro_layout.py apply
```

The [compact panel](Web-UI-Tour.md#the-compact-panel-in-fluidd) can be embedded in Fluidd as a camera card. The web UI itself is served by the printer's nginx at `/multiace/`, and it uses Moonraker's login when Moonraker has one.

## Spoolman and SpoolLink

Both are described in [Spool management](Spool-Management.md#spoolman-and-spoollink). multiACE+ stores pressure advance per spool in the same `pressure_advance_matrix` schema that SpoolLink uses, so the two agree on values.

## OrcaSlicer

There are three ways to use multiACE+ from OrcaSlicer: the multiACE+ plugin, the downloadable printer profile with virtual tools, and plain export plus web preflight. All three are in [Multicolor printing](Multicolor-Printing.md).

## On-printer touchscreen

[physicsG's HelixScreen fork](https://github.com/physicsG/helixscreen) adds multiACE+ support to [HelixScreen](https://github.com/prestonbrown/helixscreen), which replaces the stock U1 touchscreen UI. It is a community project in beta.

## paxx Extended Firmware

multiACE+ runs on the paxx firmware, and it is also packaged for it as a *managed* install. In that case the firmware platform handles installs and updates, and the SSH installer and the in-app updater step aside. The packaging contract is described in [managed/README.md](https://github.com/decay71/multiACE/blob/main/multiace/managed/README.md).

## For developers

Nothing imports the engine. Programs talk to it over Moonraker's HTTP and WebSocket API, so your program keeps its own licence. The documentation lives in the repository:

| Document | Covers |
|---|---|
| [ENGINE_API.md](https://github.com/decay71/multiACE/blob/main/multiace/docs/ENGINE_API.md) | the G-code vocabulary, the `ace` status object, push events and versioning |
| [LOADOUT_API.md](https://github.com/decay71/multiACE/blob/main/multiace/docs/LOADOUT_API.md) | the web backend's HTTP API: reading the loadout, running the preflight in a plugin, the queue |
| [SEND_TO_MULTIACE.md](https://github.com/decay71/multiACE/blob/main/multiace/docs/SEND_TO_MULTIACE.md) | the upload endpoint for slicers |
| [DRIVER_GUIDE.md](https://github.com/decay71/multiACE/blob/main/multiace/docs/DRIVER_GUIDE.md) | adding support for another filament changer, using the CFS Nano as the example |

New drivers are welcome as pull requests.
