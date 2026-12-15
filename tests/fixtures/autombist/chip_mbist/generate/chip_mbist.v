// MBIST top for chip_mbist, written by `autombist generate mbist.yml`. Do not edit:
// change the spec and generate again.
//
// clk and rst_n are shared by every controller. <controller>_<pin> are a
// controller's test pins, <memory>_<pin> a memory's functional pins.
//   mbist1: ram0, ram1, ram2 (march-c)
//   mbist2: rf0 (march-2rw)

module chip_mbist (
    input  logic clk,
    input  logic rst_n,
    // mbist1
    input  logic mbist1_test_mode,
    input  logic mbist1_bist_start,
    output logic mbist1_bist_done,
    output logic mbist1_bist_fail,
    input  logic ram0_csb,
    input  logic [3:0] ram0_addr,
    input  logic [7:0] ram0_din,
    input  logic ram0_we,
    output logic [7:0] ram0_dout,
    input  logic ram1_csb,
    input  logic [3:0] ram1_addr,
    input  logic [7:0] ram1_din,
    input  logic ram1_we,
    output logic [7:0] ram1_dout,
    input  logic ram2_csb,
    input  logic [3:0] ram2_addr,
    input  logic [7:0] ram2_din,
    input  logic ram2_we,
    output logic [7:0] ram2_dout,
    input  logic mbist1_prog_en,
    input  logic [105:0] mbist1_prog_data,
    input  logic [7:0] mbist1_prog_background,
    input  logic [7:0] mbist1_prog_pause_cycles,
    output logic mbist1_bist_pausing,
    // mbist2
    input  logic mbist2_test_mode,
    input  logic mbist2_bist_start,
    output logic mbist2_bist_done,
    output logic mbist2_bist_fail,
    input  logic rf0_csb,
    input  logic [3:0] rf0_addr,
    input  logic [7:0] rf0_din,
    input  logic rf0_we,
    output logic [7:0] rf0_dout
);

    chip_mbist_mbist1 u_mbist1 (
        .clk(clk),
        .rst_n(rst_n),
        .test_mode(mbist1_test_mode),
        .bist_start(mbist1_bist_start),
        .bist_done(mbist1_bist_done),
        .bist_fail(mbist1_bist_fail),
        .func_csb_ram0(ram0_csb),
        .func_addr_ram0(ram0_addr),
        .func_din_ram0(ram0_din),
        .func_we_ram0(ram0_we),
        .func_dout_ram0(ram0_dout),
        .func_csb_ram1(ram1_csb),
        .func_addr_ram1(ram1_addr),
        .func_din_ram1(ram1_din),
        .func_we_ram1(ram1_we),
        .func_dout_ram1(ram1_dout),
        .func_csb_ram2(ram2_csb),
        .func_addr_ram2(ram2_addr),
        .func_din_ram2(ram2_din),
        .func_we_ram2(ram2_we),
        .func_dout_ram2(ram2_dout),
        .prog_en(mbist1_prog_en),
        .prog_data(mbist1_prog_data),
        .prog_background(mbist1_prog_background),
        .prog_pause_cycles(mbist1_prog_pause_cycles),
        .bist_pausing(mbist1_bist_pausing)
    );

    chip_mbist_mbist2 u_mbist2 (
        .clk(clk),
        .rst_n(rst_n),
        .test_mode(mbist2_test_mode),
        .bist_start(mbist2_bist_start),
        .bist_done(mbist2_bist_done),
        .bist_fail(mbist2_bist_fail),
        .func_csb(rf0_csb),
        .func_addr(rf0_addr),
        .func_din(rf0_din),
        .func_we(rf0_we),
        .func_dout(rf0_dout)
    );

endmodule
