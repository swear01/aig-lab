module top(input [15:0] x, output reg [7:0] y);
integer i;
reg [9:0] r;
reg [9:0] t;
always @* begin
  r = 0;
  y = 0;
  for (i = 7; i >= 0; i = i - 1) begin
    r = {r[7:0], x[2*i+1], x[2*i]};
    t = {y, 2'b01};
    if (r >= t) begin
      r = r - t;
      y = {y[6:0], 1'b1};
    end else
      y = {y[6:0], 1'b0};
  end
end
endmodule
