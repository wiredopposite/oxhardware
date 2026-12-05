#!/usr/bin/env python3
"""OpenOX PC tool. See docs/user/oxctl.md."""
import argparse
import os
import struct
import sys
import time
import zlib

import serial

import oxkd
from oxlink import Link, LinkError, Reader, wait_forever

SYS_PING, SYS_VERSION, SYS_STATUS, SYS_REBOOT = 0x0000, 0x0001, 0x0002, 0x0003
SYS_HEAP, SYS_TRACE = 0x0004, 0x0005
TASK_STATES = ["running", "ready", "blocked", "suspended", "deleted"]
LOG_LEVEL = 0x0100
FPGA_INFO, FPGA_HOLD, FPGA_RELEASE = 0x0200, 0x0201, 0x0202
FLASH_ID, FLASH_READ, FLASH_ERASE, FLASH_WRITE, FLASH_CRC = 0x0203, 0x0204, 0x0205, 0x0206, 0x0207
FLASH_PROBE = 0x0208
LINK_READ, LINK_WRITE, LINK_PROBE, LINK_CLOCK, LINK_IRQ = 0x0300, 0x0301, 0x0302, 0x0303, 0x0304
IRQ_BITS = ["LRST_ASSERT", "LRST_DEASSERT", "BANK_SWAPPED", "USB", "IOTRAP", "MBX_RX", "COM_RX",
            "ERROR", "bit8", "bit9", "FLASHEMU", "BOOTCTL"]
SMBUS_READ, SMBUS_WRITE, SMC_POWER = 0x0400, 0x0401, 0x0402
PROG_XFER = 0x0500
NOR_INFO, NOR_READ, NOR_ERASE, NOR_WRITE, NOR_CRC = 0x0600, 0x0601, 0x0602, 0x0603, 0x0604
USB_START, USB_STOP, USB_STATUS, USB_PLUG, USB_PAD = 0x0700, 0x0701, 0x0702, 0x0703, 0x0704
BT_STATUS, BT_PAIR, BT_CONFIG, BT_FORGET = 0x0800, 0x0801, 0x0802, 0x0803
XID_DIGITAL = ["up", "down", "left", "right", "start", "back", "ls", "rs"]
XID_ANALOG = ["a", "b", "x", "y", "black", "white", "lt", "rt"]
USB_STATES = ["disabled", "default", "addressed", "configured"]
SMC = 0x10

LEVELS = ["none", "error", "warn", "info", "debug", "verbose"]
RESET_REASONS = ["unknown", "power-on", "external", "software", "panic", "int-wdt",
                 "task-wdt", "wdt", "deep-sleep", "brownout", "sdio", "usb", "jtag",
                 "efuse", "power-glitch", "cpu-lockup"]

def cmd_sys(link, a):
    if a.what == "ping":
        data = os.urandom(32)
        if link.request(SYS_PING, data) != data:
            sys.exit("ping: echo mismatch")
        print("ping ok")
    elif a.what == "version":
        r = Reader(link.request(SYS_VERSION))
        ver, idf, built, rev = r.str(), r.str(), r.str(), r.u16()
        print(f"firmware {ver}  (built {built})\nESP-IDF  {idf}\nchip rev {rev // 100}.{rev % 100}")
    elif a.what == "status":
        data = link.request(SYS_STATUS)
        r = Reader(data)
        up, free, low, reason = r.u64(), r.u32(), r.u32(), r.u8()
        largest = f", largest block {r.u32()}" if len(data) >= r.i + 4 else ""
        print(f"uptime {up / 1e6:.1f} s  heap free {free} (min {low}{largest})  "
              f"last reset {RESET_REASONS[reason] if reason < len(RESET_REASONS) else reason}")
    elif a.what == "reboot":
        link.request(SYS_REBOOT)
        print("rebooting")
    elif a.what == "heap":
        r = Reader(link.request(SYS_HEAP))
        free, low, largest, total = r.u32(), r.u32(), r.u32(), r.u32()
        fails, fsize, fcaps, ffunc = r.u32(), r.u32(), r.u32(), r.str()
        print(f"heap {free} free of {total}, lowest {low}, largest block {largest}")
        if fails:
            print(f"{fails} allocations failed, the last {fsize} bytes (caps 0x{fcaps:X}) in {ffunc}")
        print("free heap every 5 minutes (minutes up: free / largest block):")
        for _ in range(r.u8()):
            mins, f16, l16 = r.u16(), r.u16(), r.u16()
            print(f"  {mins:5d}: {f16 * 16:7d} / {l16 * 16:7d}")
        total_tasks, n = r.u8(), r.u8()
        print(f"{total_tasks} tasks (stack left is the least it has had):")
        for _ in range(n):
            name, state, prio, stack = r.str(), r.u8(), r.u8(), r.u32()
            st = TASK_STATES[state] if state < len(TASK_STATES) else state
            print(f"  {name:16s} {st:9s} prio {prio:2d}  stack left {stack}")
    elif a.what == "trace":
        op = a.args[0] if a.args else "dump"
        if op == "start":
            count = int(a.args[1]) if len(a.args) > 1 else 64
            link.request(SYS_TRACE, struct.pack("<BH", 0, count))
            print(f"tracing what stays allocated, {count} records")
        elif op == "stop":
            link.request(SYS_TRACE, bytes([1]))
            print("trace stopped")
        elif op == "dump":
            r = Reader(link.request(SYS_TRACE, bytes([2])))
            tracing, count = r.u8(), r.u16()
            recs = []
            for _ in range(count):
                ccount, addr, size = r.u32(), r.u32(), r.u32()
                callers = [r.u32() for _ in range(4)]
                recs.append((size, addr, callers))
            print(f"{count} allocations still held{' (still tracing)' if tracing else ''}, "
                  f"{sum(s for s, _, _ in recs)} bytes")
            names = symbolize({c for _, _, cs in recs for c in cs if c}, a.elf)
            for size, addr, callers in recs:
                where = " <- ".join(names.get(c, f"0x{c:08X}") for c in callers if c)
                print(f"  {size:6d} at 0x{addr:08X}: {where}")
        else:
            sys.exit("sys trace: start [records], stop or dump")

