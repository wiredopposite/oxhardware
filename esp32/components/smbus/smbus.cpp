#include "smbus.hpp"

#include "esp_log.h"
#include "esp_rom_sys.h"
#include "fpga_link.hpp"
#include "freertos/FreeRTOS.h"
#include "freertos/semphr.h"
#include "freertos/task.h"

namespace Smbus {
namespace {
const char *Tag = "smbus";

using FpgaLink::Space;

constexpr uint16_t RegFeatures = 0x0008;
constexpr uint16_t FeatureSmbus = 1u << 11;
constexpr uint16_t RegCtrl = 0x0300;
constexpr uint16_t RegData = 0x0303;

constexpr uint8_t OpStart = 1;
constexpr uint8_t OpStop = 2;
constexpr uint8_t OpWrite = 3;
constexpr uint8_t OpReadAck = 4;
constexpr uint8_t OpReadNak = 5;
constexpr uint8_t OpRelease = 7;

constexpr uint8_t StBusy = 0x01;
constexpr uint8_t StNak = 0x02;
constexpr uint8_t StLost = 0x04;

// A byte takes about 110us; a start waits for the MCPX's transfer to end. Polls are at
// least 20us apart, so this is over 25ms
constexpr int OpPolls = 1250;
constexpr int Tries = 3;

SemaphoreHandle_t Lock;

enum class Result { Ok, Nak, Lost, Fail };

// Runs one master operation and waits for it
Result Op(uint8_t op, uint8_t *data = nullptr)
{
    if (op == OpWrite && !FpgaLink::Write(Space::Regs, RegData, data, 1)) {
        return Result::Fail;
    }
    if (!FpgaLink::Write(Space::Regs, RegCtrl, &op, 1)) {
        return Result::Fail;
    }
    uint8_t st;
    for (int polls = 0;; polls++) {
        if (!FpgaLink::Read(Space::Regs, RegCtrl, &st, 1) || st == 0xFF) {
            return Result::Fail;
        }
        if (!(st & StBusy)) {
            break;
        }
        if (polls == OpPolls) {
            const uint8_t rel = OpRelease;
            FpgaLink::Write(Space::Regs, RegCtrl, &rel, 1);
            return Result::Fail;
        }
        esp_rom_delay_us(20);
    }
    if (st & StLost) {
        return Result::Lost;
    }
    if (op == OpWrite && (st & StNak)) {
        return Result::Nak;
    }
    if ((op == OpReadAck || op == OpReadNak) &&
        !FpgaLink::Read(Space::Regs, RegData, data, 1)) {
        return Result::Fail;
    }
    return Result::Ok;
}

Result Once(uint8_t addr, const uint8_t *tx, size_t tx_len, uint8_t *rx, size_t rx_len)
{
    uint8_t b = uint8_t(addr << 1);
    Result r = Op(OpStart);
    if (r == Result::Ok) {
        r = Op(OpWrite, &b);
    }
    for (size_t i = 0; r == Result::Ok && i < tx_len; i++) {
        b = tx[i];
        r = Op(OpWrite, &b);
    }
    if (r == Result::Ok && rx_len) {
        b = uint8_t(addr << 1 | 1);
        r = Op(OpStart);
        if (r == Result::Ok) {
            r = Op(OpWrite, &b);
        }
        for (size_t i = 0; r == Result::Ok && i < rx_len; i++) {
            r = Op(i + 1 < rx_len ? OpReadAck : OpReadNak, &rx[i]);
        }
    }
    // Arbitration lost leaves the bus to the other master: no stop
    if (r != Result::Lost && Op(OpStop) != Result::Ok && r == Result::Ok) {
        r = Result::Fail;
    }
    return r;
}

// The MCPX is the other master on the bus, so a transfer that loses arbitration is retried
bool Xfer(uint8_t addr, const uint8_t *tx, size_t tx_len, uint8_t *rx, size_t rx_len)
{
    xSemaphoreTake(Lock, portMAX_DELAY);
    Result r = Result::Fail;
    for (int i = 0; i < Tries; i++) {
        r = Once(addr, tx, tx_len, rx, rx_len);
        if (r == Result::Ok || r == Result::Nak) {
            break;
        }
        vTaskDelay(pdMS_TO_TICKS(2));
    }
    xSemaphoreGive(Lock);
    if (r != Result::Ok) {
        ESP_LOGD(Tag, "0x%02X: %s", addr, r == Result::Nak ? "NAK" : r == Result::Lost ?
                 "arbitration lost" : "failed");
    }
    return r == Result::Ok;
}

}

void Init()
{
    Lock = xSemaphoreCreateMutex();
    uint8_t f[2];
    if (!FpgaLink::Read(Space::Regs, RegFeatures, f, sizeof(f)) || f[0] == 0xFF ||
        !((f[0] | f[1] << 8) & FeatureSmbus)) {
        ESP_LOGW(Tag, "FPGA design has no SMBus master");
    }
}

bool ReadByte(uint8_t addr, uint8_t reg, uint8_t *val)
{
    return Xfer(addr, &reg, 1, val, 1);
}

bool ReadWord(uint8_t addr, uint8_t reg, uint16_t *val)
{
    uint8_t b[2];
    if (!Xfer(addr, &reg, 1, b, 2)) {
        return false;
    }
    *val = uint16_t(b[0] | b[1] << 8);
    return true;
}

bool WriteByte(uint8_t addr, uint8_t reg, uint8_t val)
{
    const uint8_t b[2] = { reg, val };
    return Xfer(addr, b, 2, nullptr, 0);
}

bool WriteWord(uint8_t addr, uint8_t reg, uint16_t val)
{
    const uint8_t b[3] = { reg, uint8_t(val), uint8_t(val >> 8) };
    return Xfer(addr, b, 3, nullptr, 0);
}

bool SmcPower(Power action)
{
    return WriteByte(Addr::Smc, 0x02, uint8_t(action));
}

}
