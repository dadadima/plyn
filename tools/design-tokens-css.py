#!/usr/bin/env python3
"""
design-tokens-css.py — write the app's design tokens out of the Rust sources as CSS custom
properties, so a web mock-up (Claude Design, a plain HTML page, MarkLayer review) draws with the
palette and the size ladder the app ships, not with values copied by eye from a screenshot.

It READS (never edits) the two files that hold every token value:

    rust-modules/gfx/src/gfx/tokens.rs   rgb8, the renderer's two stops, `mod size`
    rust-modules/ui/src/theme.rs         the private primitive palette and every colour role

and writes, for each of them:

  * every colour constant (`[f32; 4]`, and arrays of them) at module scope, top level or inside a
    `mod` (`alert`, `shade`, ...): primitives (theme.rs's private stops and tokens.rs's NEUTRAL_*) as
    `--plyn-prim-*`, roles as `--plyn-*`. Each is EVALUATED the way the compiler evaluates it —
    references, `with_a`, `mix`, `scrim`, indexing, arithmetic — and every `const fn` it calls is
    read from the sources themselves rather than re-implemented here, so a new helper whose body is
    one expression needs no change to this script;
  * the type ladder (`tokens::size`), the spacing scale (`theme::space`) and the panel widths
    (`theme::layout`), in px.

Each line carries the constant's Rust name and the first sentence of its doc comment, so the CSS
says what a role is FOR (DESIGN.md: a role is the colour's job, never just its value).

A form it cannot evaluate (a `const fn` with statements, a name it cannot resolve) is an ERROR
naming the file and line, not a silently missing variable. `--lenient` skips such a constant with a
warning on stderr instead.

    ./tools/design-tokens-css.py                  # CSS on stdout
    ./tools/design-tokens-css.py -o tokens.css
    ./tools/design-tokens-css.py --json           # the same tokens as JSON

Stdlib only. Its self-test is tools/test_design_tokens_css.py.
"""
from __future__ import annotations

import argparse
import bisect
import json
import re
import sys
from dataclasses import dataclass, field
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
SOURCES = (
    REPO / "rust-modules/gfx/src/gfx/tokens.rs",
    REPO / "rust-modules/ui/src/theme.rs",
)
# Modules whose f32/int constants are lengths, exported in px. Everything else numeric is an input
# to a colour (an alpha, a mix weight) and is not written out on its own.
PX_MODULES = {("size",), ("space",), ("layout",)}
PREFIX = "--plyn-"


class TokenError(Exception):
    pass


@dataclass
class Const:
    file: Path
    line: int
    module: tuple
    name: str
    ty: str
    expr: str
    public: bool
    doc: str


@dataclass
class ConstFn:
    file: Path
    line: int
    name: str
    params: list
    body: str
    module: tuple = ()


@dataclass
class Source:
    consts: list = field(default_factory=list)
    fns: dict = field(default_factory=dict)


# ---- scanning ----------------------------------------------------------------------------------

_STRIP = re.compile(
    r'//[^\n]*|/\*.*?\*/|r(#*)".*?"\1|"(?:\\.|[^"\\])*"|\'(?:\\.|[^\\\'])\'',
    re.S,
)


def _blank(m: re.Match) -> str:
    """A comment or literal becomes spaces, newlines kept, so offsets and line numbers survive."""
    return re.sub(r"[^\n]", " ", m.group(0))


_VIS = r"(?:pub(?:\s*\([^)]*\))?\s+)?"
_MOD = re.compile(_VIS + r"mod\s+([a-z_][a-z0-9_]*)\s*\{")
_CONST_FN = re.compile(_VIS + r"const\s+fn\s+([a-z_][a-z0-9_]*)\s*\(([^)]*)\)\s*->[^{]*\{")
_CONST = re.compile(r"(pub(?:\s*\([^)]*\))?\s+)?const\s+([A-Z][A-Z0-9_]*)\s*:")


