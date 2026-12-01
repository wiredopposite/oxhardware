#include "nor.hpp"

#include <cstdlib>
#include <cstring>

#include "cfg_bus.hpp"
#include "esp_log.h"
#include "esp_timer.h"
#include "fpga_link.hpp"
#include "freertos/FreeRTOS.h"
#include "freertos/semphr.h"
#include "freertos/task.h"

namespace Nor {
namespace {
const char *Tag = "nor";

using FpgaLink::Space;

constexpr uint16_t RegFeatures = 0x0008;
constexpr uint16_t RegFlashCtrl = 0x00C0;     // bit0 REQ, bit1 GRANT
constexpr uint16_t RegFlashMiss = 0x00C1;
constexpr uint16_t RegFcmdLen = 0x00C6;       // bytes - 1, then FCMD_CTRL
constexpr uint16_t RegFcmdCtrl = 0x00C8;      // write bit0 GO, read bit0 BUSY
constexpr uint16_t FeatureFlashCmds = 1u << 10;
constexpr uint8_t CtrlReq = 0x01;
constexpr uint8_t CtrlGrant = 0x02;
constexpr size_t FpgaBuf = 1024;

constexpr uint8_t CmdWriteEnable = 0x06;
constexpr uint8_t CmdReadStatus = 0x05;
constexpr uint8_t CmdRead = 0x03;
constexpr uint8_t CmdPageProgram = 0x02;
constexpr uint8_t CmdErase4k = 0x20;
constexpr uint8_t CmdErase64k = 0xD8;
constexpr uint8_t CmdJedecId = 0x9F;
constexpr uint8_t CmdReleasePowerDown = 0xAB;
constexpr uint8_t StatusBusy = 0x01;

// The FPGA grants the flash once the console has gone 1 ms without reading it; a boot
// reads it for about half a second
constexpr int64_t GrantTimeoutUs = 3 * 1000 * 1000;
constexpr int64_t FcmdTimeoutUs = 100 * 1000;

constexpr uint32_t Sector = 4 * 1024;

SemaphoreHandle_t Lock;
uint32_t ProtectEnd;

class Guard {
public:
    Guard() { xSemaphoreTake(Lock, portMAX_DELAY); }
    ~Guard() { xSemaphoreGive(Lock); }
};

bool HasCmds()
{
    uint8_t f[2];
    return FpgaLink::Read(Space::Regs, RegFeatures, f, sizeof(f)) && f[0] != 0xFF &&
           ((f[0] | f[1] << 8) & FeatureFlashCmds);
}

void Ask(bool want)
{
    const uint8_t v = want ? CtrlReq : 0;
    FpgaLink::Write(Space::Regs, RegFlashCtrl, &v, 1);
}

// One transfer through the FPGA's flash commands: tx goes into its buffer, the transfer
// overwrites each byte with the one received, and rx comes from after tx
bool FpgaTransfer(const uint8_t *tx, size_t tx_len, uint8_t *rx, size_t rx_len)
{
    const size_t n = tx_len + rx_len;
    if (n == 0 || n > FpgaBuf ||
        !FpgaLink::Write(Space::FlashBuf, 0, tx, tx_len)) {
        return false;
    }
    const uint8_t go[3] = { uint8_t(n - 1), uint8_t((n - 1) >> 8), 0x01 };
    if (!FpgaLink::Write(Space::Regs, RegFcmdLen, go, sizeof(go))) {
        return false;
    }
    const int64_t start = esp_timer_get_time();
    for (;;) {
        uint8_t st;
        if (!FpgaLink::Read(Space::Regs, RegFcmdCtrl, &st, 1)) {
            return false;
        }
        if (!(st & 0x01)) {
            break;
        }
        if (esp_timer_get_time() - start > FcmdTimeoutUs) {
            ESP_LOGE(Tag, "FPGA flash transfer timed out");
            return false;
        }
    }
    return rx_len == 0 || FpgaLink::Read(Space::FlashBuf, tx_len, rx, rx_len);
}

using TransferFn = bool (*)(const uint8_t *, size_t, uint8_t *, size_t);

// The flash, either directly with the FPGA held in reset, or through the FPGA's flash
// commands while it runs
class Access {
public:
    Access()
    {
        if (CfgBus::Held()) {
            xfer_ = CfgBus::Transfer;
            max_ = CfgBus::MaxXfer;
            return;
        }
        if (!HasCmds()) {
            ESP_LOGE(Tag, "FPGA design has no flash commands");
            return;
        }
        Ask(true);
        const int64_t start = esp_timer_get_time();
        for (;;) {
            uint8_t st;
            if (FpgaLink::Read(Space::Regs, RegFlashCtrl, &st, 1) && (st & CtrlGrant)) {
                break;
            }
            if (esp_timer_get_time() - start > GrantTimeoutUs) {
                ESP_LOGE(Tag, "FPGA didn't grant the flash");
                Ask(false);
                return;
            }
            vTaskDelay(1);
        }
        xfer_ = FpgaTransfer;
        max_ = FpgaBuf;
        borrowed_ = true;
        // Without LCLK the FPGA's reader never woke the flash after configuration
        const uint8_t wake = CmdReleasePowerDown;
        if (!Xfer(&wake, 1)) {
            ESP_LOGE(Tag, "FPGA flash transfer failed");
        }
    }
    ~Access()
    {
        if (!borrowed_) {
            return;
        }
        WaitReady(3000, true);                 // never hand back a busy flash
        Ask(false);
        uint8_t miss;
        if (FpgaLink::Read(Space::Regs, RegFlashMiss, &miss, 1) && miss != 0) {
            ESP_LOGW(Tag, "console read the flash %u times while it was lent (got 0xFF)", miss);
            const uint8_t zero = 0;
            FpgaLink::Write(Space::Regs, RegFlashMiss, &zero, 1);
        }
    }
    bool Ok() const { return xfer_ != nullptr; }
    bool Held() const { return Ok() && !borrowed_; }