def symbolize(addrs, elf):
    """Function names for code addresses, through the ESP-IDF toolchain's addr2line."""
    import shutil
    import subprocess
    tool = shutil.which("xtensa-esp32-elf-addr2line")
    if not tool:
        for root, _, files in os.walk(os.path.expanduser("~/.espressif/tools/xtensa-esp-elf")):
            if "xtensa-esp32-elf-addr2line.exe" in files or "xtensa-esp32-elf-addr2line" in files:
                tool = os.path.join(root, next(f for f in files if f.startswith("xtensa-esp32-elf-addr2line")))
                break
    if not tool or not os.path.exists(elf) or not addrs:
        return {}
    addrs = sorted(addrs)
    out = subprocess.run([tool, "-f", "-p", "-C", "-e", elf] + [f"0x{x:08X}" for x in addrs],
                         capture_output=True, text=True).stdout.splitlines()
    return {x: line.split(" at ")[0] + " (" + os.path.basename(line.split(" at ")[-1]) + ")"
            for x, line in zip(addrs, out)}

def release(link):
    r = Reader(link.request(FPGA_RELEASE, struct.pack("<I", 1000), timeout=3))
    us = struct.unpack("<i", struct.pack("<I", r.u32()))[0]
    print(f"FPGA released: CDONE high after {us / 1000:.1f} ms" if us >= 0
          else "FPGA released: CDONE did not go high within 1 s")

def cmd_fpga(link, a):
    if a.what == "status":
        r = Reader(link.request(FPGA_INFO))
        cdone, held = r.u8(), r.u8()
        print(f"CDONE {'high (configured)' if cdone else 'low'}  "
              f"{'held in reset by the ESP32' if held else 'not held'}")
        return
    if a.what == "hold":
        link.request(FPGA_HOLD)
        print("FPGA held in reset (all its pins Hi-Z with weak pull-ups) until fpga release")
        return
    if a.what == "release":
        release(link)
        return
    if a.what == "probe":
        r = link.request(FLASH_PROBE)
        idle, idb = r[0], r[1:4]
        names = ["SS", "SCK", "SI", "SO"]
        print("undriven levels with the FPGA in reset (expect all 1, pulled up):")
        print("  " + "  ".join(f"{n}={(idle >> i) & 1}" for i, n in enumerate(names)))
        print(f"bit-banged flash ID: {idb.hex(' ').upper()}  (expect EF 40 16)")
        return
    link.request(FPGA_HOLD)
    try:
        idb = link.request(FLASH_ID)
        print(f"flash ID: {idb.hex(' ').upper()}")
        if idb in (b"\x00\x00\x00", b"\xff\xff\xff"):
            raise LinkError("no flash answering: check SS/SCK/SI/SO wiring")
        if a.what == "read":
            out = bytearray()
            while len(out) < a.len:
                n = min(4096, a.len - len(out))
                out += link.request(FLASH_READ, struct.pack("<IH", a.addr + len(out), n))
            with open(a.file, "wb") as f:
                f.write(out)
            print(f"read {len(out)} bytes from 0x{a.addr:06X} to {a.file}")
        elif a.what == "write":
            data = open(a.file, "rb").read()
            if a.addr & 0xFFF:
                raise LinkError("--addr must be a multiple of 4 KB")
            t0 = time.time()
            span = (len(data) + 0xFFF) & ~0xFFF
            for off in range(0, span, 0x10000):
                n = min(0x10000, span - off)
                link.request(FLASH_ERASE, struct.pack("<II", a.addr + off, n), timeout=10)
                print(f"\rerased {off + n}/{span}", end="", flush=True)
            print()
            for off in range(0, len(data), 4096):
                link.request(FLASH_WRITE, struct.pack("<I", a.addr + off) + data[off:off + 4096],
                             timeout=5)
                print(f"\rwritten {min(off + 4096, len(data))}/{len(data)}", end="", flush=True)
            print()
            crc = Reader(link.request(FLASH_CRC, struct.pack("<II", a.addr, len(data)),
                                      timeout=10)).u32()
            want = zlib.crc32(data)
            if crc != want:
                raise LinkError(f"verify failed: flash CRC {crc:08X}, file {want:08X}")
            print(f"verified {len(data)} bytes at 0x{a.addr:06X} (CRC {crc:08X}) "
                  f"in {time.time() - t0:.1f} s")
    finally:
        release(link)

STS_BITS = ["NOR busy", "error", "mailbox", "iotrap", "USB", "serving", "LRESET# high", "IRQ"]

def sts_text(sts):
    return f"STS {sts:02X}" + "".join(f" [{n}]" for i, n in enumerate(STS_BITS) if sts >> i & 1)

def link_read(link, addr, n, space=0):
    r = link.request(LINK_READ, struct.pack("<BIH", space, addr, n))
    return r[0], r[1:]

def link_write(link, addr, data, space=0):
    return link.request(LINK_WRITE, struct.pack("<BI", space, addr) + data)[0]

