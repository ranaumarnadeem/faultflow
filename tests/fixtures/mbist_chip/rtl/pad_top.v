// One memory behind one TAP with the chip's static control and a boundary
// register. The memory's read data leaves through core's register, which has an
// async reset, so no unknown value reaches a pin by logic alone.
module pad_top (
    input  wire       clk,
    input  wire       rst_n,
    input  wire       test_mode,  // a static control: inverts the read data
    input  wire       en,
    input  wire       we,
    input  wire [3:0] addr,
    input  wire [7:0] wdata,
    output wire [7:0] rdata
);
    wire [7:0] q;

    core u_core (
        .clk(clk), .rst_n(rst_n), .en(en), .we(we), .addr(addr), .wdata(wdata),
        .rdata_q(q)
    );
    assign rdata = test_mode ? ~q : q;
endmodule