    bool Xfer(const uint8_t *tx, size_t tx_len, uint8_t *rx = nullptr, size_t rx_len = 0)
    {
        return xfer_(tx, tx_len, rx, rx_len);
    }

    bool WaitReady(uint32_t timeout_ms, bool sleep)
    {
        const int64_t end = esp_timer_get_time() + int64_t(timeout_ms) * 1000;
        const uint8_t cmd = CmdReadStatus;
        uint8_t s;
        do {
            if (!Xfer(&cmd, 1, &s, 1)) {
                return false;
            }
            if (!(s & StatusBusy)) {
                return true;
            }
            if (sleep) {
                vTaskDelay(1);
            }
        } while (esp_timer_get_time() < end);
        ESP_LOGE(Tag, "flash busy timeout");
        return false;
    }

    bool ReadId(uint8_t id[3])
    {
        const uint8_t cmd = CmdJedecId;
        return Xfer(&cmd, 1, id, 3);
    }

    bool Read(uint32_t addr, uint8_t *buf, size_t len)
    {
        const size_t chunk = max_ - 4;
        while (len) {
            const size_t n = len < chunk ? len : chunk;
            const uint8_t cmd[4] = { CmdRead, uint8_t(addr >> 16), uint8_t(addr >> 8),
                                     uint8_t(addr) };
            if (!Xfer(cmd, 4, buf, n)) {
                return false;
            }
            buf += n;
            addr += n;
            len -= n;
        }
        return true;
    }

    bool Erase(uint32_t addr, uint32_t len)
    {
        while (len) {
            const bool big = !(addr & 0xFFFF) && len >= 0x10000;
            const uint8_t wren = CmdWriteEnable;
            const uint8_t cmd[4] = { big ? CmdErase64k : CmdErase4k, uint8_t(addr >> 16),
                                     uint8_t(addr >> 8), uint8_t(addr) };
            if (!Xfer(&wren, 1) || !Xfer(cmd, 4) || !WaitReady(big ? 3000 : 1000, true)) {
                return false;
            }
            const uint32_t step = big ? 0x10000 : 0x1000;
            addr += step;
            len -= step;
        }
        return true;
    }

    bool Write(uint32_t addr, const uint8_t *data, size_t len)
    {
        uint8_t page[4 + 256];
        while (len) {
            size_t n = 256 - (addr & 0xFF);
            if (n > len) {
                n = len;
            }
            const uint8_t wren = CmdWriteEnable;
            page[0] = CmdPageProgram;
            page[1] = uint8_t(addr >> 16);
            page[2] = uint8_t(addr >> 8);
            page[3] = uint8_t(addr);
            memcpy(page + 4, data, n);
            if (!Xfer(&wren, 1) || !Xfer(page, 4 + n) || !WaitReady(10, false)) {
                return false;
            }
            addr += n;
            data += n;
            len -= n;
        }
        return true;
    }

