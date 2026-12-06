// The logic the static controls steer: test_mode (1 bit) and sel (2 bits) are chip
// inputs that stay put during a test.
module access_core (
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
    reg [3:0] r;
    reg s;
    always @(posedge clk or negedge rst_n) begin
        if (!rst_n) begin
            r <= 4'd0;
            s <= 1'b0;
        end else begin
            r <= test_mode ? (d ^ {4{a}}) : {r[2:0], b};
            s <= (sel == 2'd2) ? &r : |r;
        end
    end
    assign q = r;
    assign y = test_mode & s;
    assign z = sel[1] ? a : b;
endmodule