def cmd_link(link, a):
    if a.mhz:
        link.request(LINK_CLOCK, struct.pack("<I", int(a.mhz * 1e6)))
    if a.what == "info":
        sts, r = link_read(link, 0, 0x10)
        if r[0:4] != b"OXFG":
            raise LinkError(f"no FPGA answering: ID {r[0:4].hex(' ').upper()} (expect 4F 58 46 47), {sts_text(sts)}")
        _, lpc = link_read(link, 0x21, 4)
        _, cnt = link_read(link, 0x2C, 4)
        print(f"FPGA design {r[4]}.{r[5]}.{r[6]}  board {r[7]}  features {r[8] | r[9] << 8:04X}")
        print(f"LRESET# {'high' if lpc[0] & 1 else 'low'}  resets {lpc[3]}  "
              f"memory reads since reset {struct.unpack('<I', cnt)[0]}")
        print(sts_text(sts))
    elif a.what == "read":
        sts, r = link_read(link, a.addr, a.len or 1, a.space)
        for off in range(0, len(r), 16):
            print(f"{a.addr + off:06X}  {r[off:off + 16].hex(' ').upper()}")
        print(sts_text(sts))
    elif a.what == "write":
        if not a.data:
            sys.exit("link write: data required")
        print(sts_text(link_write(link, a.addr, bytes.fromhex(a.data), a.space)))
    elif a.what == "irq":
        v = struct.unpack("<18I", link.request(LINK_IRQ))
        print(f"interrupts {v[0]}, spurious {v[1]}")
        for i, name in enumerate(IRQ_BITS):
            if v[2 + i]:
                print(f"  {name:14} {v[2 + i]}")
    elif a.what == "probe":
        r = link.request(LINK_PROBE)
        lv = r[0]
        print("MISO with CS# high, ESP32 pull-up   (expect 1):", lv & 1)
        print("MISO with CS# high, ESP32 pull-down (expect 0):", lv >> 1 & 1)
        print("MISO with CS# low, FPGA driving     (expect STS bit 7 = 0):", lv >> 2 & 1)
        print(f"bit-banged STS {r[1]:02X}  ID {r[2:6].hex(' ').upper()}  (expect 4F 58 46 47)")
    elif a.what == "test":
        t0 = time.time()
        for i in range(a.count):
            # The flash command buffer, space 2
            v = os.urandom(1024)
            link_write(link, 0, v, space=2)
            _, r = link_read(link, 0, len(v), space=2)
            if r != v:
                raise LinkError(f"pass {i}: wrote {v.hex(' ')}, read {r.hex(' ')}")
            if i % 20 == 0:
                print(f"\r{i}/{a.count}", end="", flush=True)
        print(f"\r{a.count} buffer write/read passes ok in {time.time() - t0:.1f} s")

def cmd_usb(link, a):
    if a.what == "start":
        link.request(USB_START)
        print("controller attached")
    elif a.what == "stop":
        link.request(USB_STOP)
        print("controller detached until usb start or the next boot")
    elif a.what in ("plug", "unplug"):
        link.request(USB_PLUG, bytes([a.what == "plug"]))
        print(f"gamepad {a.what}ged, hub port 1")
    elif a.what == "pad":
        digital, analog = 0, [0] * 8
        for name in a.buttons:
            n = name.lower()
            if n in XID_DIGITAL:
                digital |= 1 << XID_DIGITAL.index(n)
            elif n in XID_ANALOG:
                analog[XID_ANALOG.index(n)] = 255
            else:
                sys.exit(f"usb pad: unknown button {name} ({' '.join(XID_DIGITAL + XID_ANALOG)})")
        r = link.request(USB_PAD, bytes([digital, 0] + analog)
                         + struct.pack("<hhhh", a.lx, a.ly, a.rx, a.ry))
        left, right, n = struct.unpack_from("<HHI", r)
        held = a.buttons or ["nothing"]
        print(f"holding {' '.join(held)}; rumble left {left} right {right} ({n} reports)")
    else:
        r = link.request(USB_STATUS)
        running, state = r[0], r[1]
        v = struct.unpack_from("<9I", r, 2)
        addr = r[38:46]
        print(f"{'running' if running else 'stopped'}, gamepad {USB_STATES[state] if state < 4 else state}"
              + (f", hub {USB_STATES[r[46]] if r[46] < 4 else r[46]}" if len(r) > 46 else ""))
        print(f"reports taken {v[0]}, OUT packets {v[1]}")
        print(f"events {v[2]}: bus resets {v[3]}, SETUPs {v[4]}, IN done {v[5]}, OUT done {v[6]}, "
              f"suspends {v[7]}, link errors {v[8]}")
        used = [f"{d}:{x}" for d, x in enumerate(addr) if x != 0xFF]
        print("addresses (device:address)", " ".join(used) if used else "none")

def cmd_bt(link, a):
    if a.what == "forget":
        link.request(BT_FORGET)
        print("all controllers disconnected, pairing keys cleared")
    elif a.what in ("pair", "config"):
        if a.state not in ("on", "off"):
            sys.exit(f"bt {a.what}: on or off")
        link.request(BT_PAIR if a.what == "pair" else BT_CONFIG, bytes([a.state == "on"]))
        print(f"{'pairing' if a.what == 'pair' else 'BLE config page'} {a.state}")
    else:
        r = link.request(BT_STATUS)
        if not r[0]:
            print("Bluetooth not started")
        else:
            print(f"pairing {'on' if r[1] else 'off'}, {r[2]} controller(s) connected"
                  + (f", BLE config page {'on' if r[3] else 'off'}" if len(r) > 3 else ""))

def smb_read(link, addr, reg, width=1):
    r = link.request(SMBUS_READ, bytes([addr, reg, width]))
    return r[0] if width == 1 else struct.unpack("<H", r)[0]

def cmd_smbus(link, a):
    width = 2 if a.word else 1
    if a.what == "read":
        print(f"0x{smb_read(link, a.addr, a.reg, width):0{width * 2}X}")
    else:
        if a.value is None:
            sys.exit("smbus write: value required")
        link.request(SMBUS_WRITE, bytes([a.addr, a.reg, width])
                     + a.value.to_bytes(width, "little"))
        print("ok")

