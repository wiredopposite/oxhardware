#include "cfg_bus.hpp"

#include <cstring>

#include "board_pins.hpp"
#include "driver/gpio.h"
#include "driver/spi_master.h"
#include "esp_log.h"
#include "esp_rom_sys.h"
#include "esp_timer.h"
#include "freertos/FreeRTOS.h"
#include "freertos/task.h"

namespace CfgBus {
namespace {
const char *Tag = "cfg_bus";

constexpr spi_host_device_t Host = SPI2_HOST;
constexpr int ClockHz = 10 * 1000 * 1000;

constexpr uint8_t CmdJedecId = 0x9F;
constexpr uint8_t CmdWake = 0xAB;

spi_device_handle_t Dev;
bool IsHeld = false;
ResetHandler BeforeReset, AfterReset;
volatile uint32_t ConfigCount;

// Around every CRESET_B low: the FPGA's pins float (with weak pull-ups) until it is
// configured again, so whatever it drives towards the console must let go cleanly first
void ResetStart()
{
    if (const ResetHandler h = BeforeReset) {
        h();
    }
    ConfigCount = ConfigCount + 1;
    gpio_set_level(Pins::FpgaCreset, 0);
}

void ResetEnd()
{
    gpio_set_level(Pins::FpgaCreset, 1);
    if (const ResetHandler h = AfterReset) {
        h();
    }
}
// CPU transfers only (no DMA): freeing a DMA-enabled bus on release disturbs the link's
// DMA channel. The hardware buffer holds 64 bytes, so longer transfers are chunked with
// CS# held low.
constexpr size_t Chunk = 64;
uint8_t TxBuf[MaxXfer];
uint8_t RxBuf[MaxXfer];

void PinsFloat()
{
    const gpio_num_t pins[] = { Pins::CfgSck, Pins::CfgCs, Pins::CfgMosi, Pins::CfgMiso };
    for (gpio_num_t p : pins) {
        gpio_reset_pin(p);
        gpio_set_direction(p, GPIO_MODE_INPUT);
        gpio_set_pull_mode(p, GPIO_FLOATING);
    }
}

void Select(bool on)
{
    gpio_set_level(Pins::CfgCs, on ? 0 : 1);
}

bool Xfer(size_t len)
{
    Select(true);
    esp_err_t err = ESP_OK;
    for (size_t off = 0; off < len && err == ESP_OK; off += Chunk) {
        spi_transaction_t t = {};
        const size_t n = len - off < Chunk ? len - off : Chunk;
        t.length = n * 8;
        t.tx_buffer = TxBuf + off;
        t.rx_buffer = RxBuf + off;
        err = spi_device_polling_transmit(Dev, &t);
    }
    Select(false);
    return err == ESP_OK;
}

bool Simple(uint8_t cmd)
{
    TxBuf[0] = cmd;
    return Xfer(1);
}

bool BusOpen()
{
    gpio_reset_pin(Pins::CfgCs);
    gpio_set_level(Pins::CfgCs, 1);
    gpio_set_direction(Pins::CfgCs, GPIO_MODE_OUTPUT);

    spi_bus_config_t bus = {};
    bus.mosi_io_num = Pins::CfgMosi;
    bus.miso_io_num = Pins::CfgMiso;
    bus.sclk_io_num = Pins::CfgSck;
    bus.quadwp_io_num = -1;
    bus.quadhd_io_num = -1;
    bus.max_transfer_sz = Chunk;
    if (spi_bus_initialize(Host, &bus, SPI_DMA_DISABLED) != ESP_OK) {
        ESP_LOGE(Tag, "spi_bus_initialize failed");
        PinsFloat();
        return false;
    }
    spi_device_interface_config_t dev = {};
    dev.mode = 0;
    dev.clock_speed_hz = ClockHz;
    dev.spics_io_num = -1;
    dev.queue_size = 1;
    spi_bus_add_device(Host, &dev, &Dev);

    Simple(CmdWake);
    esp_rom_delay_us(50);
    return true;
}

void BusClose()
{
    spi_bus_remove_device(Dev);
    spi_bus_free(Host);
    PinsFloat();
}

}

void Init()
{
    // CRESET_B: open-drain, released (the UPduino pulls it up)
    gpio_reset_pin(Pins::FpgaCreset);
    gpio_set_level(Pins::FpgaCreset, 1);
    gpio_set_direction(Pins::FpgaCreset, GPIO_MODE_INPUT_OUTPUT_OD);
    gpio_reset_pin(Pins::FpgaCdone);
    gpio_set_direction(Pins::FpgaCdone, GPIO_MODE_INPUT);
    PinsFloat();
}

bool Cdone()
{
    return gpio_get_level(Pins::FpgaCdone);
}

void OnReset(ResetHandler before, ResetHandler after)
{
    BeforeReset = before;
    AfterReset = after;
}

uint32_t Configs()
{
    return ConfigCount;
}

bool Held()
{
    return IsHeld;
}

bool Hold()
{
    if (IsHeld) {
        return true;
    }
    ResetStart();
    esp_rom_delay_us(1000);
    if (!BusOpen()) {
        ResetEnd();
        return false;
    }
    IsHeld = true;
    return true;
}

int64_t Release(uint32_t timeout_ms)
{
    if (IsHeld) {
        BusClose();
        IsHeld = false;
    }
    const int64_t start = esp_timer_get_time();
    ResetEnd();
    const int64_t end = start + int64_t(timeout_ms) * 1000;
    while (esp_timer_get_time() < end) {
        if (Cdone()) {
            return esp_timer_get_time() - start;
        }
        vTaskDelay(1);
    }
    return -1;
}

uint8_t Probe(uint8_t id[3])
{
    if (IsHeld) {
        return 0xFF;
    }
    ResetStart();
    esp_rom_delay_us(1000);
    const uint8_t idle = uint8_t(gpio_get_level(Pins::CfgCs) |
                                 (gpio_get_level(Pins::CfgSck) << 1) |
                                 (gpio_get_level(Pins::CfgMosi) << 2) |
                                 (gpio_get_level(Pins::CfgMiso) << 3));
    const gpio_num_t outs[] = { Pins::CfgCs, Pins::CfgSck, Pins::CfgMosi };
    for (gpio_num_t p : outs) {
        gpio_set_level(p, p == Pins::CfgCs);
        gpio_set_direction(p, GPIO_MODE_OUTPUT);
    }
    auto byte = [](uint8_t out) {
        uint8_t in = 0;
        for (int b = 7; b >= 0; b--) {
            gpio_set_level(Pins::CfgMosi, (out >> b) & 1);
            esp_rom_delay_us(5);
            gpio_set_level(Pins::CfgSck, 1);
            in = uint8_t((in << 1) | gpio_get_level(Pins::CfgMiso));
            esp_rom_delay_us(5);
            gpio_set_level(Pins::CfgSck, 0);
        }
        return in;
    };
    gpio_set_level(Pins::CfgCs, 0);
    byte(CmdWake);
    gpio_set_level(Pins::CfgCs, 1);
    esp_rom_delay_us(50);
    gpio_set_level(Pins::CfgCs, 0);
    byte(CmdJedecId);
    for (int i = 0; i < 3; i++) {
        id[i] = byte(0);
    }
    gpio_set_level(Pins::CfgCs, 1);
    PinsFloat();
    ResetEnd();
    return idle;
}

bool Transfer(const uint8_t *tx, size_t tx_len, uint8_t *rx, size_t rx_len)
{
    if (!IsHeld || tx_len + rx_len > MaxXfer) {
        return false;
    }
    memcpy(TxBuf, tx, tx_len);
    memset(TxBuf + tx_len, 0, rx_len);
    if (!Xfer(tx_len + rx_len)) {
        return false;
    }
    memcpy(rx, RxBuf + tx_len, rx_len);
    return true;
}

}
