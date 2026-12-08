// Scan shares functional pins: ctl[0] and ctl[1] load two chains, ctl[2] is the scan
// enable (gated with the test mode), q[0] and q[1] unload them. Every shared pin has
// logic of its own to test too.
module share_top (
    input  wire       clk,
    input  wire       rst_n,
    input  wire       test_mode,  // static: also the pin sharing's test mode
    input  wire [2:0] ctl,
    input  wire [3:0] d,
    output wire [3:0] q,
    output wire       p
);
    reg [3:0] r;
    reg [1:0] s;

    always @(posedge clk or negedge rst_n)
        if (!rst_n) begin
            r <= 4'd0;
            s <= 2'd0;
        end else begin
            r <= test_mode ? (d ^ {4{ctl[0]}}) : {r[2:0], ctl[1]};
            s <= {ctl[1] & r[3], ^r ^ ctl[2]};
        end
    assign q = r ^ {4{s[0]}};
    assign p = (s[1] & ctl[0]) | (ctl[2] & d[0]) | (ctl[1] & ~d[1]);
endmodule
