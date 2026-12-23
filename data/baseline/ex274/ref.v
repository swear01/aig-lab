module top(input [15:0] x, output reg [31:0] y);
always @* y = x * x;
endmodule
