module top(input [15:0] x, output reg [7:0] y);
always @* y = x[15:8] == 0 ? 8'hff : x[7:0] / x[15:8];
endmodule
