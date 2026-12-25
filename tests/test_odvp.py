"""Two generated tables reproduce the indirect _Q09 -> ODVP -> GBAP call."""
import contextlib
import io
import json
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest

import acpi_lock_order as tool
from test_tool import EXEC, IASL, fixture


def dsdt():
    src = fixture().replace("Device (PC00)", r"""
External (\_SB.IETM.ODVP, MethodObj)
Scope (\_SB) {
Device (PC00)""").rstrip() + "}\n"
    return src.replace("Release (ECMX)\n}", "Release (ECMX)\n \\_SB.IETM.ODVP ()\n}")


SSDT = r'''DefinitionBlock ("", "SSDT", 2, "DptfTb", "DptfTabl", 0x1000) {
External (\_SB.PC00.LPCB.EC0.ECMX, MutexObj)
External (\_SB.PC00.LPCB.EC0.GBAP, MethodObj)
Scope (\_SB) {
    Device (IETM) {
        Name (_HID, "TEST0002")
        Method (ODVP, 0, Serialized) {
            Acquire (\_SB.PC00.LPCB.EC0.ECMX, 0xFFFF)
            Local0 = \_SB.PC00.LPCB.EC0.GBAP ()
            If (Local0) { Local1 = 99 } Else { Local1 = Zero }
            Release (\_SB.PC00.LPCB.EC0.ECMX)
            Return (Local1)
        }
    }
}
}'''


@unittest.skipUnless(IASL, "iasl required")
class PairedTables(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)
        self.dsdt = self.compile("d", dsdt())
        self.ssdt = self.compile("s", SSDT)
        self.out = self.dir / "pair"
        self.args = ["--iasl", IASL, "build", "--input", str(self.dsdt), "--output", str(self.out)]

    def compile(self, name, source):
        path = self.dir / (name + ".dsl")
        path.write_text(source)
        tool.run_iasl(IASL, ["-oa", path])
        return path.with_suffix(".aml")

    def cli(self, args):
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            return tool.main(args)

    def test_dsdt_only_would_leave_indirect_deadlock(self):
        with self.assertRaises(SystemExit):
            self.cli(self.args)
        self.assertFalse(self.out.exists())

    def test_wrong_table_or_scope_rejected(self):
        for source in (SSDT.replace("DptfTabl", "OTHER"), SSDT.replace("LPCB", "LPC0"),
                       SSDT.replace("IETM", "IET2"), SSDT.replace("0x1000", "0xFFFFFFFF")):
            path = self.compile("bad", source)
            with self.subTest(source=source), self.assertRaises(SystemExit):
                self.cli(self.args + ["--ssdt", str(path)])
            self.assertFalse(self.out.exists())

    def test_refuse_ambiguous_or_nested_sequences(self):
        for source in (SSDT.replace("Serialized", "NotSerialized"),
                       SSDT.replace("0xFFFF", "Zero"),
                       SSDT.replace("Acquire", "If (One) { Acquire").replace("Return", "} Return"),
                       SSDT.replace("If (Local0)", r"Local0 = \_SB.PC00.LPCB.EC0.GBAP () If (Local0)"),
                       SSDT.replace("Release", r"Acquire (\_SB.PC00.LPCB.EC0.ECMX, 0xFFFF) Release")):
            with self.subTest(source=source), self.assertRaises(tool.Unsupported):
                tool.analyze_odvp(source, ("_SB_", "PC00", "LPCB", "EC0_"))

    def test_reject_unrelated_calls_or_conditional_unlock(self):
        for source in (dsdt().replace(r"\_SB.IETM.ODVP ()", r"\_SB.IET2.ODVP ()"),
                       dsdt().replace("Release (ECMX)\n", "If (Local0) { Release (ECMX) }\n"),
                       dsdt().replace("Release (ECMX)\n", "BSTA () Release (ECMX)\n")):
            with self.subTest(source=source), self.assertRaises(tool.Unsupported):
                tool.paired_inputs(source, self.ssdt.read_bytes(), self.dir, IASL)

    def test_malformed_pair_manifest(self):
        self.cli(self.args + ["--ssdt", str(self.ssdt)])
        path = self.out / "manifest.json"
        data = json.loads(path.read_text())
        for bad in ([], dict(data, ssdt=None), dict(data, ssdt={}), dict(data, format_version=1)):
            path.write_text(json.dumps(bad))
            with self.assertRaises(SystemExit):
                self.cli(["verify", "--manifest", str(path), "--input", str(self.out / "DSDT-fixed.aml"),
                          "--ssdt", str(self.out / "SSDT-fixed.aml")])

    def test_pair_archive_and_verify(self):
        self.assertEqual(self.cli(self.args + ["--ssdt", str(self.ssdt)]), 0)
        manifest = self.out / "manifest.json"
        data = json.loads(manifest.read_text())
        self.assertEqual(data["ssdt"]["oem_revision"], 0x1001)
        self.assertEqual(data["ssdt"]["original_size"], data["ssdt"]["fixed_size"])
        self.assertTrue(data["ssdt"]["methods"][0]["baseline_roundtrip_exact"])
        fixed = self.out / "SSDT-fixed.aml"
        with self.assertRaises(tool.Unsupported):
            tool.verify_odvp_swap(self.ssdt.read_bytes(), fixed.read_bytes()[:-1] + b"\xff",
                                  ("_SB_", "PC00", "LPCB", "EC0_"))
        dis = tool.disassemble(fixed.read_bytes(), self.dir, "check", IASL)
        self.assertLess(dis.index("Local0 ="), dis.index("Acquire ("))
        with self.assertRaises(tool.Unsupported):
            tool.analyze_odvp(dis, ("_SB_", "PC00", "LPCB", "EC0_"))
        if shutil.which("bsdtar"):
            for sig in ("DSDT", "SSDT"):
                payload = subprocess.check_output(["bsdtar", "-xOf", self.out / "acpi-lock-order.cpio",
                                                   "kernel/firmware/acpi/" + sig + ".aml"])
                self.assertEqual(payload, (self.out / (sig + "-fixed.aml")).read_bytes())
        cmd = ["verify", "--manifest", str(manifest), "--input", str(self.out / "DSDT-fixed.aml")]
        self.assertEqual(self.cli(cmd + ["--ssdt", str(fixed)]), 0)
        for extra in ([], ["--ssdt", str(self.ssdt)], ["--ssdt", str(self.dsdt)]):
            with self.assertRaises(SystemExit):
                self.cli(cmd + extra)

    @unittest.skipUnless(EXEC, "acpiexec required")
    def test_execute_both_tables(self):
        self.cli(self.args + ["--ssdt", str(self.ssdt)])
        for d, s in ((self.dsdt, self.ssdt), (self.out / "DSDT-fixed.aml", self.out / "SSDT-fixed.aml")):
            run = subprocess.run([EXEC, "-di", "-b", r"execute \_SB.PC00.LPCB.EC0.RUN;execute \_SB.IETM.ODVP",
                                  d, s], capture_output=True, text=True, timeout=10, check=True)
            log = run.stdout + run.stderr
            self.assertNotIn("ACPI Error", log)
            for value in (42, 43, 99):
                self.assertIn(f"[Integer] = {value:016X}", log)
