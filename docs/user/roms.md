# ROMs

The device keeps a library of BIOS images in the flash behind the FPGA. It's split into 256KB slots, and a ROM takes one, two or four, for a 256KB, 512KB or 1MB image. The first 3MB are kept for the roles below, so your own ROMs always have the rest: 4MB on an 8MB flash, 768KB on the UPduino's 4MB.

## Roles

Each entry has a role:

| Role | What it is |
|---|---|
| Loader | Runs on every power-up and reset, and boots the right ROM. 256KB, with a slot to try updates in |
| System | OpenOX with its boot menu, which manages the library, settings and updates. Up to 1MB, with a spare slot |
| Diag | A RAM and hardware test, booted on command. 256KB |
| Retail | Your 5838 BIOS, 256KB (a 1MB dump of four copies is cut down on upload). The System BIOS is built from it on the console, for its video and audio tables. Never booted |
| User | Your own ROMs |

The Loader, System and Diag only change through updates. Console software can't overwrite them, or the ROM that's running.

The retail BIOS goes on from the PC, before the first System BIOS is installed, since without it there's no video:

```
python tools/oxctl.py -p COMx rom upload 5838.bin --type retail
```

Uploading another replaces it.

## What boots

| Press | Boots |
|---|---|
| Power | The power-button ROM, one of your user ROMs. System if there's none |
| Eject | System |

Eject always reaches System, whatever is in the user slots. If a ROM fails to boot, the next boot goes to System, once. `rom list` marks the one that failed `failed-boot`.

A ROM can also be booted once on its own, from the boot menu or `oxctl rom boot`. The boot after that goes back to the Loader.

## Managing the library

From the PC, with [oxctl](oxctl.md):

```
python tools/oxctl.py -p COMx xbox off
python tools/oxctl.py -p COMx rom upload mybios.bin --name mybios --user
python tools/oxctl.py -p COMx rom list
```

Turn the console off before uploading from the PC. The flash is shared with the running console, and an upload while it's on fails its CRC check.

From the console, OpenOX's boot menu has a Banks page for the same: upload a ROM from a drive, rename, set the power-button ROM, boot one now, delete. Those uploads are made while the console runs from RAM, so they work with it on.

An image that repeats its first 256KB or 512KB is stored as that, since the console sees the same bytes either way.

If there's room in total but no free run of slots the right size, the upload fails with `Fragmented`, and `rom compact` (or `--compact` on the upload) moves entries to make one.

## Updates

Loader and System updates boot once on trial. They only replace the old ones after they've started and confirmed. If one doesn't, or the console is turned off before it does, the next boot lands on the old one. System keeps its current ROM and one spare: a new update replaces the spare, and the one it replaces becomes the spare once it's confirmed. A confirmed Loader is copied over the old one. See [Boot flow](../dev/boot-flow.md#trial-updates).

The FPGA's bitstream and the ESP32's firmware are updated with `oxctl update`, with the console running.
