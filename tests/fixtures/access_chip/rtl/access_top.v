module access_top (
    input clk,
    input rst_n,
    input test_mode,
    input [1:0] sel,
    input a,
    input b,
    input [3:0] d,
    output y,
    output z,
    output [3:0] q
);
    access_core u_core (
        .clk(clk), .rst_n(rst_n), .test_mode(test_mode), .sel(sel),
        .a(a), .b(b), .d(d), .y(y), .z(z), .q(q)
    );
endmodule
