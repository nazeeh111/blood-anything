"""Exercise Python translation with trusted native fixtures, without invoking Blood."""
from __future__ import annotations

import ast
import calendar
import inspect
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
from blood_anything.core import Problem, digest
from blood_anything.translate_emit import emit
from blood_anything.translate_py import dependencies, parse, sibling_links


KERNELS = '''from __future__ import annotations
BIAS = -7
MASK: int = 255

def score(data: bytes, seed: int, /):
    """A weighted total with a private helper."""
    total: int = seed
    for b in data:
        if not b:
            continue
        total += _weight(b)
    return total

def _weight(n):
    return (n + BIAS) & MASK

def gcd(a, b):
    while b:
        a, b = b, a % b
    return abs(a)

def reverse_total(data: 'bytes') -> int:
    total = 0
    for i in range(len(data) - 1, -1, -1):
        if data[i] == 255:
            break
        total += data[i]
    return total

def alternating(n):
    if n < 0:
        answer = False
    else:
        answer = n % 2 == 0
    return answer
'''


def normalized(functions):
    """Run the accepted IR from these tests in Python after removing source-module globals."""
    tree = ast.Module(body=[], type_ignores=[])
    for fn in functions:
        if fn.reason:
            raise AssertionError(f"{fn.name}: {fn.reason}")
        params = ", ".join(name for name, _ in fn.params)
        definition = ast.parse(f"def {fn.name}({params}): pass").body[0]
        definition.body = fn.body
        tree.body.append(definition)
    namespace = {"i32": int, "f64": float}
    exec(compile(ast.fix_missing_locations(tree), "<trusted test>", "exec"), namespace)
    return namespace


