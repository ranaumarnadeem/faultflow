// A chip with inout pads: a 1-bit pad and a 2-bit data bus, each driven by the chip through a
// tri-state driver (the standard `assign io = oe ? v : 1'bz;`) and read back into the registers,
// so a tester that drives a pad while the chip's own driver is off reaches the core.
module access_top (
    input clk,
    input rst_n,
    input [3:0] d,
    input oe,
    inout pad,
    inout [1:0] dq,
    output y,
    output [3:0] q
);
    reg [3:0] r;

    always @(posedge clk or negedge rst_n) begin
        if (!rst_n)
            r <= 4'b0000;
        else
            r <= {dq, pad, d[0]} ^ d;
    end

    assign pad = oe ? r[0] : 1'bz;
    assign dq = oe ? r[2:1] : 2'bzz;
    assign y = ^r;
    assign q = r;
endmodule
