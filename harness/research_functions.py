"""Paired public Python and independent RTL descriptions for generated AIG tasks."""


def describe(family, w):
    """Return the public contract and a private, synthesizable reference module."""
    n = 2 * w
    m = (1 << w) - 1
    bits = range(n)
    pair = f"a is x[{w-1}:0], b is x[{n-1}:{w}]."
    setup = f"a = x & {m}\nb = x >> {w}"
    wires = f"wire [{w-1}:0] a=x[{w-1}:0], b=x[{n-1}:{w}];"
    if family in {"dot", "distinct", "interval_overlap", "multiset_rank", "digit_product", "rectangle_area"}:
        k = w // 2
        n = k * 4
        pair = f"a,b,c,d are four {k}-bit fields from low to high."
        setup = "\n".join(f"{v} = (x >> {i*k}) & {(1<<k)-1}" for i, v in enumerate("abcd"))
        wires = f"wire [{k-1}:0] a,b,c,d; assign {{d,c,b,a}}=x;"
    extra = ""
    if family == "umul":
        text, py, rtl, size = "Full unsigned product a times b", "a*b", "a*b", n
    elif family == "udiv":
        text, py, rtl, size = "Floor of a divided by b, zero for b=0", "a//b if b else 0", "b ? a/b : 0", w
    elif family == "absdiff":
        text, py, rtl, size = "Absolute difference", "abs(a-b)", "a>b ? a-b : b-a", w
    elif family == "saturating_add":
        text, py, rtl, size = f"Sum clamped to {m}", f"min(a+b,{m})", f"a>({m}-b) ? {m} : a+b", w
    elif family == "popcount":
        text, py, rtl, size = "Count set bits of x", "x.bit_count()", "+".join(f"x[{i}]" for i in bits), n.bit_length()
    elif family == "maximum":
        text, py, rtl, size = "Larger of a and b", "max(a,b)", "a<b ? b : a", w
    elif family == "dot":
        text, py, rtl, size = "Dot product a*c+b*d", "a*c+b*d", "a*c+b*d", 2*k+1
    elif family == "rotate":
        shift = (w - 1).bit_length()
        n = w + shift
        pair = f"a is x[{w-1}:0], b is x[{n-1}:{w}]."
        wires = f"wire [{w-1}:0] a=x[{w-1}:0]; wire [{shift-1}:0] b=x[{n-1}:{w}];"
        text, py, rtl, size = "Rotate a left by b positions modulo its width", f"((a|(a<<{w})) >> ({w}-b%{w})) & {m}", f"({{a,a}} >> ({w}-(b%{w})))", w
    elif family == "modmul":
        text, py, rtl, size = f"Product modulo {m}", f"(a*b)%{m}", f"(a*b)%{m}", w
    elif family == "round_even":
        text, py, size = f"Round x divided by {1<<w} to nearest, ties to even", f"round(x/{1<<w})", w+1
        rtl = f"b+((a>{1<<(w-1)}) || ((a=={1<<(w-1)}) && b[0]))"
    elif family == "distinct":
        text, py, size = "Flag four distinct values", "int(len({a,b,c,d})==4)", 1
        rtl = " && ".join(f"({a}!={b})" for a in "abcd" for b in "abcd" if a < b)
    elif family == "prefix":
        text, py, size = "For each bit i, flag any set bit at or below i in x", "(x | -x) & " + str((1<<n)-1), n
        rtl = "{" + ",".join(f"(|x[{i}:0])" for i in reversed(bits)) + "}"
    elif family == "gray_decode":
        text, size = "Decode reflected binary Gray code x", n
        py = " ^ ".join(f"(x >> {i})" for i in bits)
        rtl = "{" + ",".join(f"(^x[{n-1}:{i}])" for i in reversed(bits)) + "}"
    elif family == "priority":
        text, py, size = "One-based position of the highest set bit, zero for x=0", "x.bit_length()", n.bit_length()
        rtl = "".join(f"x[{i}] ? {i+1} : " for i in reversed(bits))+"0"
    elif family == "one_hot":
        text, py, size = "Flag exactly one set bit in x", "int(x.bit_count()==1)", 1
        rtl = "(x!=0) && ((x & (x-1))==0)"
    elif family == "bit_gather":
        text, size = "Select bits of a enabled by b, pack low to high without gaps", w
        py = f"sum(((a>>i)&1)<<((b% (1<<i)).bit_count()) for i in range({w}) if b>>i&1)"
        extra = f"""integer i,j; reg [{w-1}:0] z;
always @* begin z=0; j=0; for(i=0;i<{w};i=i+1) if(b[i]) begin z[j]=a[i]; j=j+1; end end"""
        rtl = "z"
    elif family == "palindrome_distance":
        text, size = "Number of unequal mirror pairs of x", w.bit_length()
        py = f"sum(i!=j for i,j in zip(format(a,'0{w}b'),format(b,'0{w}b')[::-1]))"
        rtl = "+".join(f"(x[{i}]^x[{n-1-i}])" for i in range(w))
    elif family == "longest_run":
        text, py, size = "Longest run of consecutive ones in x", "max(map(len,bin(x)[2:].split('0')))", n.bit_length()
        extra = f"""integer i,r,z;
always @* begin r=0; z=0; for(i=0;i<{n};i=i+1) begin
r=x[i]?r+1:0; if(r>z) z=r; end end"""
        rtl = "z"
    elif family == "thermometer":
        text, py, rtl, size = "Flag a low contiguous mask of ones, including zero", "int(x & (x+1)==0)", "((x & (x+1))==0)", 1
    elif family == "raster":
        text, py, rtl, size = "Map coordinates a,b to a row-major offset with an odd row stride", f"a+{m+2}*b", f"a+(b<<{w})+b", n+1
    elif family == "interval_overlap":
        text, py, rtl, size = "Length of intersection of half-open intervals [a,b),[c,d), reversed intervals empty", "max(0,min(b,d)-max(a,c))", "hi>lo ? hi-lo : 0", k
        extra = f"wire [{k-1}:0] lo=a>c?a:c, hi=b<d?b:d;"
    elif family == "alternating_sum":
        text, size = "Even-position set bits minus odd-position set bits of x, biased by half the input width", (n+1).bit_length()
        py = f"{w}+sum((-1)**i*(x>>i&1) for i in range({n}))"
        rtl = "+".join(f"x[{i}]" if i%2==0 else f"(!x[{i}])" for i in bits)
    elif family == "blend":
        text, py, rtl, size = "Weighted blend, floor of (3a+5b)/8", "(3*a+5*b)//8", "(3*a+5*b)>>3", w
    elif family == "mirror_index":
        text, py, rtl, size = f"Fold x onto 0 through {m} by reflection with period {2*m}", f"{m}-abs(x%{2*m}-{m})", f"z>{m}?{2*m}-z:z", w
        extra = f"wire [{w}:0] z=x%{2*m};"
    elif family == "pattern_count":
        text, py, size = "Count overlapping occurrences of 101 in x", f"sum((x>>i)&7==5 for i in range({n-2}))", n.bit_length()
        rtl = "+".join(f"(x[{i+2}:{i}]==5)" for i in range(n-2))
    elif family == "complex_magnitude":
        text, py, rtl, size = "Squared magnitude of a+bi", "a**2+b**2", "a*a+b*b", n+1
    elif family == "fibonacci_weight":
        weights = [1, 2]
        while len(weights)<n:
            weights.append(sum(weights[-2:]))
        text, size = "Sum Fibonacci weights of set bits, weights 1,2,3,5,... starting at bit zero", sum(weights).bit_length()
        py = f"sum(t for i,t in enumerate({weights}) if x&(1<<i))"
        rtl = "+".join(f"(x[{i}]?{v}:0)" for i,v in enumerate(weights))
    elif family == "bounded_walk":
        text, size = "Start at zero, scan x low bit first, increment on one and decrement on zero without going below zero", n.bit_length()
        setup += f"\nz=0\nfor i in range({n}):\n    z=max(0,z+2*(x>>i&1)-1)"
        py = "z"
        extra = f"integer i,z; always @* begin z=0; for(i=0;i<{n};i=i+1) if(x[i]) z=z+1; else if(z>0) z=z-1; end"
        rtl = "z"
    elif family == "digit_product":
        text, py, rtl, size = "Full product of the four digits", "a*b*c*d", "(a*b)*(c*d)", n
    elif family == "segment_count":
        text, py, size = "Count nonempty runs of ones in x", "(x & ~(x<<1)).bit_count()", w.bit_length()
        rtl = "x[0]+" + "+".join(f"(x[{i}] && !x[{i-1}])" for i in range(1,n))
    elif family == "rectangle_area":
        text, py, rtl, size = "Area of the rectangle with opposite corners (a,b),(c,d)", "abs(a-c)*abs(b-d)", "(a>c?a-c:c-a)*(b>d?b-d:d-b)", 2*k
    elif family == "multiset_rank":
        text, py, rtl, size = "Number of b,c,d strictly less than a", "sum(v<a for v in (b,c,d))", "(a>b)+(a>c)+(a>d)", 2
    elif family == "decimal_digits":
        text, py, rtl, size = "Sum of decimal digits of x", "sum(map(int,str(x)))", "+".join(f"((x/{10**i})%10)" for i in range(len(str(1<<n)))), 6
    elif family == "conditional_swap":
        text, py, rtl, size = "Sort the two words, smaller in low bits", f"min(a,b)|(max(a,b)<<{w})", "(a>b)?{a,b}:{b,a}", n
    else:
        from harness import stream_functions
        return stream_functions.describe(family, w)
    source = "def f(x):\n    " + setup.replace("\n", "\n    ") + "\n    return " + py + "\n"
    spec = f"{text}. {pair} Unsigned {n}-bit input x, {size}-bit output. Bit 0 is least significant."
    module = f"module top(input [{n-1}:0] x, output [{size-1}:0] y); {wires} {extra} assign y={rtl}; endmodule"
    return n, size, source, spec, module