    bool Crc32(uint32_t addr, uint32_t len, uint32_t *crc)
    {
        static uint32_t table[256];
        if (!table[1]) {
            for (uint32_t i = 0; i < 256; i++) {
                uint32_t c = i;
                for (int k = 0; k < 8; k++) {
                    c = (c & 1) ? (0xEDB88320u ^ (c >> 1)) : (c >> 1);
                }
                table[i] = c;
            }
        }
        constexpr uint32_t BufSize = 4096;
        static uint8_t *buf = static_cast<uint8_t *>(malloc(BufSize));     // heap, not static DRAM
        if (buf == nullptr) {
            return false;
        }
        uint32_t c = 0xFFFFFFFFu;
        while (len) {
            const uint32_t n = len < BufSize ? len : BufSize;
            if (!Read(addr, buf, n)) {
                return false;
            }
            for (uint32_t i = 0; i < n; i++) {
                c = table[(c ^ buf[i]) & 0xFF] ^ (c >> 8);
            }
            addr += n;
            len -= n;
        }
        *crc = ~c;
        return true;
    }

private:
    TransferFn xfer_ = nullptr;
    size_t max_ = 0;
    bool borrowed_ = false;
};

// The bitstream area ends at the catalogue: parts up to 4MB use the small layout
bool Protected(Access &a, uint32_t addr)
{
    if (a.Held()) {
        return false;           // factory and recovery writes
    }
    if (ProtectEnd == 0) {
        uint8_t id[3];
        if (!a.ReadId(id) || id[2] < 0x14 || id[2] > 0x19) {
            return true;
        }
        ProtectEnd = (1u << id[2]) <= 4 * 1024 * 1024 ? 0x022000 : 0x042000;
    }
    if (addr < ProtectEnd) {
        ESP_LOGW(Tag, "%06lX is in the bitstream area", (unsigned long)addr);
        return true;
    }
    return false;
}

}

void Init()
{
    Lock = xSemaphoreCreateMutex();
}

bool Ready()
{
    return CfgBus::Held() || HasCmds();
}

bool ReadId(uint8_t id[3])
{
    Guard g;
    Access a;
    return a.Ok() && a.ReadId(id);
}

bool Read(uint32_t addr, uint8_t *buf, size_t len)
{
    Guard g;
    Access a;
    return a.Ok() && a.Read(addr, buf, len);
}

namespace {
bool DoErase(uint32_t addr, uint32_t len, bool bitstream)
{
    if ((addr | len) & (Sector - 1)) {
        return false;
    }
    Guard g;
    Access a;
    if (!a.Ok() || (!bitstream && Protected(a, addr))) {
        return false;
    }
    if (!a.Erase(addr, len)) {
        ESP_LOGE(Tag, "erase at %06lX failed", (unsigned long)addr);
        return false;
    }
    return true;
}

bool DoWrite(uint32_t addr, const uint8_t *data, size_t len, bool bitstream)
{
    Guard g;
    Access a;
    if (!a.Ok() || (!bitstream && Protected(a, addr))) {
        return false;
    }
    if (!a.Write(addr, data, len)) {
        ESP_LOGE(Tag, "program at %06lX failed", (unsigned long)addr);
        return false;
    }
    return true;
}

}

bool Erase(uint32_t addr, uint32_t len)
{
    return DoErase(addr, len, false);
}

bool Write(uint32_t addr, const uint8_t *data, size_t len)
{
    return DoWrite(addr, data, len, false);
}

bool EraseBitstream(uint32_t len)
{
    return len <= BitstreamArea && DoErase(0, len, true);
}

bool WriteBitstream(uint32_t addr, const uint8_t *data, size_t len)
{
    return addr <= BitstreamArea && len <= BitstreamArea - addr &&
           DoWrite(addr, data, len, true);
}

bool Crc32(uint32_t addr, uint32_t len, uint32_t *crc)
{
    if (len == 0 || len > 0xFFFFFF) {
        return false;
    }
    Guard g;
    Access a;
    return a.Ok() && a.Crc32(addr, len, crc);
}

}
