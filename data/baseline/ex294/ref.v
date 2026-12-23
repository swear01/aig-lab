module top(input [15:0] x, output reg [15:0] y);
wire [3:0] lo = x[3:0], hi = x[15:12], mix = lo ^ hi;
wire [31:0] d = {x, x};
wire [31:0] l = d << lo, r = d >> hi, k = d << mix;
wire [15:0] m = (l[31:16] ^ r[15:0]) | k[31:16];
always @* y = m ^ (~{m[0], m[15:1]} & {m[1:0], m[15:2]});
endmodule
