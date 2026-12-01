#pragma once

// FPGA interrupts. One task reads and clears IRQ_STATUS and notifies the tasks waiting on
// those bits, which then read whatever state they need.

#include <cstdint>

#include "freertos/FreeRTOS.h"
#include "freertos/task.h"

namespace FpgaSvc {
namespace Irq {
inline constexpr uint16_t LrstAssert = 1u << 0;
inline constexpr uint16_t LrstDeassert = 1u << 1;
inline constexpr uint16_t BankSwapped = 1u << 2;
inline constexpr uint16_t Usb = 1u << 3;
inline constexpr uint16_t Iotrap = 1u << 4;
inline constexpr uint16_t MbxRx = 1u << 5;
inline constexpr uint16_t ComRx = 1u << 6;
inline constexpr uint16_t Error = 1u << 7;
inline constexpr uint16_t ConsolePower = 1u << 8;
inline constexpr uint16_t FlashEmu = 1u << 10;
inline constexpr uint16_t BootCtl = 1u << 11;
}

void Start();

void Notify(uint16_t mask, TaskHandle_t task);

struct Stats {
    uint32_t Interrupts;
    uint32_t Spurious;
    uint32_t Bits[16];
};
void GetStats(Stats &s);

// Once everything has set the FPGA up: from then on, a reload restarts the ESP32
void MarkConfigured();

}
