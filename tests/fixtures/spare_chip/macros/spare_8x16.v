// The memory's ports, as OpenRAM compiles them: its parameters count the spares.
// Read with `read_verilog -lib`.
(* blackbox *)
module spare_8x16 (clk0, csb0, web0, spare_wen0, addr0, din0, dout0);
    parameter DATA_WIDTH = 9;
    parameter ADDR_WIDTH = 5;
    input                   clk0;
    input                   csb0;
    input                   web0;
    input                   spare_wen0;
    input  [ADDR_WIDTH-1:0] addr0;
    input  [DATA_WIDTH-1:0] din0;
    output [DATA_WIDTH-1:0] dout0;
endmodule
