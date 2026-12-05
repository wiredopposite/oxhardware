// spi_stream against the flash model with an access pattern like a decompressor's:
// mostly sequential, short jumps back and ahead, repeats and the odd far jump.
`timescale 1ns/1ps
module tb_spi_stream_fuzz;
    reg clk = 0;
    always #15 clk = ~clk;

    reg         rst = 1;
    reg         req = 0;
    reg  [23:0] req_addr = 0;
    wire        ack;
    wire [7:0]  ack_data;
    wire        cs_n, sck, mosi, miso;

    spi_stream dut (
        .clk(clk), .rst(rst), .park(1'b0), .parked(),
        .req(req), .req_addr(req_addr), .ack(ack), .ack_data(ack_data), .restarted(),
        .spi_cs_n(cs_n), .spi_sck(sck), .spi_mosi(mosi), .spi_miso(miso)
    );
    spi_flash_model flash (.cs_n(cs_n), .sck(sck), .mosi(mosi), .miso(miso));

    integer i, n, errors = 0, seed = 1, gap, r;
    reg [23:0] a;
    reg [7:0]  got;

    initial begin
        for (i = 0; i < 65536; i = i + 1) flash.mem[i] = $random(seed);
        repeat (20) @(posedge clk);
        rst <= 0;
        repeat (400) @(posedge clk);
        a = 24'h001000;
        for (n = 0; n < 200000; n = n + 1) begin
            r = $unsigned($random(seed)) % 100;
            if      (r < 70) a = a + 1;
            else if (r < 80) a = a - ($unsigned($random(seed)) % 16);
            else if (r < 88) a = a + ($unsigned($random(seed)) % 12);
            else if (r < 96) a = a;
            else             a = 24'h000400 + ($unsigned($random(seed)) % 24'h00F000);
            a[23:16] = 0;
            req_addr <= a;
            req <= 1;
            @(posedge clk);
            while (!ack) @(posedge clk);
            got = ack_data;
            req <= 0;
            if (got !== flash.mem[a]) begin
                errors = errors + 1;
                if (errors <= 20)
                    $display("ERR n=%0d addr=%h got=%h want=%h", n, a, got, flash.mem[a]);
            end
            gap = 3 + $unsigned($random(seed)) % 12;
            repeat (gap) @(posedge clk);
        end
        $display("DONE %0d reads, %0d errors", n, errors);
        $finish;
    end
endmodule