LPC_CTRL, LPC_CTRL_SIO = 0x20, 0x20

def cmd_sio(link, a):
    _, r = link_read(link, LPC_CTRL, 1)
    ctrl = r[0]
    if a.what != "status":
        # Bit 3 reads back the arm, so writing it back keeps an armed boot
        ctrl = ctrl | LPC_CTRL_SIO if a.what == "on" else ctrl & ~LPC_CTRL_SIO
        link_write(link, LPC_CTRL, bytes([ctrl]))
        _, r = link_read(link, LPC_CTRL, 1)
        ctrl = r[0]
    print(f"Super I/O and COM port {'on' if ctrl & LPC_CTRL_SIO else 'off'} "
          "(until the FPGA reloads)")

CONSOLE_STATE, CONSOLE_PRESS = 0x0410, 0x0411
CONSOLE_STATES = ["unknown (FPGA not answering)", "off", "reset", "running"]

def cmd_xbox(link, a):
    if a.what == "state":
        s = link.request(CONSOLE_STATE)[0]
        print(CONSOLE_STATES[s] if s < len(CONSOLE_STATES) else s)
        return
    if a.what in ("power", "eject"):
        link.request(CONSOLE_PRESS, bytes([a.what == "eject"]))
        print(f"{a.what} button pressed")
        return
    if a.what == "status":
        for name, reg in [("tray state", 0x03), ("AV pack", 0x04), ("CPU temp", 0x09),
                          ("board temp", 0x0A)]:
            try:
                print(f"{name:11} 0x{smb_read(link, SMC, reg):02X}")
            except LinkError as e:
                print(f"{name:11} {e}")
        return
    link.request(SMC_POWER, bytes([{"reset": 0x01, "cycle": 0x40, "off": 0x80}[a.what]]))
    print(f"SMC: {a.what}")

PROG_MAGIC = 0x5046584F
PROG_STATUS = ["Ok", "ConsoleOn", "ProgrammerBusy", "LayoutInvalid", "NotStarted", "BadSize",
               "BadOffset", "BadCommand", "FlashError", "CrcMismatch", "NotFound", "Protected",
               "NoSpace", "ConsoleOff", "SmbusError", "Fragmented"]
MODE_CONTROL, MODE_UPLOAD, MODE_DOWNLOAD, MODE_ROM = 1, 2, 3, 4
CTL_GET_INFO, CTL_REBOOT, CTL_SMBUS_READ, CTL_SMBUS_WRITE, CTL_BOOT, CTL_CONFIRM = 0, 1, 2, 3, 4, 5
ROM_LIST, ROM_GET, ROM_DELETE, ROM_RENAME, ROM_SET_USER, ROM_COMPACT = 0, 1, 2, 3, 4, 5
UP_BEGIN, UP_WRITE, UP_COMMIT, UP_ABORT = 0, 1, 2, 3
DOWN_BEGIN, DOWN_READ, DOWN_END = 0, 1, 2
ROLES = ["user", "loader", "system", "diag", "retail"]
UPLOAD_TYPES = {"user": 0, "loader": 1, "system": 2, "diag": 3, "retail": 4}
ROM_ENTRY = struct.Struct("<BBBBIIIHH33s")
ROM_FLAGS = [(0x01, "current"), (0x02, "trial"), (0x04, "failed-boot"), (0x08, "user")]

def prog(link, mode, action, payload=b"", timeout=2.0):
    cmd = (mode & 0x0F) | (action << 4)
    hdr = struct.pack("<IBBHI", PROG_MAGIC, cmd, 0, len(payload),
                      zlib.crc32(payload) if payload else 0)
    r = link.request(PROG_XFER, hdr + struct.pack("<I", zlib.crc32(hdr)) + payload,
                     timeout=timeout)
    magic, rcmd, status, n, pcrc, hcrc = struct.unpack_from("<IBBHII", r)
    body = r[16:16 + n]
    if magic != PROG_MAGIC or hcrc != zlib.crc32(r[:12]) or rcmd != cmd or len(body) != n             or (n and pcrc != zlib.crc32(body)):
        raise LinkError("prog: malformed reply")
    if status:
        name = PROG_STATUS[status] if status < len(PROG_STATUS) else f"status {status}"
        raise ProgError(status, PROG_MESSAGES.get(name, f"The device refused it ({name})"))
    return body

# What each status means, and what to do about it
PROG_MESSAGES = {
    "ConsoleOn": "The console is on. Turn it off first: oxctl xbox off",
    "ProgrammerBusy": "The device is busy with another upload or update. Wait for it to finish",
    "LayoutInvalid": "The device's flash layout isn't set up",
    "NotStarted": "The upload was dropped by the device. Run the command again",
    "BadSize": "The device won't take that size. ROMs are 256KB, 512KB or 1MB, "
               "and a Loader or Diag ROM is 256KB",
    "BadOffset": "The upload went past its own end. Run the command again",
    "BadCommand": "The device doesn't support that. Its firmware may be older than this oxctl: "
                  "oxctl prog info shows its protocol version",
    "FlashError": "Writing the device's flash failed",
    "CrcMismatch": "The data didn't arrive intact. Run the command again, "
                   "with the console off for a ROM upload",
    "NotFound": "There's no such entry. oxctl rom list shows the IDs",
    "Protected": "That ROM is in use and can't be changed: the current Loader, System, Diag "
                 "or retail BIOS, or the one the console is running",
    "NoSpace": "There isn't enough free space on the device. oxctl rom list shows what's there, "
               "and oxctl rom delete ID frees space",
    "ConsoleOff": "The console is off. Turn it on first: oxctl xbox power",
    "SmbusError": "The console's SMBus didn't answer",
    "Fragmented": "There's enough free space in total, but not in one run. "
                  "oxctl rom compact SIZE moves entries to make one",
}

