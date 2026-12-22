"""Additional combinational specifications. RTL is evaluated independently in Yosys."""


def describe(family, w):
    n = 2*w
    m = 2**w-1
    pair = f"a=x[{w-1}:0], b=x[{n-1}:{w}]"
    init = f"a,b=x&{m},x>>{w}"
    wires = f"wire [{w-1}:0] a,b; assign {{b,a}}=x;"
    extra = ""
    if family in {"triangle", "middle", "clamp", "circular_arc", "break_even", "smooth", "majority"}:
        k = n//3
        n = 3*k
        init = f"a,b,c=x&{2**k-1},(x>>{k})&{2**k-1},x>>{2*k}"
        pair = f"a,b,c are {k}-bit fields from low to high"
        wires = f"wire [{k-1}:0] a,b,c; assign {{c,b,a}}=x;"
    if family == "triangle":
        title, size = "Can the three lengths form a nondegenerate triangle?", 1
        py, rtl = "int(sum((a,b,c))>2*max(a,b,c))", "({1'b0,a}+b>c)&&({1'b0,b}+c>a)&&({1'b0,c}+a>b)"
    elif family == "middle":
        title, size = "Median of three samples", k
        py, rtl = "sorted([a,b,c])[1]", "(a>b)?(b>c?b:(a<c?a:c)):(a>c?a:(b<c?b:c))"
    elif family == "clamp":
        title, size = "Clip a to the closed interval between b and c", k
        py, rtl = "min(max(a,min(b,c)),max(b,c))", "a<b && a<c ? (b<c?b:c) : (a>b && a>c ? (b>c?b:c) : a)"
    elif family == "circular_arc":
        title, size = "Is a on the inclusive increasing arc b to c, wrapping at field overflow?", 1
        py, rtl = f"int((a-b)%{2**k}<=(c-b)%{2**k})", "b<=c ? (b<=a && a<=c) : (a>=b || a<=c)"
    elif family == "break_even":
        title, size = "Unmet demand a after b groups of c supplies", k
        py, rtl = "max(a-b*c,0)", "supply>=a?0:a-supply"
        extra = f"wire [{2*k-1}:0] supply=b*c;"
    elif family == "smooth":
        title, size = "Three-tap smoothing, floor of (a+2b+c)/4", k
        py, rtl = "(a+2*b+c)//4", "({2'b00,a}+b+b+c)>>2"
    elif family == "majority":
        title, size = "Bitwise majority of three words, plus unanimity flag in the top bit", k+1
        py = f"((a&b)|(c&(a^b)))+((a==b==c)<<{k})"
        rtl = "{(a==b && b==c),(a&b)|(b&c)|(a&c)}"
    elif family == "span":
        title, size = "Inclusive distance between first and last set bits, zero if empty", n.bit_length()
        py = "x.bit_length()-(x&-x).bit_length()+bool(x)"
        extra = f"integer i,l,h;always @* begin l={n};h=-1;for(i=0;i<{n};i=i+1) if(x[i])begin if(i<l)l=i;h=i;end end"
        rtl = "h<0?0:h-l+1"
    elif family == "balanced":
        title, size = "Balanced parentheses, reading low bit first, one opens", 1
        init += f"\ns=[2*(x % (1<<i)).bit_count()-i for i in range(1,{n+1})]"
        py = "int(min(s)>=0 and s[-1]==0)"
        extra = f"integer i,z;reg ok;always @* begin z=0;ok=1;for(i=0;i<{n};i=i+1)if(x[i]) z=z+1;else if(z==0)ok=0;else z=z-1;end"
        rtl = "ok && z==0"
    elif family == "inversions":
        title, size = "Count pairs of positions i<j with bit i set and j clear", (w*w).bit_length()
        py = f"sum((x%(1<<j)).bit_count() for j in range({n}) if not x>>j&1)"
        rtl = "+".join(f"(x[{i}] & ~x[{j}])" for j in range(n) for i in range(j))
    elif family == "necklace":
        title, size = "Smallest unsigned cyclic shift of x", n
        py = f"min(((x<<i)|(x>>({n}-i)))&{2**n-1} for i in range({n}))"
        extra = f"integer i;reg [{n-1}:0] z,t;always @* begin z=x;t=x;for(i=1;i<{n};i=i+1) begin t={{t[0],t[{n-1}:1]}};if(t<z)z=t;end end"
        rtl = "z"
    elif family == "period":
        title, size = "Least positive shift giving equality on overlapping bits of x", n.bit_length()
        py = f"next(i for i in range(1,{n+1}) if (x>>i)==x%(1<<({n}-i)))"
        rtl = "".join(f"(x[{n-1}:{i}]==x[{n-1-i}:0])?{i}:" for i in range(1,n))+str(n)
    elif family == "interior":
        title, size = "Flag each set bit having set neighbors on both sides, cyclically", n
        py = f"x & ((x<<1)|(x>>{n-1})) & ((x>>1)|(x<<{n-1}))"
        rtl = "{" + ",".join(f"(x[{(i-1)%n}] & x[{i}] & x[{(i+1)%n}])" for i in reversed(range(n))) + "}"
    elif family == "next_combination":
        title, size = "Next larger word with equal bit count, or zero if none", n
        init += "\nt=x+(x&-x)"
        py = f"0 if not x or t>={2**n} else t|(((t^x)//(x&-x))>>2)"
        extra = f"""integer i,c;reg done;reg [{n-1}:0] z;
always @* begin z=0;c=0;done=0;
for(i=0;i<{n-1};i=i+1)if(!done)begin
if(x[i]&&!x[i+1])begin z=((x>>(i+2))<<(i+2))|(1<<(i+1))|((1<<c)-1); done=1;end
if(x[i])c=c+1;end end"""
        rtl = "z"
    elif family == "binary_sqrt":
        title, size = "Floor square root of x", w
        py = "__import__('math').isqrt(x)"
        extra = f"""integer i;reg [{w-1}:0] z,t; reg [{n-1}:0] sq;
always @* begin z=0;for(i={w-1};i>=0;i=i-1)begin t=z|(1<<i);sq=t*t;if(sq<=x)z=t;end end"""
        rtl = "z"
    elif family == "divisible":
        title, size = "Bit j flags divisibility of x by j+2", w
        py = f"sum((x%(j+2)==0)<<j for j in range({w}))"
        rtl = "{"+",".join(f"(x%{j+2}==0)" for j in reversed(range(w)))+"}"
    elif family == "collatz":
        title, size = "One step: halve even x, otherwise return 3x+1", n+2
        py, rtl = "3*x+1 if x%2 else x//2", "x[0]?((x<<1)+x+1):(x>>1)"
    elif family == "compand":
        title, size = "Highest set bit index (zero-based) shifted left 3, plus the next three bits below the leading one, zero padded. Zero maps to zero", n.bit_length()+3
        init += "\ne=x.bit_length()"
        py = "0 if not x else ((e-1)<<3)|(((x<<4)>>e)&7)"
        extra = f"wire [{n+2}:0] shifted={{x,3'b0}};"
        rtl = "".join(f"x[{i}]?({8*i}|((shifted>>{i})&7)):" for i in reversed(range(n)))+"0"
    elif family == "triangular":
        title, size = "Triangular number x(x+1)/2 modulo input range", n
        py, rtl = f"x*(x+1)//2%{2**n}", "x[0]?x*((x>>1)+1):(x>>1)*(x+1)"
    elif family == "run_codec":
        title, size = "Unary quotient and 3-bit remainder for x divided by 8, quotient encoded by up to n low ones, n=input width", n+3
        py, rtl = f"((2**min({n},x//8)-1)<<3)|(x%8)", "{code,x[2:0]}"
        extra = f"wire [{n-1}:0] code={{"+",".join(f"(x>={8*(i+1)})" for i in reversed(range(n)))+"};"
    elif family == "signed_magnitude":
        title, size = "Absolute value of x interpreted as two's complement", n
        py, rtl = f"min(x,{2**n}-x)", f"x[{n-1}]?(~x+1):x"
    elif family == "bit_scatter":
        title, size = "Deposit bits of a into positions selected by b from low to high", w
        py = f"sum(((a>>(b%(1<<j)).bit_count())&1)<<j for j in range({w}) if b>>j&1)"
        extra = f"integer i,j; reg [{w-1}:0] z;always @* begin j=0;z=0;for(i=0;i<{w};i=i+1)if(b[i])begin z[i]=a[j];j=j+1;end end"
        rtl = "z"
    elif family == "carry_mask":
        title, size = "Carry out of each position of a+b", w
        py = f"sum((((a%(1<<j))+(b%(1<<j)))>>j)<<(j-1) for j in range(1,{w+1}))"
        extra = f"wire [{w}:0] z=a+b;"
        rtl = "(z^a^b)>>1"
    elif family == "chess":
        title, size = "Does a knight move connect the low and high coordinate pairs?", 1
        k = w//2
        n = 4*k
        pair = f"Four {k}-bit coordinates x1,y1,x2,y2 low to high"
        init = f"a,b,c,d=[(x>>({k}*i))%{1<<k} for i in range(4)]"
        py = "int(sorted([abs(a-c),abs(b-d)])==[1,2])"
        wires = f"wire [{k-1}:0] a,b,c,d; assign {{d,c,b,a}}=x;"
        extra = f"wire [{k-1}:0] u=a<c?c-a:a-c,v=b<d?d-b:b-d;"
        rtl = "(u==1&&v==2)||(u==2&&v==1)"
    elif family == "zip_compare":
        title, size = "Compare two interleaved words; result 0 if even bits smaller, 1 if equal, 2 if larger", 2
        init += f"\nu,v=[sum(((x>>(2*j+k))&1)<<j for j in range({w})) for k in range(2)]"
        py = "1+(u>v)-(u<v)"
        rtl = "".join(f"(x[{2*i}]!=x[{2*i+1}])?(x[{2*i}]?2:0):" for i in reversed(range(w)))+"1"
    elif family == "round_robin":
        title, size = "Grant lowest set request in a enabled by b, or lowest request if none enabled. Return a one-hot mask", w
        init += "\nt=a&b or a"
        py = "t&-t"
        rtl = "".join(f"(a[{i}]&&b[{i}])?{1<<i}:" for i in range(w))+"a&(-a)"
    elif family == "sparse_intersection":
        title, size = "Number of aligned bits at which both words are set", w.bit_length()
        py = "(a&b).bit_count()"
        rtl = "+".join(f"(a[{i}]&&b[{i}])" for i in range(w))
    elif family == "next_day":
        title, size = "Days until the next occurrence of weekday b modulo seven, strictly after day a modulo seven", 3
        py, rtl = "(b-a-1)%7+1", "(b%7>a%7)?(b%7-a%7):(7+b%7-a%7)"
    elif family == "two_sided":
        title, size = "Gray level a stretched by factor two around center b, clipped to the word range", w
        py, rtl = f"min({m},max(0,2*a-b))", f"2*a<b?0:(2*a-b>{m}?{m}:2*a-b)"
    elif family == "dice_total":
        title, size = "Sum of two six-sided dice with zero-based raw rolls a,b reduced modulo six", 4
        py, rtl = "a%6+b%6+2", "(a%6+1)+(b%6+1)"
    elif family == "power_test":
        title, size = "Largest exponent e with 2**e dividing a+b, or zero if sum zero", (w+1).bit_length()
        py = "max(0,((a+b)&-(a+b)).bit_length()-1)"
        extra = f"wire [{w}:0] z=a+b;"
        rtl = "".join(f"z[{i}]?{i}:" for i in range(w+1))+"0"
    elif family == "packed_decimal":
        title, size = "Are all 4-bit fields valid nonzero decimal digits?", 1
        n = 4*(n//4)
        pair = "All fields are complete"
        init, wires = "z=x", ""
        py = f"int(all(0<((z>>i)&15)<10 for i in range(0,{n},4)))"
        rtl = " && ".join(f"(|x[{j+3}:{j}]) && !(x[{j+3}]&&(x[{j+2}]||x[{j+1}]))" for j in range(0,n,4))
    elif family == "paired_sum":
        title, size = "Unsigned sum and absolute difference, with sum in low bits", n+1
        py, rtl = f"a+b+(abs(a-b)<<{w+1})", "{(a>b?a-b:b-a),({1'b0,a}+b)}"
    elif family == "ones_add":
        title, size = "Add words with end-around carry (ones complement addition)", w
        py, rtl = f"((a+b)&{m})+((a+b)>>{w})", f"z[{w-1}:0]+z[{w}]"
        extra = f"wire [{w}:0] z=a+b;"
    elif family == "change_mask":
        title, size = "One at every position whose bit differs from the preceding lower bit; preceding bit for position zero is zero", n
        py, rtl = f"(x^(x<<1))%{2**n}", f"{{x[{n-1}:1]^x[{n-2}:0],x[0]}}"
    elif family == "threshold_prefix":
        title, size = "Flag bit i if the prefix through bit i from the low end contains at least three ones", n
        py = f"sum(((x%(2<<i)).bit_count()>=3)<<i for i in range({n}))"
        extra = f"reg [{n-1}:0] z;integer i,c;always @* begin c=0;for(i=0;i<{n};i=i+1)begin c=c+x[i];z[i]=(c>=3);end end"
        rtl = "z"
    else:
        raise ValueError("unknown generator family")
    code = "def f(x):\n    " + init.replace("\n","\n    ") + "\n    return " + py + "\n"
    spec = f"{title}. {pair}. Unsigned {n}-bit input x, {size}-bit output. Bit 0 is least significant."
    return n, size, code, spec, f"module top(input [{n-1}:0] x, output [{size-1}:0] y); {wires} {extra} assign y={rtl}; endmodule"
