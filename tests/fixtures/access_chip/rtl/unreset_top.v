// An output that comes from a flop nothing resets: its value is unknown during a JTAG
// program, so a boundary register that captures it can't be graded two-valued.
module access_top (
    input clk,
    input rst_n,
    input a,
    input b,
    output y,
    output z
);
    reg s;
    reg r;
    always @(posedge clk) s <= a;
    always @(posedge clk or negedge rst_n)
        if (!rst_n)
            r <= 1'b0;
        else
            r <= b;
    assign y = s ^ b;
    assign z = r & a;
endmodule