class PythonTranslation(unittest.TestCase):
    def test_multifunction_kernels(self):
        functions = parse(KERNELS, "kernels.py")
        self.assertEqual([f.name for f in functions],
                         ["score", "_weight", "gcd", "reverse_total", "alternating"])
        score, weight, gcd, reverse, predicate = functions
        self.assertFalse(weight.public)
        self.assertEqual(score.params, [("data", "bytes"), ("seed", "i32")])
        self.assertEqual(reverse.params, [("data", "bytes")])
        self.assertEqual(score.line, 5)
        self.assertEqual(score.body[0].annotation.id, "i32")
        self.assertEqual(predicate.result, "bool")
        self.assertEqual(gcd.result, "i32")
        self.assertNotIn("BIAS", ast.dump(weight.body[0]))
        self.assertNotIn("MASK", ast.dump(weight.body[0]))
        original = {}
        exec(KERNELS, original)
        ir = normalized(functions)
        for data in (b"", b"\0\xff", b"abc", bytes(range(256))):
            self.assertEqual(ir["score"](data, -4), original["score"](data, -4))
            self.assertEqual(ir["reverse_total"](data), original["reverse_total"](data))
        for x in range(-12, 13):
            self.assertIs(ir["alternating"](x), original["alternating"](x))
            for y in range(-12, 13):
                self.assertEqual(ir["gcd"](x, y), original["gcd"](x, y))

    def test_real_python_standard_library(self):
        # Inspect the installed source, so no upstream implementation is vendored.
        try:
            source = inspect.getsource(calendar)
        except OSError:
            self.skipTest("calendar source unavailable in this Python installation")
        inventory = {fn.name: fn for fn in parse(source, "calendar.py")}
        self.assertEqual(inventory["isleap"].result, "bool")
        self.assertEqual(inventory["leapdays"].result, "i32")
        ir = normalized([inventory["isleap"], inventory["leapdays"]])
        for year in (-400, -1, 0, 1, 1900, 1996, 2000, 2100, 2400):
            self.assertIs(ir["isleap"](year), calendar.isleap(year))
            self.assertEqual(ir["leapdays"](year, year + 101), calendar.leapdays(year, year + 101))

    def test_project_boundary_workload(self):
        path = ROOT / "examples" / "boundary" / "tasks.py"
        ir = normalized(parse(path.read_text(), path.name))
        self.assertEqual(ir["work"](), sum(i * 2 % 1777 for i in range(150000)))

    def test_emit_helpers_and_casts_with_shared_names(self):
        module = """\ufeffdef i32(x): return x > 0
def convert(x: float): return int(x)
def positive(n): return i32(n)
"""
        functions = parse(module, "calls.py")
        symbols = {fn.name: fn for fn in functions}
        names = {name: "ba_" + name for name in symbols}
        self.assertEqual([f.result for f in functions], ["bool", "i32", "bool"])
        self.assertIn(".to_i32()", emit(symbols["convert"], symbols, names, "python"))
        self.assertIn("ba_i32(", emit(symbols["positive"], symbols, names, "python"))

    def test_flow_validation(self):
        for source in (
            "def f(n):\n if n: return n",
            "def f(n):\n if n: value = n\n return value",
            "def f(n): return n or 1",
            "def f(n):\n for i in range(0, n, 0): pass\n return n",
        ):
            with self.subTest(source=source), self.assertRaises(Problem):
                [fn] = parse(source, "flow.py")
                emit(fn, {"f": fn}, {"f": "ba_f"}, "python")

    def test_infer_calls_casts_and_widths(self):
        functions = parse('''
def a(x): return _b(x) + 1
def _b(x): return _c(x)
def _c(x): return x / 2
def positive(x): return bool(x)
def trunc(x: float): return int(x)
def as_float(x): return float(x)
def wide(x: "u64"): return x if x else 1
def offset(x: "i64") -> "i64": return x + 1
def bits(x: "u32"): return x >> 2
def recursive(x): return True if x <= 1 else recursive(x - 2)
''', "types.py")
        self.assertEqual([fn.result for fn in functions],
                         ["f64", "f64", "f64", "bool", "i32", "f64", "u64", "i64", "u32", "bool"])
        ir = normalized(functions)
        self.assertEqual(ir["a"](-7), -2.5)
        self.assertEqual(ir["trunc"](-1.9), -1)
        self.assertIsInstance(ir["as_float"](1), float)
        self.assertTrue(ir["recursive"](17))

    def test_no_import_or_execution_and_no_partial_function(self):
        source = '''
raise RuntimeError("never execute the module")
@unavailable()
def wrapped(n): return n
def ok(x): return x + 1
def bad(x):
    x += 1
    print(x)
    return x
async def future(): return 1
def unsafe(x: unavailable()): return x
def default(x = unavailable()): return x
'''
        functions = parse(source, "unsafe.py")
        self.assertEqual([f.name for f in functions],
                         ["wrapped", "ok", "bad", "future", "unsafe", "default"])
        self.assertEqual([f.name for f in functions if not f.reason], ["ok"])
        self.assertIn("line 8", functions[2].reason)
        for fn in functions:
            if fn.reason:
                self.assertEqual(fn.body, [])

    def test_shadowing_and_module_rebinding(self):
        functions = parse('''
SCALE = 100
def local(SCALE): return SCALE
def mutate():
    global SCALE
    SCALE = 1
    return SCALE
def global_read(): return SCALE
def indirect(abs, x): return abs(x)
def duplicate(x): return x
def duplicate(x): return x + 2
from other import min
def imported(x): return min(x, 2)
''', "names.py")
        self.assertEqual([f.name for f in functions if not f.reason], ["local"])
        self.assertEqual(normalized([functions[0]])["local"](7), 7)
        self.assertEqual(len(functions), 7)

    def test_unsupported(self):
        for source in (
            "def f(data: bytes): return data",
            "def f(data: bytes): data[0] = 1; return 1",
            "def f(*args): return 1",
            "def f(*, n): return n",
            "def f(x: str): return len(x)",
            "def f(x): return x ** 2",
            "def f(x): return abs(x=x)",
            "def f(x): return obj.method(x)",
            "def f(x): return 1e1000",
            "def f(x): yield x",
            "def f(x): return",
            "def f(x): return 1, x",
            "def f(x): return range(x)",
            "def f(x):\n while x: break\n else: return 1\n return x",
            "def f(x):\n for i in range(x): pass\n else: return 1\n return x",
            "def f(x):\n def nested(): return x\n return nested()",
        ):
            with self.subTest(source=source):
                [fn] = parse(source, "unsupported.py")
                self.assertTrue(fn.reason)
                self.assertEqual(fn.body, [])

    def test_sum_reductions(self):
        source = """
def all_bytes(data: bytes):
    return sum(data)
def weighted(data: bytes):
    return sum(b * 3 for b in data if b > 2 if b != 255)
def nonzero(data: bytes):
    result: int = sum(b != 0 for b in data)
    return result
def zeros(data: bytes):
    return sum(not b for b in data)
def length(data: bytes):
    return sum(True for b in data)
def squares(n):
    return sum(i * i for i in range(n))
def stepped(n):
    subtotal = sum(range(n, -8, -3))
    sum_item = sum(1 for i in range(n) if i % 2 == 0)
    return subtotal + sum_item
def scoped(n):
    if n > 0:
        x = sum(n for n in range(n))
        return n + x
    return sum(i for i in range(n, 0))
def repeated(n):
    total = 0
    for k in range(n):
        x = sum(range(k))
        total += x
    return total
"""
        original = {}
        exec(source, original)
        functions = parse(source, "sums.py")
        ir = normalized(functions)
        for fn in functions:
            with self.subTest(fn=fn.name):
                self.assertEqual(fn.result, "i32")
                code = emit(fn, {fn.name: fn}, {fn.name: "ba_" + fn.name}, "python")
                self.assertIn("for ", code)
                self.assertNotIn("sum(", code)
                byte_cases = (b"", b"\0\x01\x02\x03\xff", bytes(range(256)))
                cases = byte_cases if fn.params[0][1] == "bytes" else range(-17, 29)
                for arg in cases:
                    self.assertEqual(ir[fn.name](arg), original[fn.name](arg))

    def test_sum_refusals_and_helper_named_sum(self):
        for body, reason in [
            ("return sum(data, 3)", "start"),
            ("return sum(data, start=4)", "start"),
            ("return sum(b for b in data for c in data)", "one generator"),
            ("return sum(k + b for b in data)", "capture"),
            ("return sum(b for b in data if k)", "capture"),
            ("return sum(b for b in data if effect())", "side effects"),
            ("return sum((k := b) for b in data)", "side effects"),
            ("return sum(b / 3 for b in data)", "integer"),
            ("return sum(0.25 for b in data)", "integer"),
            ("return sum(k)", "bytes parameter or range"),
            ("sum = 4; return sum(data)", "shadowed"),
            ("range = 2; return sum(range(k))", "shadowed"),
            ("return 1 + sum(data)", "directly"),
        ]:
            with self.subTest(body=body):
                [fn] = parse("def f(data: bytes, k): " + body, "sums.py")
                self.assertIn(reason, fn.reason)
                self.assertFalse(fn.body)
        functions = parse("def sum(x): return x + 7\ndef f(x): return sum(x)", "local.py")
        self.assertEqual(normalized(functions)["f"](10), 17)
        [fn] = parse("def f(sum, data: bytes): return sum(data)", "shadowed.py")
        self.assertIn("shadowed", fn.reason)

    def test_sibling_imports_use_real_bindings_and_track_nested_files(self):
        with TemporaryDirectory(prefix="ba-py-siblings-") as tmp:
            folder = Path(tmp)
            sale, tax, policy = (folder / name for name in ("sale.py", "tax.py", "policy.py"))
            sale.write_text("from tax import allowed as eligible\ndef rebate(n): return eligible(n)\n")
            tax.write_text("import policy\ndef allowed(n): return n > 2\n")
            policy.write_text("raise RuntimeError('do not run during analysis')\n")
            records = {p: digest(p.read_bytes()) for p in (sale, tax, policy)}
            links = sibling_links(sale.name, sale.read_text(), {p.name for p in records})
            self.assertEqual(links, {"eligible": ("tax.py", "allowed")})
            [fn] = parse(sale.read_text(), sale.name, imported={"eligible": "bool"})
            self.assertEqual(fn.result, "bool")
            self.assertEqual(dependencies(sale, records), {p: records[p] for p in (tax, policy)})
            policy.write_text("pass\n")
            with self.assertRaisesRegex(Problem, "policy.py changed"):
                dependencies(sale, records)

    def test_invalid_module(self):
        for source in ("def broken(: pass", "def f(x, x): return x", "return 0"):
            with self.subTest(source=source), self.assertRaisesRegex(Problem, "broken.py:1:"):
                parse(source, "broken.py")


if __name__ == "__main__":
    unittest.main()
