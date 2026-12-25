"""Generate mock sensor registers. Exercise both direct and nested reads."""
import contextlib
import io
import json
from pathlib import Path
import subprocess
import tempfile
import unittest

import acpi_lock_order as tool
from test_odvp import dsdt, SSDT
from test_tool import EXEC, IASL


def sensor_fixture():
    source = dsdt().replace('"TEST  ", "LOCKTEST"', '"HPQOEM", "8B63    "')
    ec = r"\_SB.PC00.LPCB.EC0."
    sensor = r"""
    Name (ECRG, One) Name (BRC, 0x1234) Name (FRDC, 11) Name (FR2C, 22)
    Method (EC19, 0, Serialized) {
        Local0 = 0xFFFF
        Acquire (ECMX, 0xFFFF)
        If (ECRG) { Local0 = BRC }
        Release (ECMX)
        Return (Local0)
    }
    Method (NEST, 1) {
        ECRG = Arg0
        Acquire (ECMX, 0xFFFF)
        Local0 = EC19 ()
        Local1 = \_TZ.GFVE (One)
        Local2 = \_TZ.GFVE (2)
        Local3 = \_TZ.GFVE (3)
        Release (ECMX)
        Return (Local0 + Local1 + Local2 + Local3)
    }
    """
    fan = r"""
    Scope (\_TZ) {
        Method (GFVE, 1, Serialized) {
            Local0 = Zero
            If (@ECRG) {
                Acquire (@ECMX, 0xFFFF)
                If (Arg0 == One) { Local0 = @FRDC }
                ElseIf (Arg0 == 2) { Local0 = @FR2C }
                Release (@ECMX)
            }
            Return (Local0)
        }
    }
    """.replace("@", ec)
    source = source.replace('Mutex (ECMX, 0)', 'Mutex (ECMX, 0)' + sensor)
    return source.rstrip()[:-1] + fan + '}'


@unittest.skipUnless(IASL, "iasl required")
class ReaderTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)
        self.ssdt = self.compile("companion", SSDT)

    def compile(self, name, src):
        path = self.dir / (name + ".dsl")
        path.write_text(src)
        tool.run_iasl(IASL, ["-oa", path])
        return path.with_suffix(".aml")

    def build(self, src, name, harden=True):
        input_path = self.compile("input", src)
        out = self.dir / name
        args = ["--iasl", IASL, "build", "--input", str(input_path), "--ssdt", str(self.ssdt),
                "--output", str(out)]
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            tool.main(args + (["--harden-readers"] if harden else []))
        return out

    def test_exact_changes(self):
        before = self.build(sensor_fixture(), "pair", False)
        after = self.build(sensor_fixture(), "extra")
        self.assertEqual((before / "SSDT-fixed.aml").read_bytes(), (after / "SSDT-fixed.aml").read_bytes())
        a, b = ((d / "DSDT-fixed.aml").read_bytes() for d in (before, after))
        self.assertEqual(len(a), len(b))
        self.assertEqual([x ^ y for x, y in zip(a[36:], b[36:]) if x != y], [8, 8])
        for name in ("GFVE", "EC19"):
            self.assertTrue(any(m["path"].endswith("." + name) for m in
                                json.loads((after / "manifest.json").read_text())["methods"]))

    def test_unreviewed_variants_fail_closed(self):
        for old, new in [("8B63", "8B64"), ("FR2C }", "FRDC }"), ("Local0 = BRC", "BRC = One"),
                         ("_TZ", "_SB"), ("0xFFFF", "0x0FFF"), ("EC19", "EC29")]:
            with self.subTest(change=new), self.assertRaises(SystemExit):
                self.build(sensor_fixture().replace(old, new), "bad")
            self.assertFalse((self.dir / "bad").exists())

    @unittest.skipUnless(EXEC, "acpiexec required")
    def test_nested_reads_and_unavailable_region(self):
        for harden in (False, True):
            folder = self.build(sensor_fixture(), str(harden), harden)
            commands = (r"execute \_SB.PC00.LPCB.EC0.NEST 1;execute \_TZ.GFVE 2;"
                        r"execute \_SB.PC00.LPCB.EC0.NEST 0;execute \_TZ.GFVE 2")
            result = subprocess.run([EXEC, "-di", "-b", commands, folder / "DSDT-fixed.aml",
                                     folder / "SSDT-fixed.aml"], capture_output=True, text=True,
                                    check=True, timeout=15)
            log = result.stdout + result.stderr
            self.assertNotIn("ACPI Error", log)
            values = [int(line.split("=")[-1], 16) for line in log.splitlines() if "[Integer] =" in line]
            self.assertEqual(values, [0x1234 + 11 + 22, 22, 0xFFFF, 0])
