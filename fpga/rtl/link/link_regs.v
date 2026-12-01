`default_nettype none

// The release version, from the Makefile's VERSION
`ifndef OX_VERSION_MAJOR
`define OX_VERSION_MAJOR 0
`endif
`ifndef OX_VERSION_MINOR
`define OX_VERSION_MINOR 0
`endif
`ifndef OX_VERSION_PATCH
`define OX_VERSION_PATCH 0
`endif

module link_regs #(
    parameter [7:0]  VER_MAJOR = `OX_VERSION_MAJOR,
    parameter [7:0]  VER_MINOR = `OX_VERSION_MINOR,
    parameter [7:0]  VER_PATCH = `OX_VERSION_PATCH,
    parameter [7:0]  BOARD_ID  = 8'd0,
    parameter [15:0] FEATURES  = 16'h0000
) (
    input  wire        clk,
    input  wire        wr,
    input  wire [15:0] addr,
    input  wire [7:0]  wdata,
    output reg  [7:0]  rdata = 8'd0,
    input  wire        lreset_n,
    input  wire        lclk_running,
    input  wire        served_pulse,
    input  wire        armed
);
    reg [7:0]  reset_count = 8'd0;
    reg        lreset_q = 1'b0;
    reg        served_any = 1'b0;
    // Set by the ESP32 once it has set the FPGA up, so a reload shows
    reg        configured = 1'b0;

    always @(posedge clk) begin
        lreset_q <= lreset_n;
        if (wr && addr == 16'h0021) configured <= wdata[4];
        if (lreset_q && !lreset_n) begin
            reset_count <= reset_count + 1'b1;
            served_any  <= 1'b0;
        end else if (served_pulse) begin
            served_any <= 1'b1;
        end
    end

    always @(posedge clk) begin
        case (addr)
            16'h0000: rdata <= "O";
            16'h0001: rdata <= "X";
            16'h0002: rdata <= "F";
            16'h0003: rdata <= "G";
            16'h0004: rdata <= VER_MAJOR;
            16'h0005: rdata <= VER_MINOR;
            16'h0006: rdata <= VER_PATCH;
            16'h0007: rdata <= BOARD_ID;
            16'h0008: rdata <= FEATURES[7:0];
            16'h0009: rdata <= FEATURES[15:8];
            16'h0021: rdata <= {3'd0, configured, armed, served_any, lclk_running, lreset_n};
            16'h0024: rdata <= reset_count;
            default:  rdata <= 8'd0;
        endcase
    end
endmodule

`default_nettype wire
