// SPI transfers on the flash for the ESP32, while flash_share has granted it. A transfer
// clocks FCMD_LEN + 1 bytes with CS# low: byte i is sent from the buffer and the byte
// received in its place overwrites it. SCK = clk/2, MISO sampled as SCK falls. The 1KB
// buffer is link space 2, the ESP32's while no transfer runs.
`default_nettype none

module flash_cmd (
    input  wire        clk,
    input  wire        grant,
    input  wire        wr,
    input  wire [15:0] addr,
    input  wire [7:0]  wdata,
    output reg  [7:0]  rdata = 8'd0,
    output reg         hit = 1'b0,
    input  wire        b_wr,
    input  wire [9:0]  b_addr,
    output wire [7:0]  b_rdata,
    output reg         spi_cs_n = 1'b1,
    output reg         spi_sck = 1'b0,
    output reg         spi_mosi = 1'b0,
    input  wire        spi_miso
);
    localparam [2:0] S_IDLE = 3'd0, S_LOAD = 3'd1, S_HI = 3'd2, S_LO = 3'd3,
                     S_STORE = 3'd4, S_FETCH = 3'd5;

    reg [9:0] last = 10'd0;
    reg [2:0] state = S_IDLE;
    reg [2:0] nbit = 3'd0;
    reg [7:0] sh = 8'd0;
    reg [9:0] ptr = 10'd0;
    wire      busy = state != S_IDLE;

    reg [7:0] mem [0:1023];
    reg [7:0] mem_q;
    wire       m_we = busy ? state == S_STORE : b_wr;
    wire [9:0] m_a  = busy ? ptr : b_addr;
    wire [7:0] m_d  = busy ? sh : wdata;
    always @(posedge clk) begin
        if (m_we) mem[m_a] <= m_d;
        mem_q <= mem[m_a];
    end
    assign b_rdata = mem_q;

    always @(posedge clk) begin
        if (wr && !busy && addr == 16'h00C6) last[7:0] <= wdata;
        if (wr && !busy && addr == 16'h00C7) last[9:8] <= wdata[1:0];

        if (!grant) begin
            state    <= S_IDLE;
            spi_cs_n <= 1'b1;
            spi_sck  <= 1'b0;
        end else begin
            case (state)
                S_IDLE: if (wr && addr == 16'h00C8 && wdata[0]) begin
                    spi_cs_n <= 1'b0;
                    ptr      <= 10'd0;
                    state    <= S_FETCH;
                end
                S_LOAD: begin
                    sh       <= mem_q;
                    spi_mosi <= mem_q[7];
                    nbit     <= 3'd0;
                    state    <= S_HI;
                end
                S_HI: begin
                    spi_sck <= 1'b1;
                    state   <= S_LO;
                end
                S_LO: begin
                    // The bit out and the bit in share the shift register
                    spi_sck  <= 1'b0;
                    spi_mosi <= sh[6];
                    sh       <= {sh[6:0], spi_miso};
                    nbit     <= nbit + 1'b1;
                    state    <= nbit == 3'd7 ? S_STORE : S_HI;
                end
                S_STORE: begin
                    ptr <= ptr + 1'b1;
                    if (ptr == last) begin
                        spi_cs_n <= 1'b1;
                        state    <= S_IDLE;
                    end else begin
                        state <= S_FETCH;
                    end
                end
                S_FETCH: state <= S_LOAD;
                default: state <= S_IDLE;
            endcase
        end
    end

    // Only FCMD_CTRL reads back
    always @(posedge clk) begin
        hit   <= addr == 16'h00C8;
        rdata <= {7'd0, busy};
    end
endmodule

`default_nettype wire