def _until(text: str, i: int, stop: str) -> int:
    """Index of the first `stop` at bracket depth 0 from i."""
    depth = 0
    while i < len(text):
        c = text[i]
        if c == stop and depth == 0:
            return i
        if c in "([{":
            depth += 1
        elif c in ")]}":
            depth -= 1
        i += 1
    raise TokenError(f"unterminated item (looking for {stop!r})")


def _non_default(lines: list, line: int) -> bool:
    """True when the item at 1-based `line` exists only in a non-shipping build: `#[cfg(test)]` or a
    positive `#[cfg(feature = ...)]` (theme.rs's `placeholder-sentinel` twins). Their default-build
    twin, `#[cfg(not(feature = ...))]`, is the value the app ships, so that is the one written out."""
    k = line - 2
    while k >= 0:
        s = lines[k].strip()
        if s.startswith("#[cfg(test)") or s.startswith("#[cfg(feature"):
            return True
        if not (s.startswith("#[") or s.startswith("///")):
            return False
        k -= 1
    return False


def _doc(lines: list, line: int) -> str:
    """The first sentence of the `///` block directly above 1-based `line` (attributes allowed between)."""
    parts = []
    k = line - 2
    while k >= 0:
        s = lines[k].strip()
        if s.startswith("///"):
            parts.append(s[3:].strip())
        elif not s.startswith("#["):
            break
        k -= 1
    text = " ".join(reversed(parts))
    text = re.sub(r"\[`?([^\]`]+)`?\]\([^)]*\)", r"\1", text)
    text = re.sub(r"\[`([^`]+)`\]", r"\1", text).replace("`", "").replace("**", "")
    sentence = re.split(r"(?<=[.!?])\s", text, maxsplit=1)[0]
    sentence = sentence.replace("*/", "* /")
    return sentence if len(sentence) <= 120 else sentence[:117].rstrip() + "..."


def scan(path: Path, text: str | None = None) -> Source:
    raw = path.read_text(encoding="utf-8") if text is None else text
    lines = raw.split("\n")
    code = _STRIP.sub(_blank, raw)
    starts = [0] + [m.end() for m in re.finditer("\n", code)]

    def line_of(pos: int) -> int:
        return bisect.bisect_right(starts, pos)

    out = Source()
    stack = []  # ("mod", name) or ("blk", None)
    i = 0
    while i < len(code):
        at_item = i == 0 or not (code[i - 1].isalnum() or code[i - 1] == "_")
        in_module_scope = all(kind == "mod" for kind, _ in stack)
        if at_item and in_module_scope:
            m = _MOD.match(code, i)
            if m:
                if _non_default(lines, line_of(m.start())):
                    end = _until(code, m.end(), "}")
                    i = end + 1
                    continue
                stack.append(("mod", m.group(1)))
                i = m.end()
                continue
            m = _CONST_FN.match(code, i)
            if m:
                end = _until(code, m.end(), "}")
                params = [p.split(":")[0].strip() for p in m.group(2).split(",") if p.strip()]
                module = tuple(name for _, name in stack)
                out.fns[m.group(1)] = ConstFn(path, line_of(m.start()), m.group(1), params, code[m.end():end], module)
                i = end + 1
                continue
            m = _CONST.match(code, i)
            if m:
                eq = _until(code, m.end(), "=")
                semi = _until(code, eq + 1, ";")
                line = line_of(m.start())
                module = tuple(name for _, name in stack)
                if _non_default(lines, line):
                    i = semi + 1
                    continue
                out.consts.append(Const(
                    path, line, module, m.group(2), re.sub(r"\s+", "", code[m.end():eq]),
                    code[eq + 1:semi].strip(), bool(m.group(1)), _doc(lines, line)))
                i = semi + 1
                continue
        c = code[i]
        if c == "{":
            stack.append(("blk", None))
        elif c == "}" and stack:
            stack.pop()
        i += 1
    return out


# ---- evaluating --------------------------------------------------------------------------------

