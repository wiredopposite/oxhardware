# Prototype board

Notes for bringing up the first custom board (ESP32-MINI-1U, iCE40UP5K, BY25Q64ES), compared with the UPduino and ESP32-PICO-DevKitM-2 bench setup. Nothing here is implemented yet.

## Hardware differences that need code changes

### Power and eject buttons go through Q1

Q1 (SMUN5211, two NPN transistors with built-in base resistors) pulls the console's switch line low when its input is high. The polarity is inverted from the bench setup, where the ESP32 pins pull the line low themselves, open-drain.

- **Power:** IO25 drives Q1 pin 5. Press = drive high, release = drive low. Use a push-pull output, not open-drain.
- **Eject:** TCA9536 P1 drives Q1 pin 2. Press = P1 high, release = P1 low.
- Q1's base pull-downs keep both released while the pins are still inputs, at reset and while the TCA9536 starts up.
- IO25 isn't a strapping pin, so an ESP32 reset can't press power. It's an RTC pin, so hold it low through light sleep.

### TCA9536 GPIO expander (U4, I2C address 0x41)

It's on the HD I2C bus (SDA IO32, SCL IO33), powered from +3V3_AON.

| Pin | Signal |
|---|---|
| P0 | HD_LED |
| P1 | Eject button, through Q1 (active high) |
| P2 | LCD backlight / red LED (on/off only, no PWM) |
| P3 | LCD reset / green LED |

- It needs a small driver: set the output register, then the config register (all pins start as inputs).
- The bus pull-ups (R18, R19) are on +3V3_AON, so U4 is reachable while the console is off. The power button no longer depends on that bus.
- With the HD board attached and the console off, the HD board's rail is dead and its 2k pull-ups load the bus. Don't rely on the bus then.

### Console 3.3V sense goes through Q4

The console's +3V3 drives Q4's gate (R34 10k, R35 100k). Q4's drain is `LPC_PWR_DETECT#`, pulled up to the board's +3V3 by R36, and goes to FPGA pin 34.

- **Low = console 3.3V present.** It's active-low now; on the UPduino `v33_sense` is active-high.
- Invert `v33_sense` in the gateware for this board.

### LFRAME# gate

There's a single gate pin (FPGA pin 6, Q3, 1k pull-down R27) instead of the four paralleled pins on the UPduino. Keep R27 at 1k; it keeps Q3 off while the FPGA is unconfigured.

### D0

There's no D0 pin on this board. On a 1.0 to 1.5, D0 is tied to ground on the console, so the TSOP fallback isn't available. Letting the FPGA drive and release D0 is a possible later addition.

## Gateware

- **Pin file:** use the prototype pinout (it matches the netlist). It placed on all 12 seeds, with LCLK at 36.6–38.3MHz against the 34MHz needed.
- **Clock:** the 12MHz oscillator is on pin 35, so use `SB_PLL40_PAD` instead of `SB_PLL40_CORE`. The two-output PLL can't be used, since pin 37 is SMBus SDA.
- **UART:** the net names follow the CP2105's side. FPGA pin 26 is the FPGA's TX, pin 25 its RX.
- **Flash wake gap:** `spi_stream.v` waits 3µs (120 clocks, 8-bit counter) after `0xAB`. The BY25Q64ES needs up to 18µs (85°C grade) or 50µs (higher grades). Make it about 20µs or more and widen the counter. The ESP32's `cfg_bus` already waits 50µs.
- **Quad flash:** IO2 and IO3 are wired (FPGA pins 13 and 18), so `0xEB` quad reads become possible. The factory QE bit is 0, so it has to be set first.

## ESP32 firmware

### Pin map

`board_pins.hpp` is for the PICO module and uses GPIO20 and GPIO8, which the MINI-1 doesn't have. This board needs its own pin set.

| Function | Pin |
|---|---|
| Link SCK / MOSI / MISO / CS | IO18 / IO23 / IO19 / IO5 (VSPI) |
| Link IRQ | I34 |
| Config SCK / CS / MOSI / MISO | IO26 / IO13 / IO27 / I35 |
| FPGA CRESET# / CDONE | IO22 / IO21 |
| Power button (via Q1) | IO25 |
| HD I2C SDA / SCL | IO32 / IO33 |
| HD_INT | I37 (100k pull-up to AON) |
| J3 SPI SCK / MOSI / MISO | IO2 / IO15 / I38 |
| LCD CS / LCD DC | IO14 / IO12 |
| SD CS / blue LED | IO10 |
| NeoPixel J5 / J4 | IO9 / IO4 |
| CP2105 UART | TXD0 / RXD0 |
| Free | I36, I39 |

### Switched FPGA domain

On a 1.0 to 1.5, U11 switches +3V3 off whenever the console is off: FPGA, flash, CP2105, 12MHz oscillator, 1.2V LDO, J3. The ESP32 and U4 stay on +3V3_AON.

- **Every console power-on is a cold FPGA configure.** The ESP32 has to re-arm the FPGA (banks, armed boot) before LRESET# releases.
- **Reload detection must not restart the ESP32,** or every power-on drops Bluetooth. Set the FPGA up again in place.
- **Telling the FPGA side's state:**
  - CDONE high: configured.
  - CDONE low, link IRQ high (R7 pulls up to switched +3V3): powered, not configured.
  - Both low: no power.
- **Pins into the unpowered domain** must be inputs or driven low while it's off, or they back-power it:
  - CRESET IO22; config IO26, IO13, IO27; link IO5, IO18, IO19, IO23;
  - TXD0;
  - J3: IO2, IO10, IO12, IO14, IO15, and TCA9536 P2/P3;
  - NeoPixels IO4, IO9 (their 5V is off);
  - TCA9536 P0 (HD_LED).
  - HD_INT reads low while the HD board is off; ignore it until the HD board answers on the bus.
- **No flash access with the console off and no USB,** so no ROM uploads over Wi-Fi then.
- **On a 1.6,** 5V standby keeps the whole board powered and the NeoPixels lit. Send black instead of releasing the pins.

### Console-off power

Wi-Fi off, BLE scanning in short windows, light sleep in between. The 2×100µF on standby only covers short TX spikes, so the average has to fit the standby budget.

## Measure on the prototype

- How much the Xbox's 3.3V standby can supply, unloaded and then with the board running Bluetooth.
- FPGA configure time from cold against the Xbox's first flash read.
- Repeated cold power-ups with CDONE checked each time. The BY25Q64ES datasheet lists tVSL as 370–400ms, which may be a typo; if it's real, the FPGA's first read may come too early.

## Optional prototype extras

- An unfitted 0Ω from +3V3_AON to +3V3, as the fallback if cold configure is too slow (lift U11, fit the 0Ω).
- Pads around FB1 big enough for wires, to measure standby current.
- Test pads on the rails and on IO0 and EN.

## Checks the netlist can't show

- KiCad ERC and DRC.
- U1's footprint against Boya's package drawing.
- A +3V3 cap right at the CP2105's pins 6 and 7.
- The NeoPixels' 3.3V data on 5V supply: SK6812 or WS2812B-V5 accept it.
- Antenna placement for the U.FL module inside the metal case.
- J3 and J6/J9 pinouts against the LCD/SD board and the harness.

## For the production board

- Move R18 and R19 to the switched +3V3, so nothing leaks into the HD board's dead rail (about 1.6mA now).
- If U1 moves to a WSON 6×5 or SOIC-8 footprint, the 8MB W25Q64JV fits. Otherwise a 4MB part; the firmware already handles 4MB.
- 0402 parts for more room.
