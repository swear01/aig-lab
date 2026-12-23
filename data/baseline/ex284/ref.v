module top(input [15:0] x, output reg [15:0] y);
integer i;
reg [15:0] w;
reg p;
always @* begin
  p = 0;
  for (i = 0; i < 16; i = i + 1) begin
    p = p ^ x[i];
    w[i] = p ? x[15-i] : x[(i+1)%16];
  end
  p = 0;
  for (i = 0; i < 16; i = i + 1) begin
    p = p ^ w[i];
    y[i] = p ? w[(i+2)%16] : w[i];
  end
end
endmodule