_TOKEN = re.compile(
    r"\s*(?:(?P<num>0x[0-9a-fA-F_]+|\d[\d_]*(?:\.[\d_]*)?(?:[eE][+-]?\d+)?)(?:_?(?P<suf>f32|f64|u8|u16|u32|u64|i8|i16|i32|i64|usize|isize))?"
    r"|(?P<path>[A-Za-z_][A-Za-z0-9_]*(?:::[A-Za-z_][A-Za-z0-9_]*)*)|(?P<op>[-+*/()\[\],;.]))"
)


_FLOATS = ("f32", "f64")


def _int_div(a, b):
    """Rust's integer division: truncates toward zero (Python's // floors)."""
    q = abs(a) // abs(b)
    return q if (a >= 0) == (b >= 0) else -q


def _tokens(expr: str) -> list:
    out, i = [], 0
    while i < len(expr):
        if expr[i:].strip() == "":
            break
        m = _TOKEN.match(expr, i)
        if not m or m.end() == i:
            raise TokenError(f"cannot read {expr[i:i + 20]!r}")
        if m.group("num") is not None:
            # Rust keeps integer and float literals apart (`25 / 2` is 12, `2.9_f32 as i32` is 2), so
            # an integer literal stays a Python int and only a dot, an exponent or f32/f64 makes a float
            s = m.group("num").replace("_", "")
            if s.lower().startswith("0x"):
                n = int(s, 16)
            elif "." in s or "e" in s.lower() or m.group("suf") in _FLOATS:
                n = float(s)
            else:
                n = int(s)
            out.append(("num", float(n) if m.group("suf") in _FLOATS else n))
        elif m.group("path") is not None:
            out.append(("path", m.group("path")))
        else:
            out.append(("op", m.group("op")))
        i = m.end()
    return out


