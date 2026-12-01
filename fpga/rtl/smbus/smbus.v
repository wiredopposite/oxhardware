// The console's SMBus: a byte-level master for the ESP32, and a capture of the transfers
// to one address.
//
// Master: SMB_CTRL commands 1 start (or repeated start), 2 stop, 3 write SMB_DATA,
// 4 read and ACK, 5 read and NAK, 7 release the lines. Each runs in quarters of Q clocks,
// about 80kHz at 24MHz. A start waits until the bus is free. Sending a 1 while the bus
// has a 0 loses arbitration: the lines are released and LOST is set. The capture leaves
// out the master's own transfers.
//
// Capture: 512 entries in space 4, entry i at 2i: the flags, then the byte. Flags bit 0
// an address byte, bit 1 not acknowledged. CAP_COUNT counts the entries written; reading
// its low byte latches the high one.
`default_nettype none

module smbus #(
    parameter integer Q = 60
) (
    input  wire        clk,
    input  wire        wr,
    input  wire [15:0] addr,
    input  wire [7:0]  wdata,
    output reg  [7:0]  rdata = 8'd0,
    output reg         hit = 1'b0,
    input  wire [9:0]  s_addr,
    output wire [7:0]  s_rdata,
    input  wire        sda_in,
    input  wire        scl_in,
    output reg         sda_lo = 1'b0,
    output reg         scl_lo = 1'b0
);
    // Synchronised, and a line only changes once it has read the same for 3 clocks
    reg [4:0] sda_s = 5'h1F, scl_s = 5'h1F;
    reg       sda = 1'b1, scl = 1'b1, sda_d = 1'b1, scl_d = 1'b1;
    always @(posedge clk) begin
        sda_s <= {sda_s[3:0], sda_in};
        scl_s <= {scl_s[3:0], scl_in};
        if (sda_s[4:2] == 3'b000 || sda_s[4:2] == 3'b111) sda <= sda_s[4];
        if (scl_s[4:2] == 3'b000 || scl_s[4:2] == 3'b111) scl <= scl_s[4];
        sda_d <= sda;
        scl_d <= scl;
    end
    wire scl_rise = scl && !scl_d;
    wire start    = scl && scl_d && !sda && sda_d;
    wire stop     = scl && scl_d && sda && !sda_d;

    // Quarter-bit tick, and the bus taken from a start until a stop, or until both lines
    // have been high for 64 quarters (longer than any high time inside a transfer)
    reg [5:0] q = 6'd0;
    wire      tick = q == Q - 1;
    reg [6:0] hi_cnt = 7'd0;
    reg       taken = 1'b0;
    always @(posedge clk) begin
        q <= tick ? 6'd0 : q + 1'b1;
        if (!sda || !scl)               hi_cnt <= 7'd0;
        else if (tick && !hi_cnt[6])    hi_cnt <= hi_cnt + 1'b1;
        if (start)                      taken <= 1'b1;
        else if (stop || hi_cnt[6])     taken <= 1'b0;
    end

    // Master
    localparam [1:0] M_IDLE = 2'd0, M_START = 2'd1, M_BIT = 2'd2, M_STOP = 2'd3;
    reg [1:0] m_st = M_IDLE;
    reg [1:0] m_ph = 2'd0;
    reg [8:0] m_sh = 9'h1FF;            // out: the byte then the ACK bit; in: what the bus had
    reg [3:0] m_bit = 4'd0;
    reg       m_rx = 1'b0;
    reg       m_own = 1'b0;             // between our start and stop
    reg       f_nak = 1'b0, f_lost = 1'b0;
    reg [7:0] data = 8'd0;
    wire      m_busy = m_st != M_IDLE;

    always @(posedge clk) begin
        if (wr && addr == 16'h0303 && !m_busy) data <= wdata;
        if (wr && addr == 16'h0300 && wdata[2:0] == 3'd7) begin
            sda_lo <= 1'b0;
            scl_lo <= 1'b0;
            m_own  <= 1'b0;
            m_st   <= M_IDLE;
        end else if (wr && addr == 16'h0300 && !m_busy) begin
            m_ph  <= 2'd0;
            m_bit <= 4'd0;
            m_rx  <= wdata[2];
            case (wdata[2:0])
                3'd1: begin f_lost <= 1'b0; m_st <= M_START; end
                3'd2: m_st <= M_STOP;
                3'd3: begin m_sh <= {data, 1'b1}; f_nak <= 1'b0; m_st <= M_BIT; end
                3'd4: begin m_sh <= 9'h1FE; m_st <= M_BIT; end
                3'd5: begin m_sh <= 9'h1FF; m_st <= M_BIT; end
                default: ;
            endcase
        end else if (tick) begin
            case (m_st)
                M_START: case (m_ph)
                    // A first start waits for a free bus; a repeated one is ours already
                    2'd0: if (m_own || !taken) begin sda_lo <= 1'b0; m_ph <= 2'd1; end
                    2'd1: begin scl_lo <= 1'b0; if (scl) m_ph <= 2'd2; end
                    2'd2: begin sda_lo <= 1'b1; m_own <= 1'b1; m_ph <= 2'd3; end
                    2'd3: begin scl_lo <= 1'b1; m_st <= M_IDLE; end
                endcase
                M_BIT: case (m_ph)
                    2'd0: begin sda_lo <= !m_sh[8]; m_ph <= 2'd1; end
                    2'd1: begin scl_lo <= 1'b0; if (scl) m_ph <= 2'd2; end
                    2'd2: begin
                        // Sent a 1 but the bus has a 0: another master won
                        if (m_sh[8] && !sda && !m_rx && m_bit != 4'd8) begin
                            f_lost <= 1'b1;
                            sda_lo <= 1'b0;
                            scl_lo <= 1'b0;
                            m_own  <= 1'b0;
                            m_st   <= M_IDLE;
                        end else begin
                            m_sh <= {m_sh[7:0], sda};
                            m_ph <= 2'd3;
                        end
                    end
                    2'd3: begin
                        scl_lo <= 1'b1;
                        m_bit  <= m_bit + 1'b1;
                        m_ph   <= 2'd0;
                        if (m_bit == 4'd8) begin
                            data  <= m_sh[8:1];
                            f_nak <= m_sh[0];
                            m_st  <= M_IDLE;
                        end
                    end
                endcase
                M_STOP: case (m_ph)
                    2'd0: begin sda_lo <= 1'b1; m_ph <= 2'd1; end
                    2'd1: begin scl_lo <= 1'b0; if (scl) m_ph <= 2'd2; end
                    2'd2: begin sda_lo <= 1'b0; m_own <= 1'b0; m_ph <= 2'd3; end
                    2'd3: m_st <= M_IDLE;
                endcase
                default: ;
            endcase
        end
    end

    // Capture
    reg [7:0]  snf_addr = 8'h00;        // bit 7 on, bits 6:0 the address
    reg [11:0] cap_cnt = 12'd0;
    reg [3:0]  cap_hi = 4'd0;
    reg [3:0]  nbit = 4'd0;             // rises since the byte started; the 9th is the ACK
    reg [7:0]  sh = 8'd0;
    reg        first = 1'b0, was_first = 1'b0, cap_on = 1'b0;

    reg [15:0] cap [0:511];
    reg [15:0] cap_q;
    wire       cap_we = scl_rise && nbit == 4'd8 && cap_on;
    always @(posedge clk) begin
        if (cap_we) cap[cap_cnt[8:0]] <= {sh, 6'd0, sda, was_first};
        cap_q <= cap[s_addr[9:1]];
    end
    assign s_rdata = s_addr[0] ? cap_q[15:8] : cap_q[7:0];

    always @(posedge clk) begin
        if (wr && addr == 16'h0309) snf_addr <= wdata;
        if (start) begin
            nbit   <= 4'd0;
            first  <= 1'b1;
            cap_on <= 1'b0;
        end else if (stop) begin
            first  <= 1'b0;
            cap_on <= 1'b0;
        end else if (scl_rise) begin
            if (nbit != 4'd8) sh <= {sh[6:0], sda};
            nbit <= nbit == 4'd8 ? 4'd0 : nbit + 1'b1;
            if (nbit == 4'd7) begin
                // The byte is complete, sh[6:0] and sda; for an address sh[6:0] is it
                was_first <= first;
                first     <= 1'b0;
                if (first) cap_on <= !m_own && snf_addr[7] && sh[6:0] == snf_addr[6:0];
            end
            if (cap_we) cap_cnt <= cap_cnt + 1'b1;
        end
    end

    always @(posedge clk) begin
        hit <= 1'b1;
        case (addr)
            16'h0300: rdata <= {4'd0, taken, f_lost, f_nak, m_busy};
            16'h0303: rdata <= data;
            16'h0309: rdata <= snf_addr;
            16'h030A: begin rdata <= cap_cnt[7:0]; cap_hi <= cap_cnt[11:8]; end
            16'h030B: rdata <= {4'd0, cap_hi};
            default: begin rdata <= 8'h00; hit <= 1'b0; end
        endcase
    end
endmodule

`default_nettype wire