class ProgError(LinkError):
    def __init__(self, status, msg):
        super().__init__(msg)
        self.status = status

def rom_compact(link, size):
    t0 = time.time()
    while True:
        moved, left = prog(link, MODE_ROM, ROM_COMPACT, struct.pack("<I", size), timeout=60)
        if moved == 0xFF:
            break
        print(f"moved entry {moved} ({left} to go)")
    print(f"{size // 1024} K free in {time.time() - t0:.1f} s")

def parse_size(t):
    t = t.upper()
    mul = {"K": 1024, "M": 1024 * 1024}.get(t[-1:], 1)
    return int(t.rstrip("KM"), 0) * mul

def cmd_nor(link, a):
    if a.what == "info":
        r = link.request(NOR_INFO)
        print(f"flash {'reachable' if r[0] else 'not reachable'}  ID: {r[1:4].hex(' ').upper()}")
        return
    t0 = time.time()
    if a.what == "read":
        out = bytearray()
        while len(out) < a.len:
            n = min(4096, a.len - len(out))
            out += link.request(NOR_READ, struct.pack("<IH", a.addr + len(out), n), timeout=15)
            print(f"\rread {len(out)}/{a.len}", end="", flush=True)
        print()
        with open(a.file, "wb") as f:
            f.write(out)
        print(f"read {len(out)} bytes from 0x{a.addr:06X} to {a.file} in {time.time() - t0:.1f} s")
    elif a.what == "erase":
        for off in range(0, a.len, 0x10000):
            n = min(0x10000, a.len - off)
            link.request(NOR_ERASE, struct.pack("<II", a.addr + off, n), timeout=15)
        print(f"erased {a.len} bytes at 0x{a.addr:06X} in {time.time() - t0:.1f} s")
    elif a.what == "crc":
        crc = Reader(link.request(NOR_CRC, struct.pack("<II", a.addr, a.len), timeout=15)).u32()
        print(f"CRC {crc:08X} over {a.len} bytes at 0x{a.addr:06X} ({time.time() - t0:.2f} s)")
    elif a.what == "write":
        data = open(a.file, "rb").read()
        if a.addr & 0xFFF:
            raise LinkError("--addr must be a multiple of 4 KB")
        span = (len(data) + 0xFFF) & ~0xFFF
        for off in range(0, span, 0x10000):
            n = min(0x10000, span - off)
            link.request(NOR_ERASE, struct.pack("<II", a.addr + off, n), timeout=15)
            print(f"\rerased {off + n}/{span}", end="", flush=True)
        print()
        for off in range(0, len(data), 4096):
            link.request(NOR_WRITE, struct.pack("<I", a.addr + off) + data[off:off + 4096],
                         timeout=15)
            print(f"\rwritten {min(off + 4096, len(data))}/{len(data)}", end="", flush=True)
        print()
        crc = Reader(link.request(NOR_CRC, struct.pack("<II", a.addr, len(data)),
                                  timeout=15)).u32()
        want = zlib.crc32(data)
        if crc != want:
            raise LinkError(f"verify failed: flash CRC {crc:08X}, file {want:08X}")
        print(f"verified {len(data)} bytes at 0x{a.addr:06X} (CRC {crc:08X}) "
              f"in {time.time() - t0:.1f} s")

def cmd_prog(link, a):
    if a.what == "info":
        f = struct.unpack_from("<H3B3BBBB6BBBBI", prog(link, MODE_CONTROL, CTL_GET_INFO)
                               .ljust(24, bytes(1)))
        entry = lambda v: "-" if v == 0xFF else str(v)
        print(f"protocol     {f[0]}")
        print(f"firmware     {f[1]}.{f[2]}.{f[3]}")
        print(f"FPGA         {f[4]}.{f[5]}.{f[6]}, board {f[7]}")
        print(f"console      {'on' if f[8] else 'off'}, boot flags 0x{f[9]:02X}")
        print("entries      active {} armed {} user {} loader {} system {} diag {}"
              .format(*map(entry, f[10:16])))
        print(f"catalogue    {f[16]} entries, {f[17]} slots, {f[18]} free")
        print(f"flash        {f[19]} bytes")
    elif a.what == "smbus-read":
        r = prog(link, MODE_CONTROL, CTL_SMBUS_READ, bytes([a.args[0], a.args[1], 0, 0]))
        print(f"0x{r[2]:02X}")
    elif a.what == "smbus-write":
        if len(a.args) < 3:
            sys.exit("prog smbus-write: ADDR REG VALUE")
        prog(link, MODE_CONTROL, CTL_SMBUS_WRITE, bytes([a.args[0], a.args[1], a.args[2], 0]))
        print("ok")
    elif a.what == "confirm":
        prog(link, MODE_CONTROL, CTL_CONFIRM)
        print("trial boot confirmed")

CHIP_UPLOAD_TYPES = {"esp32": 5, "fpga": 6}

def cmd_update(link, a):
    data = open(a.file, "rb").read()
    t0 = time.time()
    prog(link, MODE_UPLOAD, UP_BEGIN,
         struct.pack("<BBHI33s", CHIP_UPLOAD_TYPES[a.what], 0, 0, len(data), b""))
    try:
        for off in range(0, len(data), 4092):
            prog(link, MODE_UPLOAD, UP_WRITE, struct.pack("<I", off) + data[off:off + 4092])
            print(f"\rsent {min(off + 4092, len(data))}/{len(data)}", end="", flush=True)
        print()
        prog(link, MODE_UPLOAD, UP_COMMIT, struct.pack("<IIHBB", zlib.crc32(data), 0, 0, 0, 0),
             timeout=60)
    except LinkError:
        try:
            prog(link, MODE_UPLOAD, UP_ABORT)
        except LinkError:
            pass
        raise
    print(f"{a.what} updated in {time.time() - t0:.1f} s"
          + (", the ESP32 restarts" if a.what == "esp32"
             else ", the FPGA reloads and the ESP32 restarts"))