class Evaluator:
    def __init__(self, sources: list):
        self.consts = {}  # (module, name) -> Const; module is () for any file's top level
        self.fns = {}
        self.modules = set()
        for src in sources:
            for c in src.consts:
                self.consts.setdefault((c.module, c.name), c)
                if c.module:
                    self.modules.add(c.module)
            self.fns.update(src.fns)
        self.memo = {}
        self.active = set()

    # Name resolution. An explicit `super::` / `self::` / `crate::` path names exactly one module, so a
    # child's own constant of the same name never shadows it. A path through a named module
    # (`size::BODY`, `plx_gfx::gfx::tokens::NEUTRAL_500`) resolves in the module it names, or at a
    # file's top level for another crate's path. A bare name looks in the constant's own module, then
    # each enclosing one (the `use super::*` the modules carry).
    def lookup(self, path: str, module: tuple, env: dict):
        segs = path.split("::")
        if segs[0] in ("super", "self", "crate"):
            base, i = ((), 1) if segs[0] == "crate" else (module, 0)
            while i < len(segs) - 1 and segs[i] in ("super", "self"):
                if segs[i] == "super":
                    if not base:
                        raise TokenError(f"{path!r} goes above the top level")
                    base = base[:-1]
                i += 1
            target = base + tuple(segs[i:-1])
            scopes = [target] + [m for m in self.modules if target and m[-len(target):] == target and m != target]
            if segs[0] == "crate" and not self.consts.get((target, segs[-1])):
                scopes.append(())  # `crate::theme::X` seen from inside theme.rs: the file is the module
        else:
            name = segs[-1]
            if len(segs) == 1 and name in env:
                return env[name]
            named = tuple(segs[:-1])
            tail = [m for m in self.modules if named and m[-len(named):] == named]
            if tail:
                scopes = tail
            elif named:
                scopes = [()]
            else:
                scopes = [module[:k] for k in range(len(module), -1, -1)]
        name = segs[-1]
        for scope in scopes:
            c = self.consts.get((scope, name))
            if c:
                return self.value(c)
        raise TokenError(f"unknown name {path!r}")

    def value(self, c: Const):
        key = (c.module, c.name)
        if key in self.memo:
            return self.memo[key]
        if key in self.active:
            raise TokenError(f"{c.name} refers to itself")
        self.active.add(key)
        try:
            v = self.eval(c.expr, c.module, {})
        except TokenError as e:
            raise TokenError(f"{c.file.name}:{c.line}: {c.name}: {e}") from None
        finally:
            self.active.discard(key)
        self.memo[key] = v
        return v

    def eval(self, expr: str, module: tuple, env: dict):
        toks = _tokens(expr)
        pos = [0]

        def peek():
            return toks[pos[0]] if pos[0] < len(toks) else ("end", None)

        def take(kind=None, val=None):
            t = peek()
            if (kind and t[0] != kind) or (val is not None and t[1] != val):
                raise TokenError(f"expected {val or kind}, found {t[1]!r} in {expr!r}")
            pos[0] += 1
            return t

        def sum_():
            v = prod()
            while peek() in (("op", "+"), ("op", "-")):
                op = take()[1]
                r = prod()
                v = v + r if op == "+" else v - r
            return v

        def prod():
            v = unary()
            while peek() in (("op", "*"), ("op", "/")):
                op = take()[1]
                r = unary()
                if op == "*":
                    v = v * r
                elif isinstance(v, int) and isinstance(r, int):
                    v = _int_div(v, r)
                else:
                    v = v / r
            return v

        def unary():
            if peek() == ("op", "-"):
                take()
                return -unary()
            return postfix()

        def postfix():
            v = primary()
            while True:
                t = peek()
                if t == ("op", "["):
                    take()
                    idx = int(sum_())
                    take("op", "]")
                    v = v[idx]
                elif t == ("op", ".") and pos[0] + 1 < len(toks) and toks[pos[0] + 1][0] == "num":
                    take()
                    v = v[int(take("num")[1])]
                elif t == ("path", "as"):
                    take()
                    ty = take("path")[1]
                    # float -> int truncates toward zero in Rust, which is what int() does
                    v = float(v) if ty in _FLOATS else int(v)
                else:
                    return v

        def primary():
            t = take()
            if t[0] == "num":
                return t[1]
            if t == ("op", "("):
                items = [sum_()]
                while peek() == ("op", ","):
                    take()
                    if peek() == ("op", ")"):
                        break
                    items.append(sum_())
                take("op", ")")
                return items[0] if len(items) == 1 else list(items)
            if t == ("op", "["):
                if peek() == ("op", "]"):
                    take()
                    return []
                first = sum_()
                if peek() == ("op", ";"):
                    take()
                    n = int(sum_())
                    take("op", "]")
                    return [first] * n
                items = [first]
                while peek() == ("op", ","):
                    take()
                    if peek() == ("op", "]"):
                        break
                    items.append(sum_())
                take("op", "]")
                return items
            if t[0] == "path":
                if peek() == ("op", "("):
                    take()
                    args = []
                    while peek() != ("op", ")"):
                        args.append(sum_())
                        if peek() == ("op", ","):
                            take()
                    take("op", ")")
                    return self.call(t[1], args, module)
                return self.lookup(t[1], module, env)
            raise TokenError(f"unexpected {t[1]!r} in {expr!r}")

        v = sum_()
        if pos[0] != len(toks):
            raise TokenError(f"trailing {peek()[1]!r} in {expr!r}")
        return v

    def call(self, path: str, args: list, module: tuple):
        name = path.split("::")[-1]
        fn = self.fns.get(name)
        if not fn:
            raise TokenError(f"unknown function {path!r}")
        body = fn.body.strip()
        if re.search(r"\blet\b|\breturn\b|\bif\b|\bmatch\b", body) or ";" in body.rstrip(";"):
            raise TokenError(f"const fn {name} ({fn.file.name}:{fn.line}) is not a single expression")
        if len(args) != len(fn.params):
            raise TokenError(f"{name} takes {len(fn.params)} arguments, got {len(args)}")
        # a helper's own names resolve where it is defined, not where it is called from
        return self.eval(body, fn.module, dict(zip(fn.params, args)))


# ---- output ------------------------------------------------------------------------------------

def _is_colour(v) -> bool:
    return isinstance(v, list) and len(v) == 4 and all(isinstance(x, float) for x in v)


