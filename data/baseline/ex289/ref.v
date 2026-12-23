module top(input [15:0] x, output reg [15:0] y);
integer i, s;
reg [15:0] a, b;
wire [3:0] m = ~(x[3:0] ^ x[15:12]);
always @* begin
  a = x;
  for (s = 1; s < 16; s = s * 2) begin
    b = a;
    for (i = 0; i < 16; i = i + 1)
      if ((i & s) == 0 && b[i^1]) begin
        a[i] = b[i+s];
        a[i+s] = b[i];
      end
  end
  if (m[0]) for (i = 0; i < 16; i = i + 1) b[i] = a[i^1]; else b = a;
  if (m[1]) for (i = 0; i < 16; i = i + 1) a[i] = b[i^2]; else a = b;
  if (m[2]) for (i = 0; i < 16; i = i + 1) b[i] = a[i^4]; else b = a;
  if (m[3]) for (i = 0; i < 16; i = i + 1) y[i] = b[i^8]; else y = b;
end
endmodule
