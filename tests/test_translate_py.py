"""Exercise Python translation with trusted native fixtures, without invoking Blood."""
from __future__ import annotations

import ast
import calendar
import codecs
import inspect
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
from blood_anything.core import Problem, digest
from blood_anything.runtime.call import arguments
from blood_anything.translate import lower
from blood_anything.translate_app import parse_app
from blood_anything.translate_cases import input_hints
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
    def test_source_cookie_cannot_change_the_literal_being_translated(self):
        raw = '# coding: latin-1\ndef fits(s: str): return s[0] == "é"\n'.encode()
        python = {}
        exec(raw, python)
        self.assertFalse(python["fits"]("é"))
        with TemporaryDirectory(prefix="ba-py-encoding-") as tmp:
            path = Path(tmp) / "fits.py"
            path.write_bytes(raw)
            _, _, report = lower(path, path.parent / "port")
            self.assertEqual(report["emitted"], 0)
            self.assertEqual(report["unreadable"], 1)
            self.assertIn("UTF-8", report["files"][0]["error"])
            path.write_bytes(raw + b"print(fits(input()))\n")
            with self.assertRaisesRegex(Problem, "UTF-8"):
                lower(path, path.parent / "app", app=True)

    def test_invalid_or_conflicting_python_encodings(self):
        for header in (b"# coding: ascii\n", b"#!/usr/bin/python\n# -*- coding: latin-1 -*-\n",
                       b"\r# coding=cp1252\r", b"# coding: not-a-codec\n", b"# coding: rot13\n",
                       b"\xef\xbb\xbf# coding: latin-1\n", b"\xef\xbb\xbf# coding: utf8\n"):
            raw = header + b"def f(): return 1\n"
            with self.subTest(header=header), self.assertRaisesRegex(Problem, "bad.py.*UTF-8"):
                parse(raw.decode(), "bad.py")

    def test_coding_declaration_cannot_trigger_a_registered_codec(self):
        def lookup(name):
            if name == "blood_test_codec":
                self.fail("looked up a codec chosen by the source file")

        codecs.register(lookup)
        self.addCleanup(codecs.unregister, lookup)
        with self.assertRaisesRegex(Problem, "UTF-8"):
            parse("# coding: blood-test-codec\ndef f(): return 1", "codec.py")

    def test_valid_python_encodings_and_ignored_comments(self):
        for header in (b"# coding=UTF8\n", b"#!/usr/bin/python\r\n# coding: u8\r\n",
                       b"# coding: cp65001\n", b"\xef\xbb\xbf# coding: UTF_8\n",
                       b"# coding: utf-8\n# coding: latin-1\n", b"\n\n# coding: latin-1\n",
                       b'"coding: latin-1"\n# coding: latin-1\n', b"# coding : latin-1\n"):
            raw = header + 'def fits(s: str): return s[0] == "é"\n'.encode()
            with self.subTest(header=header):
                python = {}
                exec(raw, python)
                self.assertTrue(python["fits"]("é"))
                [fn] = parse(raw.decode(), "fits.py")
                self.assertFalse(fn.reason)
                self.assertIn("233", emit(fn, {"fits": fn}, {"fits": "ba_fits"}, "python"))
                self.assertEqual(parse_app(raw.decode() + "print(fits(input()))"), ("fits", ["str"]))

    def test_cases_specialize_untyped_parameters_before_lowering(self):
        source = """def shipping(subtotal, member, /): return 0 if member or subtotal >= 5000 else 795
def weight(x): return x * 2
def units(s): return len(s)
def checksum(data): return sum(data)
def untouched(x): return x
"""
        cases = [
            {"function": "shipping", "inputs": [[4999, False], [5000, False], [0, True]]},
            {"function": "weight", "inputs": [[3], [-0.25]]},
            {"function": "units", "inputs": [[""], ["😀"], ["a\\0b"], ["e\\u0301"]]},
            {"function": "checksum", "inputs": [[[]], [[0, 127, 255]]]},
        ]
        kinds = input_hints(cases)
        functions = parse(source, "cost.py", hints=kinds)
        symbols = {fn.name: fn for fn in functions}
        self.assertEqual(symbols["untouched"].params, [("x", "i32")])
        self.assertEqual(symbols["weight"].result, "f64")
        original = {}
        exec(source, original)
        ir = normalized(functions)
        for batch in cases:
            name = batch["function"]
            fn = symbols[name]
            self.assertEqual([kind for _, kind in fn.params], kinds[name])
            self.assertTrue(emit(fn, symbols, {key: "ba_" + key for key in symbols}, "python"))
            for row in batch["inputs"]:
                args = arguments(kinds[name], row)
                self.assertEqual(ir[name](*args), original[name](*args))

    def test_cases_preserve_annotations_and_isolate_conflicts(self):
        source = """def f(a: 'i64', b: 'u32', c: 'u64', d: float): return d
def g(a: int): return a
def h(a: bool): return a
"""
        hints = {"f": ["i32"] * 4, "g": ["f64"], "h": ["i32"]}
        wide, narrow, flag = parse(source, "typed.py", hints=hints)
        self.assertEqual(wide.params, [("a", "i64"), ("b", "u32"), ("c", "u64"), ("d", "f64")])
        self.assertEqual(wide.result, "f64")
        for fn in (narrow, flag):
            self.assertIn("conflicts with the Python annotation", fn.reason)
        for kinds in (None, [], ["bytes", "bool"], ["unknown"], [[]]):
            with self.subTest(kinds=kinds):
                [fn] = parse("def f(n): return n", "f.py", hints={"f": kinds})
                self.assertTrue(fn.reason)
        with self.assertRaises(Problem):
            parse("def f(x): return x", "f.py", hints=[])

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
            "def f(x: str) -> str: return x",
            "def f(x: str): return x",
            "def f(x: str): return x[0]",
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

    def test_unicode_iterations_and_character_literals(self):
        source = """
def size(text: 'str'): return len(text)
def unicode_total(s: str) -> int:
    total = 0
    for c in s:
        total += ord(c)
    return total
def score(text: str) -> int:
    total = 0
    for i, c in enumerate(text):
        if 'a' <= c <= 'z' or c == '💧':
            total += (i + 1) * ord(c)
    return total
"""
        functions = parse(source, "text.py")
        ir = normalized(functions)
        self.assertEqual(functions[0].params, [("text", "str")])
        loop = functions[2].body[1]
        self.assertEqual([v.id for v in loop.target.elts], ["i", "c"])
        self.assertEqual(loop.iter.func.id, "enumerate")
        self.assertTrue(loop.iter.func.builtin)
        for text in ("", "a", "e\u0301", "\0a💧z", "文é💧b", "a\U0010ffffz"):
            self.assertEqual(ir["size"](text), len(text))
            self.assertEqual(ir["unicode_total"](text), sum(map(ord, text)))
            expected = sum(i * ord(c) for i, c in enumerate(text, 1) if "a" <= c <= "z" or c == "💧")
            self.assertEqual(ir["score"](text), expected)

    def test_local_vector_construction_and_updates(self):
        source = """
def build(n: int) -> int:
    values = list(range(n))
    empty = []
    empty.append(n)
    zeros = [0] * n
    row = [3, 4] + [1] * n
    for j in range(n):
        zeros[j] = values[j] + 1
        row[j + 2] = zeros[j] * empty[0]
    return row[-1]
"""
        [fn] = parse(source, "rows.py")
        ir = normalized([fn])
        self.assertTrue(fn.body[0].value.func.builtin)
        self.assertTrue(fn.body[0].value.args[0].func.builtin)
        self.assertIsInstance(fn.body[2].value.func, ast.Attribute)
        for n in range(16):
            self.assertEqual(ir["build"](n), n * n if n else 4)

    def test_upstream_levenshtein_variants(self):
        path = ROOT / "examples/distance/upstream/levenshtein_distance.py"
        source = path.read_text()
        first, second, benchmark = parse(source, path.name)
        self.assertTrue(benchmark.reason, "a callable benchmark is outside the scalar subset")
        ir = normalized([first, second])
        for fn in (first, second):
            self.assertEqual([kind for _, kind in fn.params], ["str", "str"])
            for a, b, distance in (("book", "back", 2), ("", "💧", 1), ("💧", "", 1), ("", "", 0),
                                   ("kitten", "sitting", 3), ("a💧z", "a水z", 1), ("é", "e\u0301", 2)):
                self.assertEqual(ir[fn.name](a, b), distance)

    def test_sequence_refusals_stay_local(self):
        for body in (
            "return ord('')", "return ord('ab')", r"return ord('\ud800')",
            "return text[0] == 'ab'", "return ord(a=1)", "return ord()",
            "for c in enumerate(text): pass", "for i, i in enumerate(text): pass",
            "for i, c in enumerate(text, 1): pass", "for i, c in enumerate(text[:]): pass",
            "for i, *c in enumerate(text): pass", "for a, b in text: pass",
            "text[0] = 1", "data.append(1)", "n = [1]", "x = [0, 1] * n",
            "x = [1] + [2]", "x = list(range(1, n))", "x = [0]; x.append(1, 2)",
            "x = [1.5]", "x = [0]; x.append(False)", "x = [0]; x[0] = 1.25",
            "x = [0]; return x",
            "x = [0]; x.extend(data)", "x = [0]; return x.append(1)",
            "x = [0]; x[:] = 1", "x = [0]; x[0] += 1", "x = [0]; x.append(x.pop())",
        ):
            with self.subTest(body=body):
                src = f"def bad(text: str, data: bytes, n: int) -> int:\n {body}\n return n\n"
                bad, good = parse(src + "def good(n): return n + 1\n", "bad.py")
                self.assertTrue(bad.reason)
                self.assertFalse(bad.body)
                self.assertFalse(good.reason)

    def test_sequence_builtins_must_not_be_shadowed(self):
        for name, use in (
            ("list", "xs = list(range(n))"), ("range", "xs = list(range(n))"),
            ("ord", "return ord(text[0])"), ("enumerate", "for i, c in enumerate(text): pass")
        ):
            for scope in ("module", "local"):
                binding = f"{name} = 0\n"
                prefix = binding if scope == "module" else ""
                suffix = "" if scope == "module" else " " + binding
                with self.subTest(name=name, scope=scope):
                    src = prefix + f"def bad(text: str, n: int) -> int:\n {use}\n" + suffix + " return 1\n"
                    [fn] = parse(src, "shadow.py")
                    self.assertIn(f"shadowed {name}", fn.reason)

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

    def test_indexed_and_parameterized_reductions_preserve_python_scope(self):
        source = """
def weighted(data: bytes, cutoff: int):
    return sum((i + 1) * b for i, b in enumerate(data) if b >= cutoff if b != 255)
def scoped(data: bytes, k):
    sum_index, sum_item = 4, 5
    subtotal = sum(k + data for k, data in enumerate(data))
    return k + subtotal + sum_item - sum_index
def above(data: bytes, k):
    return any(b > k for i, b in enumerate(data) if i % 2 == 0)
def first(data: bytes, k):
    return all(b > k and 10 // (1 - i) for i, b in enumerate(data) if i != 1)
def shifted(data: bytes, k):
    return sum(k + b for b in data)
def enabled(data: bytes, k):
    return sum(b for b in data if k)
def quota(n, k):
    return sum(i * k for i in range(n) if i % 7 < k)
def digits(text: str, k):
    return sum('0' <= c <= '9' for c in text)
def drops(text: str, k):
    return sum(1 for i, c in enumerate(text) if i >= k if c == '💧')
def positions(text: str, k):
    return sum(i + k for i, c in enumerate(text) if c == '💧')
def padded(text: str, k):
    return all(c == '💧' for i, c in enumerate(text) if i >= k)
"""
        original = {}
        exec(source, original)
        functions = parse(source, "indexed.py")
        ir = normalized(functions)
        arguments = {"bytes": (b"", b"\0", b"\xff", b"a\0z", bytes(range(256))),
                     "str": ("", "012345", "💧", "💧\0💧", "e\u0301💧", "💧7０9", "漢💧\U0010ffff"),
                     "i32": range(-5, 27)}
        for fn in functions:
            with self.subTest(function=fn.name):
                code = emit(fn, {fn.name: fn}, {fn.name: "ba_" + fn.name}, "python")
                self.assertIn("for ", code)
                self.assertNotIn("enumerate(", code)
                if fn.name in {"above", "first", "padded"}:
                    self.assertIn("break", code)
                for arg in arguments[fn.params[0][1]]:
                    for k in (-2, 0, 1, 3, 31, 254):
                        self.assertEqual(ir[fn.name](arg, k), original[fn.name](arg, k))

    def test_indexed_reductions_need_distinct_bindings_and_scalar_captures(self):
        for body, reason in (
                ("return sum(i + x for i, x in enumerate(data, 1))", "enumerate"),
                ("return sum(i + x for i, x in enumerate(data, start=1))", "enumerate"),
                ("return sum(i + x for i, x in enumerate(data[:]))", "enumerate"),
                ("return sum(i + x for i, x in enumerate(range(k)))", "enumerate"),
                ("return sum(i + x for i, x in enumerate(k))", "bytes or str"),
                ("return sum(i + x for i, *x in enumerate(data))", "enumerate"),
                ("return sum(i for i, i in enumerate(data))", "distinct"),
                ("return sum(c for i, c in enumerate(text))", "character comparison"),
                ("return sum(c for c in text)", "character comparison"),
                ("return sum('x' for c in text)", "integer"),
                ("return sum(i * rate for i in range(k))", "capture"),
                ("k = 2; return sum(k * b for b in data)", "capture"),
                ("return sum(i + b for i, b in enumerate(data) if f(i))", "side effects"),
                ("enumerate = 1; return any(i < b for i, b in enumerate(data))", "shadowed"),
        ):
            with self.subTest(body=body):
                [fn] = parse("def f(data: bytes, text: str, rate: float, k): " + body, "indexed.py")
                self.assertIn(reason, fn.reason)
                self.assertFalse(fn.body)
        [fn] = parse("enumerate = 1\ndef f(data: bytes): return sum(i+b for i,b in enumerate(data))",
                     "shadow.py")
        self.assertIn("shadowed", fn.reason)

    def test_sum_refusals_and_helper_named_sum(self):
        for body, reason in [
            ("return sum(data, 3)", "start"),
            ("return sum(data, start=4)", "start"),
            ("return sum(b for b in data for c in data)", "one generator"),
            ("return sum(external + b for b in data)", "capture"),
            ("return sum(b for b in data if external)", "capture"),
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

    def test_any_and_all_match_python_including_empty_and_short_circuit_cases(self):
        source = """
def has_any(data: bytes): return any(data)
def nonzero(data: bytes): return all(data)
def printable(data: bytes): return all(32 <= b < 127 for b in data)
def matches(data: bytes, cutoff: int):
    any_result = any(b > cutoff for b in data if b != 255 if b != 0)
    return any_result
def digits(text: str): return all('0' <= ch <= '9' for ch in text)
def drop(text: str): return any(c == '💧' for c in text if c != ' ')
def first(n): return any(10 // (i - 1) for i in range(n))
def last(n): return all(i > 0 and 10 // (i - 1) for i in range(n))
def scoped(n):
    all_item = all(n < 0 for n in range(n, 0))
    all_result: bool = all(range(1, n))
    return all_item and all_result and n <= 0
"""
        original = {}
        exec(source, original)
        functions = parse(source, "predicates.py")
        ir = normalized(functions)
        arguments = {
            "bytes": (b"", b"\0", b"\xff", b"abc", b"a\0z", b"\x1f ~\x7f", bytes(range(256))),
            "str": ("", " ", "\0", "0129", "0💧", "e\u0301", "漢", "\U0010ffff"),
            "i32": range(-5, 12),
        }
        for fn in functions:
            with self.subTest(function=fn.name):
                self.assertEqual(fn.result, "bool")
                code = emit(fn, {fn.name: fn}, {fn.name: "ba_" + fn.name}, "python")
                self.assertIn("break", code)
                for x in arguments[fn.params[0][1]]:
                    for args in ([(x,)] if len(fn.params) == 1 else [(x, c) for c in (-1, 32, 254)]):
                        self.assertIs(ir[fn.name](*args), original[fn.name](*args))

    def test_predicates_reject_unsafe_or_ambiguous_reductions(self):
        for body, reason in (
            ("return any(data, k)", "one iterable"),
            ("return all(b for b in data for x in data)", "one generator"),
            ("return any(check(b) for b in data)", "side effects"),
            ("return all((k := b) for b in data)", "side effects"),
            ("return any(b for b in data if update())", "side effects"),
            ("return all(b > external for b in data)", "capture"),
            ("return any(c for c in text)", "character comparison"),
            ("return any(b > 1 for b in data) and True", "directly"),
            ("all = 1; return all(data)", "shadowed"),
            ("return any(data); any = 0", "shadowed"),
        ):
            with self.subTest(body=body):
                [fn] = parse("def f(data: bytes, text: str, k): " + body, "bad.py")
                self.assertIn(reason, fn.reason)
                self.assertFalse(fn.body)
        functions = parse("def any(x): return x + 1\ndef f(x): return any(x)", "local.py")
        self.assertEqual(normalized(functions)["f"](7), 8)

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
            self.assertEqual(sibling_links(sale.name, "\ufeff" + sale.read_text(), {"tax.py"}), links)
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
