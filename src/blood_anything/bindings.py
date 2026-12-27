"""Generate small typed callers from the one validated compiler ABI."""
from __future__ import annotations

from .core import atomic, mkdir

# C, Rust, Go, cgo, and TypeScript. Buffer lowering is the only non-scalar case.
SCALARS = {
    "i32": ("int32_t", "i32", "int32", "C.int32_t", "number"),
    "u32": ("uint32_t", "u32", "uint32", "C.uint32_t", "number"),
    "f64": ("double", "f64", "float64", "C.double", "number"),
    "i64": ("int64_t", "i64", "int64", "C.int64_t", "bigint"),
    "u64": ("uint64_t", "u64", "uint64", "C.uint64_t", "bigint"),
    "bool": ("bool", "bool", "bool", "C.bool", "boolean"),
}


def typed(out, exports):
    c = ['#pragma once', '#include "port.h"', '']
    cpp = ['#pragma once', '#include "checked.h"', '#include <span>', '#include <stdexcept>',
           'namespace blood_port {']
    rs = ['// Link with -L native=PATH_TO_ARTIFACTS.']
    ts = ['declare const port: {']
    buffers = any(t.endswith("bytes") for spec in exports.values() for t in spec["args"])
    go = ['package bloodport', '', '/*', '#cgo LDFLAGS: -L${SRCDIR}/.. -lport',
          '#include "../checked.h"', '*/', 'import "C"', 'import "fmt"']
    if buffers:
        go.append('import "unsafe"')
    for index, (name, spec) in enumerate(exports.items()):
        result, rust, golang, cgo, typescript = SCALARS[spec["result"]]
        ca, cv, pa, pv, ra, rext, rv, ga, gv, ta = ([] for _ in range(10))
        # A public symbol such as value, out or a0 must stay visible in its C wrapper.
        def local(token):
            return token + "_" if token == name else token

        for i, kind in enumerate(spec["args"]):
            arg = local(f"a{i}")
            length = local(f"n{i}")
            if kind.endswith("bytes"):
                write = kind == "mut_bytes"
                const = "" if write else "const "
                ca += [f"{const}uint8_t *{arg}", f"size_t {length}"]
                cv += [arg, length]
                pa.append(f"std::span<{const}uint8_t> {arg}")
                pv += [f"{arg}.data()", f"{arg}.size()"]
                ra.append(f"{arg}: &{'mut ' if write else ''}[u8]")
                rext += [f"{arg}: *{'mut' if write else 'const'} u8", f"n{i}: usize"]
                rv += [f"{arg}.as_{'mut_' if write else ''}ptr()", f"{arg}.len()"]
                ga.append(f"{arg} []byte")
                gv += [f"(*C.uint8_t)(unsafe.Pointer(unsafe.SliceData({arg})))", f"C.size_t(len({arg}))"]
                ta.append(f"{arg}: Uint8Array | Uint8ClampedArray")
            else:
                ctype, rtype, gtype, cgtype, ttype = SCALARS[kind]
                ca.append(f"{ctype} {arg}")
                cv.append(arg)
                pa.append(ca[-1])
                pv.append(arg)
                ra.append(f"{arg}: {rtype}")
                rext.append(ra[-1])
                rv.append(arg)
                ga.append(f"{arg} {gtype}")
                gv.append(f"{cgtype}({arg})")
                ta.append(f"{arg}: {ttype}")
        value, dest = local("value"), local("out")
        ca.append(f"{result} *{dest}")
        c += [f"static inline int32_t ba_{name}({', '.join(ca)}) {{",
              f"    {result} {value} = {name}({', '.join(cv)});",
              "    int32_t code = blood_last_trap_code();",
              f"    if (!code) *{dest} = {value};", "    return code;", "}", ""]
        cpp += [f"inline {result} call_{name}({', '.join(pa)}) {{", f"    {result} value;",
                f"    if (ba_{name}({', '.join(pv + ['&value'])})) throw std::runtime_error(blood_last_trap_msg());",
                "    return value;", "}"]
        rs += [f"pub fn call_{name}({', '.join(ra)}) -> Result<{rust}, i32> {{",
               '    #[link(name = "port")]', '    unsafe extern "C" {',
               f'        #[link_name = "{name}"]', f"        fn invoke({', '.join(rext)}) -> {rust};",
               "        fn blood_last_trap_code() -> i32;", "    }",
               "    // SAFETY: slices live through both calls and exclusive borrows cannot overlap.",
               "    unsafe {", f"        let result = invoke({', '.join(rv)});",
               "        match blood_last_trap_code() {", "            0 => Ok(result),",
               "            code => Err(code),", "        }", "    }", "}", ""]
        go += ["", f"func Call_{name}({', '.join(ga)}) ({golang}, error) {{",
               f"    var result {cgo}", f"    status := C.ba_{name}({', '.join(gv + ['&result'])})",
               '    if status != 0 {', f'        var zero {golang}',
               '        return zero, fmt.Errorf("Blood trap %d", int32(status))', '    }',
               f"    return {golang}(result), nil", "}"]
        ts.append(f"  readonly {name}: ({', '.join(ta)}) => {typescript};")
    ts += ["};", "export default port;",
           "export function route<T extends (...args: any[]) => any>(original: T, candidate: T,",
           '  mode?: "original" | "shadow" | "blood", report?: (event: unknown) => void): T;']
    cpp.append('} // namespace blood_port')
    mkdir(out / "go")
    for name, lines in (("checked.h", c), ("bridge.hpp", cpp), ("bridge.rs", rs),
                        ("go/port.go", go), ("bridge.d.mts", ts)):
        atomic(out / name, ("\n".join(lines) + "\n").encode())
