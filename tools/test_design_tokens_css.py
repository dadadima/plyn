#!/usr/bin/env python3
"""tools/design-tokens-css.py: evaluating token expressions, scoping, cfg twins, strictness, and the real token files."""
from __future__ import annotations

import contextlib
import importlib.util
import io
import json
import sys
import unittest
from pathlib import Path

spec = importlib.util.spec_from_file_location("tokens_css", Path(__file__).with_name("design-tokens-css.py"))
t = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = t  # dataclasses resolve their module through sys.modules
spec.loader.exec_module(t)

FIXTURE = '''
pub const fn rgb8(r: u8, g: u8, b: u8) -> [f32; 4] {
    [r as f32 / 255.0, g as f32 / 255.0, b as f32 / 255.0, 1.0]
}
pub const fn with_a(c: [f32; 4], a: f32) -> [f32; 4] {
    [c[0], c[1], c[2], a]
}
// a primitive: private, so it is a palette stop rather than a role
const COOL_0: [f32; 4] = rgb8(0xf7, 0xfa, 0xfc);
const HALF: f32 = 0.5;
/// Primary reading text. The rest of the doc is not repeated.
pub const TEXT_PRIMARY: [f32; 4] = COOL_0;
pub const DIM: [f32; 4] = with_a(COOL_0, HALF);
#[cfg(not(feature = "x"))]
pub const TWIN: [f32; 4] = COOL_0;
#[cfg(feature = "x")]
pub const TWIN: [f32; 4] = rgb8(1, 2, 3);
pub mod alert {
    pub const INK: [f32; 4] = super::with_a(super::COOL_0, 1.0 - 0.25);
    pub const RAMP: [[f32; 4]; 2] = [INK, super::TEXT_PRIMARY];
}
pub mod space {
    /// Default gap.
    pub const MD: f32 = 24.0;
}
fn not_a_token() {
    const INNER: [f32; 4] = [0.0, 0.0, 0.0, 1.0];
}
#[cfg(test)]
mod tests {
    const TEST_ONLY: [f32; 4] = [1.0, 0.0, 0.0, 1.0];
}
'''


def tokens(src: str, **kw) -> dict:
    groups = t.collect([t.scan(Path("fixture.rs"), text=src)], **kw)
    return {e["var"]: e for g in groups.values() for e in g}


class Evaluate(unittest.TestCase):
    def setUp(self):
        self.tok = tokens(FIXTURE)

    def test_primitive_and_role(self):
        self.assertEqual(self.tok["--plyn-prim-cool-0"]["value"], "#f7fafc")
        self.assertEqual(self.tok["--plyn-text-primary"]["value"], "#f7fafc")
        self.assertEqual(self.tok["--plyn-text-primary"]["doc"], "Primary reading text.")

    def test_const_fn_bodies_are_read_from_the_source(self):
        self.assertEqual(self.tok["--plyn-dim"]["value"], "rgba(247, 250, 252, 0.5)")

    def test_modules_super_paths_and_arithmetic(self):
        self.assertEqual(self.tok["--plyn-alert-ink"]["value"], "rgba(247, 250, 252, 0.75)")
        self.assertEqual(self.tok["--plyn-alert-ramp-0"]["value"], "rgba(247, 250, 252, 0.75)")
        self.assertEqual(self.tok["--plyn-alert-ramp-1"]["value"], "#f7fafc")

    def test_lengths_in_px(self):
        self.assertEqual(self.tok["--plyn-space-md"]["value"], "24px")

    def test_the_default_build_twin_wins(self):
        self.assertEqual(self.tok["--plyn-twin"]["value"], "#f7fafc")

    def test_function_bodies_and_test_modules_are_not_tokens(self):
        names = " ".join(self.tok)
        self.assertNotIn("inner", names)
        self.assertNotIn("test-only", names)


class Strictness(unittest.TestCase):
    BROKEN = FIXTURE + "pub const NEW: [f32; 4] = brand_new_helper(COOL_0);\n"

    def test_an_unknown_function_is_an_error_naming_file_and_line(self):
        with self.assertRaises(t.TokenError) as cm:
            tokens(self.BROKEN)
        self.assertIn("fixture.rs:", str(cm.exception))
        self.assertIn("brand_new_helper", str(cm.exception))

    def test_lenient_skips_it_with_a_warning(self):
        warnings = []
        tok = tokens(self.BROKEN, lenient=True, warn=warnings.append)
        self.assertNotIn("--plyn-new", tok)
        self.assertEqual(len(warnings), 1)

    def test_a_const_fn_with_statements_is_refused(self):
        src = FIXTURE + "pub const fn odd(a: f32) -> [f32; 4] { let b = a; [b, b, b, 1.0] }\n" \
                        "pub const ODD: [f32; 4] = odd(0.5);\n"
        with self.assertRaises(t.TokenError) as cm:
            tokens(src)
        self.assertIn("not a single expression", str(cm.exception))


class RealTokens(unittest.TestCase):
    """The checked-in token files evaluate completely, and a few values DESIGN.md names still hold."""

    @classmethod
    def setUpClass(cls):
        cls.groups = t.collect([t.scan(p) for p in t.SOURCES])
        cls.tok = {e["var"]: e["value"] for g in cls.groups.values() for e in g}

    def test_known_values(self):
        self.assertEqual(self.tok["--plyn-text-primary"], "#f7fafc")
        self.assertEqual(self.tok["--plyn-surface-app"], "#2c2c2e")
        self.assertEqual(self.tok["--plyn-size-caption"], "24px")
        self.assertEqual(self.tok["--plyn-size-hero"], "72px")

    def test_every_group_is_populated(self):
        for name, group in self.groups.items():
            self.assertGreater(len(group), 10, name)

    def test_css_comments_never_close_early(self):
        for line in t.render_css(self.groups).splitlines():
            if line.lstrip().startswith("--plyn-"):
                self.assertEqual(line.count("*/"), 1, line)

    def test_main_writes_json(self):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(t.main(["--json"]), 0)
        self.assertIn("colours", json.loads(out.getvalue()))


if __name__ == "__main__":
    unittest.main()
