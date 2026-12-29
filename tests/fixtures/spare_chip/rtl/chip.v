// A chip around one memory of 16 words of 8 bits that is wider than that, as OpenRAM
// compiles one with spares: address 16 is a spare row, data bit 8 a spare column, and
// spare_wen0 its write enable. The chip uses none of them.
module spare_top (
    input  wire       clk,
    input  wire       rst_n,
    input  wire       en,
    input  wire       we,
    input  wire [3:0] addr,
    input  wire [7:0] wdata,
    output reg  [7:0] rdata_q
);
    wire [8:0] dout;
    spare_8x16 u_mem (
        .clk0      (clk),
        .csb0      (~en),
        .web0      (~we),
        .spare_wen0(1'b0),
        .addr0     ({1'b0, addr}),
        .din0      ({1'b0, wdata}),
        .dout0     (dout)
    );
    always @(posedge clk or negedge rst_n)
        if (!rst_n) rdata_q <= 8'h00;
        else        rdata_q <= dout[7:0];
endmodule
