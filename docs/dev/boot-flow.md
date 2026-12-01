# Boot flow

How the device decides what the Xbox boots: the ROM roles, the Loader's decision, one-shot armed boots, keeping a booted BIOS, failed-boot detection, trial updates and forced boots. The registers are in [Link](link.md#lpc-and-banks).

## ROM roles

| Role | What it is | Size | Slots | Written by |
|---|---|---|---|---|
| **Loader** | Boot default. Runs on every power-up and reset with nothing armed, reads the boot reason and boots the right bank | 256KB | 0, and 1 to stage an update | Update packages only |
| **Diag** | RAM and hardware test, booted on command | 256KB | 2 | Update packages only |
| **Retail** | A retail 5838 BIOS, what System is built from. Never served | 256KB | 3 | `oxctl` |
| **System** | OpenOX with its boot menu, which manages the ROM library | up to 1MB | 4–7 and 8–11 (A/B) | Update packages only |
| **User** | Users' own ROMs | 256KB / 512KB / 1MB | 12 on | `oxctl`, the System UI |

The roles' slots are fixed, 3MB in all, so the FPGA can serve the Loader from slot 0 on its own and the roles never run out of room. A System upload goes into whichever of its two slots doesn't hold the current one, replacing the spare there. A Loader upload goes into slot 1, and is copied to slot 0 once it has confirmed (see [Trial updates](#trial-updates)). A Diag or Retail upload replaces the one there. `rom_mgr` refuses to write the current Loader and System outside an update, and the console can't erase or program them. The [catalogue](esp32.md#rom-library) keeps which System is current and what's in the user slots.

## Switching banks means a reset

The CPU can't jump from one BIOS into another. At reset the MCPX runs the X-codes from the start of the flash window to initialise the hardware, then the image's own loader; a BIOS image only works when started that way. So every switch is:

1. Arm the target bank for the next reset.
2. Reset the console through the SMC (SMBus 0x10, register 0x02 = 0x01).

The Loader, System and Diag run on the Xbox CPU and reach the SMC through the MCPX's SMBus controller. The ESP32 reaches it through its own SMBus master ([ESP32](esp32.md#smbus)).

## One-shot armed boots

| Register | Meaning |
|---|---|
| Bank 0 | Served after any reset with nothing armed: the Loader. Fixed in the FPGA, so it doesn't depend on the ESP32. |
| `PENDING_BANK` + `ARM_AT_RESET` | Served for **one** boot: at the next `LRESET#` assertion it becomes `ACTIVE_BANK` and the arm clears. |
| `ACTIVE_BANK` | What is being served now. |

At every `LRESET#` assertion: if armed, `ACTIVE_BANK ← PENDING_BANK`, `ARMED_BOOT` is set and `TRIAL ← TRIAL_PENDING`; otherwise `ACTIVE_BANK ← 0` and both clear. The arm, `TRIAL_PENDING` and `CONFIRMED` clear either way. The FPGA on its own lands every reset after an armed boot on the Loader; the ESP32 re-arms a booted BIOS so it keeps the console (see [Keeping a booted BIOS](#keeping-a-booted-bios)).

While `LRESET#` is held low (console off, or in reset) an arm takes effect at once, the same way. Power-on brings no falling edge, so this is what makes an arm made with the console off apply to its next boot.

The console arms through the [boot control port](#boot-control-port); the ESP32 through the link registers. Both set the same `PENDING_BANK`.

## Boot control port

What the Loader uses: eight LPC I/O ports at `BOOTCTL_BASE` (`0x00E0` by default), answered by the FPGA itself and always claimed while `SERVE_EN` is set. Bank values use the `ACTIVE_BANK` format.

| Port | Read | Write |
|---|---|---|
| +0 | `0x4F` signature | |
| +1 | `BOOT_FLAGS` (below) | Bit 3 set: clear `LAST_FAILED` |
| +2 | Armed target (`0xFF` = none) | Arm this bank for the next reset (`0xFF` disarms) |
| +3 | | `0xA5`: confirm this boot (a trial Loader, see [Trial updates](#trial-updates)) |
| +4 | `USER_BANK`: bank for power-button boots | |
| +5 | `SYSTEM_BANK`: confirmed System | |
| +6 | `DIAG_BANK` | |
| +7 | `ACTIVE_BANK` | |

`BOOT_FLAGS`: bit0 a bank is armed; bit1 `ARMED_BOOT` (this boot was armed); bit2 `TRIAL` (this boot must confirm); bit3 `LAST_FAILED` (the previous armed boot failed, set by the ESP32); bit4 `CONFIRMED` (this boot has confirmed); bit5 `TRIAL_PENDING` (the armed boot will be a trial); bit6 `TRIAL_CONFIRMED` (a trial boot confirmed with `0xA5`; stays set across resets until the ESP32 clears it).

The banks the Loader reads are set by the ESP32 from the catalogue. Until the ESP32 is up they read `0xFF`, none. System and other console software use the [programmer protocol](programmer-protocol.md) instead, which goes through the ESP32: ROM library, choosing the power-button ROM, booting an entry, confirming, updates.

## Normal boot

1. Power-up or reset with nothing armed: the FPGA serves the Loader (bank 0).
2. The Loader reads the boot reason from the SMC and `BOOT_FLAGS`:

   | Condition | Target |
   |---|---|
   | `LAST_FAILED` set | System, for this boot only: the Loader clears the flag. The catalogue keeps which entry failed |
   | Eject | System |
   | Power button | `USER_BANK`; System if none is set |

3. The Loader writes the target to port +2 and resets the console through the SMC.
4. The target boots, and keeps the console until it's turned off (see below).

Eject therefore always reaches System, whatever is in the user banks.

## Keeping a booted BIOS

A BIOS on a flash chip reboots into itself, and some rely on it: one can reset or power cycle the console early on, for example for the first hard drive to find a second. So once an armed boot of anything other than the Loader is running, the ESP32 arms the same bank again after every reset that takes the arm. Held in reset, the arm applies at once, so a quick power cycle comes back to it too.

The console goes back to the Loader once `LRESET#` has been held for 3s, meaning it's really off: the ESP32 drops the arm and sets `ACTIVE_BANK` to 0, since the next power-on has no reset edge to pick that up. An arm for a different bank (the Loader's, System's `Boot`, `oxctl rom boot`) also ends it, and that boot is kept in turn.

A boot that was already running when the ESP32 started is picked up the same way. So is a trial System from the moment it confirms: the FPGA's `TRIAL` stays set for the rest of that boot, but once it's confirmed it's kept like any other, and a reset it does itself (the dual HDD reset, a restart from its menu) comes back to it.

## Failed boots

User ROMs are stock code and can't report anything. A BIOS that doesn't start makes the SMC retry: bursts of 4 resets about 0.37s apart, then a FRAG (see [Measurements](measurements.md#boot-outcomes)). How many reads a BIOS makes, or when it resets the console itself, isn't judged.

**Rule:** a kept boot has failed when the console resets 4 times within 2s. The ESP32 then:

1. sets `LAST_FAILED` and records the bank in the catalogue (`FAILED_BOOT`);
2. drops the arm and resets the console through the SMC (reset, then power cycle if the SMC doesn't respond).

The console comes back to the Loader, which sends it to System (see [Normal boot](#normal-boot)). A boot of the same entry that runs for 5s clears its `FAILED_BOOT`.

A trial boot is judged as [Trial updates](#trial-updates) describes instead, and nothing is judged while the config bus holds the FPGA.

## Trial updates

An update never overwrites the running image:

1. `rom_mgr` writes the new image into the role's spare slot (System's other slot, the Loader's slot 1) and verifies its CRC.
2. The ESP32 arms the new slot with `TRIAL_PENDING` set. The trial starts at the next reset, or at once if the console is off or in reset; the console can also be reset straight after the upload.
3. The new image confirms once it is up. System: `ConfirmBoot` ([Programmer protocol](programmer-protocol.md#commands)) after its UI has started. Loader: `0xA5` to port +3 before it resets into its target, which sets `TRIAL_CONFIRMED`.
4. Once it's confirmed, the ESP32 makes it current. System: the catalogue and `SYSTEM_BANK`, and the old slot becomes the spare. Loader: slot 1 is kept like a booted BIOS until the new Loader is copied to slot 0. The copy waits until the old Loader isn't running from slot 0 and no other boot is kept. Slot 1 stays armed during it, so a reset or power-on meanwhile gets the same new Loader. If the copy is cut short, the ESP32 redoes it from slot 1 when it next starts.
5. If it isn't confirmed within 10s of `LRESET#` rising, or it resets or is turned off before it confirms, the entry is marked failed-boot and the ESP32 sets `LAST_FAILED`. On a timeout the ESP32 also resets the console; the next boot lands on the old image.

Only one trial runs at a time, and a Loader upload is refused with `ProgrammerBusy` until the last one has been copied to slot 0. A new trial upload replaces one that isn't running (armed, or left swapped in with the console off after an ESP32 restart); while the console is running one, another trial upload or deleting the entry on trial is refused with `ProgrammerBusy`. An arm for anything else cancels a trial that hasn't started. The trial state is kept in the catalogue, so an ESP32 restart picks it up again if the FPGA still shows it.

Slot 0 only ever gets a confirmed Loader, and the Loader only sends eject to a confirmed System, so neither can be replaced by an untested image.

## FPGA reloads

A reloaded FPGA starts from its build parameters: it serves the Loader, but without the banks the Loader reads, an armed trial or the console port. The ESP32 sets `CONFIGURED` in `LPC_STATUS` once it has set the FPGA up. If it later reads it clear, the FPGA was reloaded, and the ESP32 restarts to set it up again.

## Forced boots

`oxctl rom boot` (or `Boot` from the console, see [Programmer protocol](programmer-protocol.md#commands)) arm a bank from the ESP32 and reset the console through the SMC, skipping the Loader's decision. The arm is one-shot as above, and failure detection applies. This also covers recovery when the Loader slot itself is unusable: the ESP32 can force-boot System, and can rewrite the Loader slot over the config bus.
