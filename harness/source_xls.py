"""Public DSLX adapters. Only case.json, function.py and task.txt may enter a task packet."""
import json
from pathlib import Path
import subprocess
import tempfile

from harness.research import require, sha


def describe(name, w):
    n = w * 2
    m = w
    mask = (1 << w) - 1
    meaning = f"Unsigned a is the low {w} bits and b the high {w} bits of x. "
    setup = f"a, b = x & {mask}, x >> {w}\n    "
    body = f"wire [{w-1}:0] a, b; assign {{b,a}}=x;\n"
    dsl = f"{name}(i as u{w}, (i >> u32:{w}) as u{w})"
    if name == "gcd_euclidean":
        meaning += "Greatest common divisor, including gcd(0,0)=0."
        py = "import math\n    return math.gcd(a,b)"
        body += "always @* begin y=0;\n"
        for k in range(1, mask+1):
            terms = ["(" + " || ".join(f"{v}=={j}" for j in range(0, mask+1, k)) + ")" for v in "ab"]
            body += f"if((a|b)!=0 && {terms[0]} && {terms[1]}) y={k};\n"
        body += "end"
    elif name == "upow":
        meaning += f"Low {w} bits of a raised to b, including 0 raised to 0 equals 1."
        py = f"return pow(a,b,{1 << w})"
        body += f"integer k; reg [{w-1}:0] p; always @* begin p=a; y=1;\n"
        body += f"for(k=0;k<{w};k=k+1) begin if(b[k]) y=y*p; p=p*p; end end"
        dsl = "std::" + dsl
    elif name == "capitalize":
        n = m = 8 * w
        meaning = "Convert ASCII a through z to uppercase in each byte. Preserve all other bytes."
        setup = ""
        py = ("out = 0\n    for k in range(0," + str(n) + ",8):\n"
              "        b = (x >> k) & 255\n        out |= (b-32 if 97 <= b <= 122 else b) << k\n"
              "    return out")
        body = ("integer k; always @* begin y=x;\n"
                f"for(k=0;k<{n};k=k+8) if(x[k+:8]>=97 && x[k+:8]<=122) y[k+5]=0; end")
        dsl = f"capitalize(i as u{n} as u8[{w}]) as u{m}"
    elif name == "find_index":
        n, m = 5*w, 33
        meaning = (f"Four unsigned {w}-bit fields from low to high, then a {w}-bit query. "
                   "Return zero if absent, otherwise bit 32 set and the first matching zero-based index in bits 0..31.")
        setup = ""
        py = (f"for k in range(4):\n        if ((x >> (k*{w})) & {mask}) == x >> {4*w}:\n"
              "            return (1 << 32) | k\n    return 0")
        body = ("integer k; always @* begin y=0;\n"
                f"for(k=3;k>=0;k=k-1) if(x[k*{w}+:{w}]==x[{n-1}:{4*w}]) y={{1'b1,k[31:0]}}; end")
        fields = ", ".join(f"(i >> u32:{k*w}) as u{w}" for k in range(4))
        dsl = (f"{{ let (found, index) = std::find_index([{fields}], "
               f"(i >> u32:{4*w}) as u{w}); found ++ index }}")
    else:
        raise ValueError("unregistered function")
    rtl = f"module top(input [{n-1}:0] x,output reg [{m-1}:0] y);\n{body}\nendmodule\n"
    return n, m, "def f(x):\n    " + setup + py + "\n", meaning, rtl, dsl


def task(name, w, depth):
    n, m, program, meaning, rtl, _ = describe(name, w)
    spec = dict(inputs=n, outputs=m, depth=depth)
    return {"case.json": json.dumps(spec), "function.py": program, "task.txt": meaning}, rtl


def sources(src, cfg):
    for name, expected in cfg["files"].items():
        require(sha(src / name) == expected, "changed XLS dependency")


def oracle(src, cfg, tmp, name, w, truth):
    """Compare every bit of the already verified table with the pinned DSLX interpreter."""
    n, m, *_, expr = describe(name, w)
    lines = truth.splitlines()
    require(len(lines) == m and all(len(line) == (1 << n) for line in lines), "bad oracle dimensions")
    base = src / "xls/xls"
    module = {"capitalize": "capitalize.x", "gcd_euclidean": "gcd.x"}.get(name)
    code = (base / "examples" / module).read_text() if module else "import std;"
    with tempfile.TemporaryDirectory(dir=tmp) as path:
        test = Path(path) / "catalog_oracle.x"
        for start in range(0, 1 << n, cfg["chunk"]):
            stop = min(start + cfg["chunk"], 1 << n)
            values = [sum((line[-1-i]-48) << j for j, line in enumerate(lines)) for i in range(start, stop)]
            constants = ",".join(f"u{m}:{v}" for v in values)
            test.write_text(code + f"""
#[test]
fn catalog_check() {{
    let answers = [{constants}];
    for (i, _): (u32, ()) in u32:{start}..u32:{stop} {{
        assert_eq({expr}, answers[i - u32:{start}]);
    }}(())
}}
""")
            result = subprocess.run([src / "xls-bin/interpreter_main", "--compare=none",
                                     "--dslx_stdlib_path=" + str(base / "dslx/stdlib"),
                                     "--test_filter=catalog_check", test], cwd=path,
                                    timeout=cfg["timeout"], capture_output=True)
            log = result.stderr + result.stdout
            require(result.returncode == 0 and b"] catalog_check" in log and b"ran; 0 failed" in log,
                    "DSLX comparison failed")