def rom_entries(body):
    for k in range(0, len(body) - ROM_ENTRY.size + 1, ROM_ENTRY.size):
        yield ROM_ENTRY.unpack_from(body, k)

def rom_name(raw):
    return raw.split(b"\0", 1)[0].decode(errors="replace")

def rom_list(link):
    rows, first = [], 0
    while True:
        got = list(rom_entries(prog(link, MODE_ROM, ROM_LIST, bytes([first]))))
        rows += got
        if len(got) < 4096 // ROM_ENTRY.size or not got:
            return rows
        first = got[-1][0] + 1

def rom_upload(link, data, kind, name, flags):
    """Uploads and commits; returns the commit reply."""
    begin = struct.pack("<BBHI33s", UPLOAD_TYPES[kind], 0, 0, len(data), name.encode()[:32])
    try:
        prog(link, MODE_UPLOAD, UP_BEGIN, begin)
    except ProgError as e:
        if e.status != PROG_STATUS.index("Fragmented"):
            raise
        print("==> No free run of that size, moving entries", flush=True)
        rom_compact(link, len(data))
        prog(link, MODE_UPLOAD, UP_BEGIN, begin)
    try:
        for off in range(0, len(data), 4092):
            prog(link, MODE_UPLOAD, UP_WRITE, struct.pack("<I", off) + data[off:off + 4092])
            print(f"\rwritten {min(off + 4092, len(data))}/{len(data)}", end="", flush=True)
        print()
        return prog(link, MODE_UPLOAD, UP_COMMIT,
                    struct.pack("<IIHBB", zlib.crc32(data), 0, 0, flags, 0), timeout=30)
    except LinkError:
        try:
            prog(link, MODE_UPLOAD, UP_ABORT)
        except LinkError:
            pass
        raise

def kd_session(link, com, a):
    """Uploads the BIOS as the power-button ROM, armed for the next boot, in place of the last
    one with its name, reboots the console into it and waits for the kernel's boot break."""
    data = open(a.file, "rb").read()
    off = CONSOLE_STATES.index("off")
    if link.request(CONSOLE_STATE)[0] != off:
        # Flash written while the FPGA serves the console from it doesn't verify
        print("==> Turning the Xbox off", flush=True)
        link.request(SMC_POWER, bytes([0x80]))
        end = time.time() + 15
        while link.request(CONSOLE_STATE)[0] != off:
            if time.time() > end:
                sys.exit("The Xbox didn't turn off")
            time.sleep(0.5)
    for row in rom_list(link):
        if row[1] == ROLES.index("user") and rom_name(row[9]) == a.name:
            prog(link, MODE_ROM, ROM_DELETE, bytes([row[0]]))
    print(f"==> Uploading {a.file} ({len(data)} bytes)", flush=True)
    # Booted once, not the power-button ROM: the boot watch keeps it across its resets
    entry = ROM_ENTRY.unpack_from(rom_upload(link, data, "user", a.name, 0x04))[0]

    print("==> Turning the Xbox on", flush=True)
    link.request(CONSOLE_PRESS, bytes([0]))

    print("==> Waiting for the kernel debugger", flush=True)
    stop = oxkd.probe(com, a.wait)
    if stop is None:
        # The arm was used up by the first boot: arm it again with the reset
        print("==> No answer, booting it again", flush=True)
        prog(link, MODE_CONTROL, CTL_BOOT, bytes([entry, 1]))
        stop = oxkd.probe(com, a.wait)
    if stop is None:
        sys.exit(f"The kernel debugger never answered on {a.com}: check the BIOS is a KD build, "
                 "and the COM port and baud")
    print(f"==> Kernel stopped at its boot break ({stop})", flush=True)

def cmd_kd(link, com, a):
    if a.what == "probe":
        stop = oxkd.probe(com, a.wait)
        if stop is None:
            sys.exit("no answer")
        print(f"stopped ({stop})")
    elif a.what == "kill":
        oxkd.kill(com)
        print("kill sent")
    elif a.what == "debug":
        kd_session(link, com, a)
        link.close()
        oxkd.bridge(com, a.tcp, a.traffic)
    elif a.what == "bridge":
        oxkd.bridge(com, a.tcp, a.traffic)

