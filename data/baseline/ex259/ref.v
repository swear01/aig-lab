module top(input [15:0] x, output reg [15:0] y);
always @* y = x[7:0] * x[15:8];
endmodule
