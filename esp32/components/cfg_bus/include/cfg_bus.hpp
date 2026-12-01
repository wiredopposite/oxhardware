#pragma once

#include <cstddef>
#include <cstdint>

namespace CfgBus {
void Init();

bool Cdone();
bool Held();
// Counts the times the FPGA has been reset: everything its design kept starts over
uint32_t Configs();

// Called on the holding task: before CRESET_B goes low (Hold, Probe), after it goes high
// again (Release, Probe). The FPGA's design is gone in between.
using ResetHandler = void (*)();
void OnReset(ResetHandler before, ResetHandler after);

bool Hold();
// Releases the bus and CRESET_B; the FPGA reconfigures from flash. Returns the time to
// CDONE high in microseconds, or -1 if it didn't rise within timeout_ms.
int64_t Release(uint32_t timeout_ms = 1000);

// Wiring check: holds the FPGA, returns the undriven levels of the bus pins (bit0 CS,
// 1 SCK, 2 MOSI, 3 MISO) and reads the JEDEC ID by bit-banging. 0xFF if already held.
uint8_t Probe(uint8_t id[3]);

// One SPI transfer on the flash while held: tx_len bytes out, then rx_len bytes in, with
// CS# low throughout. Nor runs the flash commands on it.
inline constexpr size_t MaxXfer = 4096 + 8;
bool Transfer(const uint8_t *tx, size_t tx_len, uint8_t *rx, size_t rx_len);

void RegisterCommands();

}
