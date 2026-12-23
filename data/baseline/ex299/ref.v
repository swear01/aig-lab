module top(input [15:0] x, output reg [15:0] y);
integer r, i;
reg [15:0] s, m;
reg h;
always @* begin
  s = x;
  for (r = 0; r < 16; r = r + 1) begin
    m = s ^ ({s[0], s[15:1]} & {s[1:0], s[15:2]});
    for (i = 0; i < 16; i = i + 2) begin
      h = x[i] ^ m[(i+2)%16];
      s[i] = m[i] == m[i+1] ? m[i] : h;
      s[i+1] = m[i] == m[i+1] ? m[i+1] : ~h;
    end
  end
  y = s;
end
endmodule