def cmd_rom(link, a):
    args = a.args
    def need(n, usage, about):
        if len(args) < n:
            sys.exit(f"usage: oxctl rom {a.what} {usage}\n{about}")
    if a.what == "list":
        rows = rom_list(link)
        if not rows:
            print("catalogue empty")
        for (eid, role, bank, flags, size, crc, src, ver, _, name) in rows:
            fl = ",".join(n for b, n in ROM_FLAGS if flags & b)
            print(f"{eid:3}  {ROLES[role] if role < len(ROLES) else role:6}  slot {bank & 0x3F:2}  "
                  f"{size // 1024:5} K  CRC {crc:08X}  {rom_name(name):32} {fl}")
    elif a.what == "upload":
        need(1, "FILE [--name NAME] [--type user|loader|system|diag|retail] [--user] [--boot]",
             "Adds the ROM in FILE to the device. Turn the console off first.")
        data = open(args[0], "rb").read()
        if a.type == "retail" and len(data) > 256 * 1024:
            # Its slot is 256KB: a larger dump has to be the same 256KB repeated
            if data != data[:256 * 1024] * (len(data) // (256 * 1024)):
                sys.exit("a retail BIOS is 256KB: this one doesn't repeat every 256KB")
            data = data[:256 * 1024]
        name = a.name or os.path.splitext(os.path.basename(args[0]))[0]
        flags = (0x01 if a.trial else 0) | (0x02 if a.user else 0) | (0x04 if a.boot else 0)
        t0 = time.time()
        body = rom_upload(link, data, a.type, name, flags)
        e = ROM_ENTRY.unpack_from(body)
        print(f"entry {e[0]}: slot {e[2] & 0x3F}, {e[4] // 1024} K, CRC {e[5]:08X}, "
              f"{time.time() - t0:.1f} s"
              + (", armed on trial" if a.trial else ""))
        if a.reset:
            link.request(SMC_POWER, bytes([0x01]))
            print("console reset")
    elif a.what == "download":
        need(2, "ID|active OUT",
             "Saves ROM entry ID, or the ROM the console is running, to the file OUT.")
        begin = bytes([1, 0]) if args[0] == "active" else bytes([0, int(args[0], 0)])
        size, crc = struct.unpack("<II", prog(link, MODE_DOWNLOAD, DOWN_BEGIN, begin))
        out = bytearray()
        while len(out) < size:
            n = min(4096, size - len(out))
            out += prog(link, MODE_DOWNLOAD, DOWN_READ, struct.pack("<II", len(out), n))
            print(f"\rread {len(out)}/{size}", end="", flush=True)
        print()
        prog(link, MODE_DOWNLOAD, DOWN_END)
        if zlib.crc32(out) != crc:
            raise LinkError(f"download CRC {zlib.crc32(out):08X}, expected {crc:08X}")
        open(args[1], "wb").write(out)
        print(f"{size} bytes to {args[1]} (CRC {crc:08X})")
    elif a.what == "delete":
        need(1, "ID", "Deletes ROM entry ID. oxctl rom list shows the IDs.")
        prog(link, MODE_ROM, ROM_DELETE, bytes([int(args[0], 0)]))
        print("deleted")
    elif a.what == "rename":
        need(2, "ID NAME", "Renames ROM entry ID.")
        prog(link, MODE_ROM, ROM_RENAME, struct.pack("<B33s", int(args[0], 0),
                                                    args[1].encode()[:32]))
        print("renamed")
    elif a.what == "user":
        need(1, "ID|none", "Makes user ROM entry ID the one the power button boots, or none for System.")
        prog(link, MODE_ROM, ROM_SET_USER, bytes([0xFF if args[0] == "none" else int(args[0], 0)]))
        print("power-button ROM set")
    elif a.what == "compact":
        need(1, "SIZE", "Moves ROMs so there's one free run for a ROM of SIZE: 256K, 512K or 1M.")
        rom_compact(link, parse_size(args[0]))
    elif a.what == "boot":
        need(1, "ID [--reset]", "Boots ROM entry ID once, from the next reset, or now with --reset.")
        prog(link, MODE_CONTROL, CTL_BOOT, bytes([int(args[0], 0), 1 if a.reset else 0]))
        print("armed" + (", console reset" if a.reset else " for the next reset"))

def cmd_log(link, a):
    level = LEVELS.index(a.level)
    link.request(LOG_LEVEL, bytes([level]) + (a.tag or "").encode())
    print(f"log level {a.level} for {a.tag or 'all tags'}")

def main():
    p = argparse.ArgumentParser(description="OpenOX PC tool")
    p.add_argument("-p", "--port", default=os.environ.get("OXCTL_PORT"))
    p.add_argument("-b", "--baud", type=int, default=921600)
    p.add_argument("-v", "--verbose", action="store_true", help="also print logs and events")
    sub = p.add_subparsers(dest="group", required=True)
    s = sub.add_parser("sys")
    s.add_argument("what", choices=["ping", "version", "status", "reboot", "heap", "trace"],
                   help="heap: the heap, its history and the tasks. trace start [records], "
                        "trace stop, trace dump: what stays allocated, and where from")
    s.add_argument("args", nargs="*")
    s.add_argument("--elf", default=os.path.join(os.path.dirname(os.path.abspath(__file__)),
                                                 "..", "esp32", "build", "openox.elf"),
                   help="trace dump: the firmware's ELF, for function names")
    s = sub.add_parser("log")
    s.add_argument("op", choices=["level"])
    s.add_argument("level", choices=LEVELS)
    s.add_argument("tag", nargs="?")
    s = sub.add_parser("fpga")
    s.add_argument("what", choices=["status", "id", "probe", "read", "write", "hold", "release"])
    s.add_argument("file", nargs="?")
    s.add_argument("--addr", type=lambda x: int(x, 0), default=0)
    s.add_argument("--len", type=lambda x: int(x, 0), default=0)
    s = sub.add_parser("sio", help="the Super I/O and COM port the console's kernel probes for")
    s.add_argument("what", choices=["status", "on", "off"])
    s = sub.add_parser("smbus")
    s.add_argument("what", choices=["read", "write"])
    s.add_argument("addr", type=lambda x: int(x, 0))
    s.add_argument("reg", type=lambda x: int(x, 0))
    s.add_argument("value", nargs="?", type=lambda x: int(x, 0))
    s.add_argument("--word", action="store_true")
    s = sub.add_parser("xbox")
    s.add_argument("what", choices=["status", "state", "power", "eject", "reset", "cycle", "off"],
                   help="state: off/reset/running from the FPGA; power, eject: press the button")
    s = sub.add_parser("link")
    s.add_argument("what", choices=["info", "probe", "test", "read", "write", "irq"])
    s.add_argument("addr", nargs="?", type=lambda x: int(x, 0), default=0)
    s.add_argument("data", nargs="?")
    s.add_argument("--len", type=lambda x: int(x, 0), default=0)
    s.add_argument("--space", type=int, default=0)
    s.add_argument("--count", type=int, default=200)
    s.add_argument("--mhz", type=float, help="set the link clock first (kept until reboot)")
    s = sub.add_parser("nor")
    s.add_argument("what", choices=["info", "read", "write", "erase", "crc"])
    s.add_argument("file", nargs="?")
    s.add_argument("--addr", type=lambda x: int(x, 0), default=0)
    s.add_argument("--len", type=lambda x: int(x, 0), default=0)
    s = sub.add_parser("prog")
    s.add_argument("what", choices=["info", "smbus-read", "smbus-write", "confirm"])
    s.add_argument("args", nargs="*", type=lambda x: int(x, 0))
    s = sub.add_parser("update")
    s.add_argument("what", choices=["fpga", "esp32"])
    s.add_argument("file")
    s = sub.add_parser("rom")
    s.add_argument("what", choices=["list", "upload", "download", "delete", "rename", "user",
                                    "boot", "compact"])
    s.add_argument("args", nargs="*")
    s.add_argument("--name")
    s.add_argument("--type", choices=list(UPLOAD_TYPES), default="user")
    s.add_argument("--user", action="store_true", help="upload: make it the power-button ROM")
    s.add_argument("--boot", action="store_true", help="upload: boot it from the next reset")
    s.add_argument("--trial", action="store_true",
                   help="upload: a Loader or System, current only once it confirms")
    s.add_argument("--reset", action="store_true", help="boot, upload: reset the console now")
    s = sub.add_parser("usb")
    s.add_argument("what", choices=["start", "stop", "status", "plug", "unplug", "pad"])
    s.add_argument("buttons", nargs="*", help="pad: buttons to hold")
    for axis in ("lx", "ly", "rx", "ry"):
        s.add_argument(f"--{axis}", type=int, default=0, help="pad: stick axis, -32768..32767")
    s = sub.add_parser("bt")
    s.add_argument("what", choices=["status", "pair", "config", "forget"])
    s.add_argument("state", nargs="?", help="pair, config: on or off")
    s = sub.add_parser("monitor")
    s.add_argument("--reset", action="store_true", help="reset the ESP32 after opening")
    s = sub.add_parser("kd", help="the kernel debugger on the console's COM port")
    s.add_argument("what", choices=["debug", "bridge", "probe", "kill"])
    s.add_argument("file", nargs="?", help="debug: the BIOS to run")
    s.add_argument("--com", default=os.environ.get("OXKD_COM"),
                   help="COM port of bridge channel B, or OXKD_COM")
    s.add_argument("--com-baud", type=int, default=115200, help="the FPGA's UART_DIV baud")
    s.add_argument("--tcp", type=int, default=2345, help="debug, bridge: TCP port for lldb")
    s.add_argument("--name", default="kd", help="debug: ROM name, replaced on each run")
    s.add_argument("--wait", type=float, default=20, help="debug, probe: seconds to wait")
    s.add_argument("--traffic", action="store_true", help="debug, bridge: print the RSP traffic")
    a = p.parse_args()

    com = None
    if a.group == "kd":
        if not a.com:
            sys.exit("no COM port: use --com COMx or set OXKD_COM")
        if a.what == "debug" and not a.file:
            sys.exit("kd debug: file required")
        com = oxkd.open_com(a.com, a.com_baud)
        if a.what != "debug":
            try:
                cmd_kd(None, com, a)
            except KeyboardInterrupt:
                pass
            return
    if not a.port:
        sys.exit("no port: use -p COMx or set OXCTL_PORT")

    quiet = not a.verbose and a.group != "monitor"
    show_text = lambda b: print(b.decode(errors="replace"), end="")
    try:
        link = Link(a.port, a.baud,
                    on_log=(lambda s: None) if quiet else None,
                    on_event=(lambda i, d: None) if quiet else None,
                    on_text=(lambda b: None) if quiet else show_text)
    except serial.SerialException:
        sys.exit(f"Can't open {a.port}: it doesn't exist, or another program has it open")
    try:
        if a.group == "kd":
            cmd_kd(link, com, a)
        elif a.group == "sys":
            cmd_sys(link, a)
        elif a.group == "fpga":
            if a.what in ("read", "write") and not a.file:
                sys.exit(f"fpga {a.what}: file required")
            cmd_fpga(link, a)
        elif a.group == "smbus":
            cmd_smbus(link, a)
        elif a.group == "sio":
            cmd_sio(link, a)
        elif a.group == "xbox":
            cmd_xbox(link, a)
        elif a.group == "link":
            cmd_link(link, a)
        elif a.group == "nor":
            if a.what in ("read", "write") and not a.file:
                sys.exit(f"nor {a.what}: file required")
            cmd_nor(link, a)
        elif a.group == "rom":
            cmd_rom(link, a)
        elif a.group == "update":
            cmd_update(link, a)
        elif a.group == "prog":
            if a.what.startswith("smbus") and len(a.args) < 2:
                sys.exit(f"prog {a.what}: ADDR REG required")
            cmd_prog(link, a)
        elif a.group == "log":
            cmd_log(link, a)
        elif a.group == "usb":
            cmd_usb(link, a)
        elif a.group == "bt":
            cmd_bt(link, a)
        elif a.group == "monitor":
            if a.reset:
                link.reset()
            print("monitoring (Ctrl+C to stop)")
            wait_forever()
    except LinkError as e:
        sys.exit(str(e))
    finally:
        link.close()

if __name__ == "__main__":
    main()