def css_colour(v: list) -> str:
    r, g, b = (max(0, min(255, round(x * 255))) for x in v[:3])
    a = max(0.0, min(1.0, v[3]))
    if a >= 0.9995:
        return f"#{r:02x}{g:02x}{b:02x}"
    return f"rgba({r}, {g}, {b}, {round(a, 3):g})"


def var_name(c: Const, primitive: bool, suffix: str = "") -> str:
    parts = (["prim"] if primitive else []) + list(c.module) + [c.name]
    return PREFIX + "-".join(parts).lower().replace("_", "-") + suffix


def collect(sources: list, lenient: bool = False, warn=None) -> dict:
    ev = Evaluator(sources)
    groups = {"primitives": [], "colours": [], "lengths": []}
    seen = set()
    for src in sources:
        for c in src.consts:
            if (c.module, c.name) in seen:
                continue
            seen.add((c.module, c.name))
            is_colour_type = c.ty == "[f32;4]" or re.fullmatch(r"\[\[f32;4\];\d+\]", c.ty)
            is_length = c.module in PX_MODULES and c.ty in ("f32", "c_int", "i32", "u32", "usize")
            if not (is_colour_type or is_length):
                continue
            try:
                v = ev.value(c)
            except TokenError as e:
                if not lenient:
                    raise
                (warn or (lambda m: print(m, file=sys.stderr)))(f"skipped: {e}")
                continue
            if is_length:
                groups["lengths"].append({"var": var_name(c, False), "value": f"{v:g}px", "rust": c.name,
                                          "module": "::".join(c.module), "doc": c.doc})
                continue
            primitive = (not c.public and not c.module) or (c.file.name == "tokens.rs" and c.name.startswith("NEUTRAL_"))
            group = groups["primitives" if primitive else "colours"]
            values = [v] if _is_colour(v) else list(v)
            for k, item in enumerate(values):
                if not _is_colour(item):
                    raise TokenError(f"{c.file.name}:{c.line}: {c.name} is not a colour")
                group.append({"var": var_name(c, primitive, "" if len(values) == 1 else f"-{k}"),
                              "value": css_colour(item), "rust": "::".join(c.module + (c.name,)),
                              "doc": c.doc})
    return groups


def render_css(groups: dict) -> str:
    titles = {
        "primitives": "Primitives: palette stops, private to theme.rs. Mock-ups should use the roles below.",
        "colours": "Colour roles: what a colour is FOR (theme.rs, DESIGN.md 'Colour is two layers').",
        "lengths": "Lengths: the type ladder (size), the spacing scale (space) and panel widths (layout), at 1920x1080.",
    }
    out = ["/* Generated by tools/design-tokens-css.py from rust-modules/gfx/src/gfx/tokens.rs and",
           "   rust-modules/ui/src/theme.rs. Do not edit; re-run the script. */", ":root {"]
    for key in ("primitives", "colours", "lengths"):
        out.append(f"  /* {titles[key]} */")
        for t in groups[key]:
            note = t["rust"] + (f" · {t['doc']}" if t["doc"] else "")
            out.append(f"  {t['var']}: {t['value']}; /* {note} */")
    out.append("}")
    return "\n".join(out) + "\n"


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("-o", "--out", type=Path, help="write here instead of stdout")
    ap.add_argument("--json", action="store_true", help="JSON instead of CSS")
    ap.add_argument("--lenient", action="store_true", help="skip a constant that cannot be evaluated, with a warning")
    ap.add_argument("--source", type=Path, action="append", help="read these files instead of the two token files")
    args = ap.parse_args(argv)
    try:
        sources = [scan(p) for p in (args.source or SOURCES)]
        groups = collect(sources, lenient=args.lenient)
    except (TokenError, OSError) as e:
        print(f"design-tokens-css: {e}", file=sys.stderr)
        return 1
    text = json.dumps(groups, indent=2, ensure_ascii=False) + "\n" if args.json else render_css(groups)
    if args.out:
        args.out.write_text(text, encoding="utf-8")
    else:
        sys.stdout.write(text)
    return 0


if __name__ == "__main__":
    sys.exit(main())
