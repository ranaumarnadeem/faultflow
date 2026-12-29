// The memory for simulation: inputs taken on the rising clock edge, the write and the
// read done on the falling one. BAD_ROW: an address whose bits all read 0 (32: none).
// BAD_BIT: a data bit that reads 0 at every address (9: none).
module spare_8x16 (clk0, csb0, web0, spare_wen0, addr0, din0, dout0);
    parameter DATA_WIDTH = 9;
    parameter ADDR_WIDTH = 5;
    parameter BAD_ROW = 32;
    parameter BAD_BIT = 9;
    input                       clk0;
    input                       csb0;
    input                       web0;
    input                       spare_wen0;
    input      [ADDR_WIDTH-1:0] addr0;
    input      [DATA_WIDTH-1:0] din0;
    output reg [DATA_WIDTH-1:0] dout0;

    reg [DATA_WIDTH-1:0] mem [0:(1 << ADDR_WIDTH)-1];
    reg                  csb, web, spare_wen;
    reg [ADDR_WIDTH-1:0] addr;
    reg [DATA_WIDTH-1:0] din;
    always @(posedge clk0) begin
        csb <= csb0;
        web <= web0;
        spare_wen <= spare_wen0;
        addr <= addr0;
        din <= din0;
    end
    always @(negedge clk0) begin
        if (!csb && !web) begin
            mem[addr][7:0] <= din[7:0];
            if (spare_wen) mem[addr][8] <= din[8];
        end
        if (!csb && web)
            dout0 <= (addr == BAD_ROW) ? 9'b0 : mem[addr] & ~(10'b1 << BAD_BIT);
    end
endmodule
