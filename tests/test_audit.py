"""Lock order candidates from small ASL fragments, independent of iasl."""
import unittest

from audit_locks import audit


class AuditTests(unittest.TestCase):
    def test_cross_table_inversion(self):
        ec = r"""Scope (\_SB) {
            Device (EC0) {
                Mutex (ECMX, 0)
                Method (READ, 0, Serialized) { Acquire (ECMX, 0xFFFF) Release (ECMX) }
                Method (POLL, 0, NotSerialized) { Acquire (ECMX, 0xFFFF) \AUX0 () Release (ECMX) }
            }
        }"""
        aux = r"""Method (AUX0, 0, NotSerialized) { \_SB.EC0.READ () }"""
        report = audit([ec, aux])
        self.assertEqual(len(report["cyclic_edges"]), 2)
        self.assertEqual({e["held"] for e in report["cyclic_edges"]},
                         {r"\_SB_.EC0_.ECMX", r"\_SB_.EC0_.READ"})
        fixed = ec.replace("0, Serialized", "0, NotSerialized")
        self.assertFalse(audit([fixed, aux])["cyclic_edges"])

    def test_conditional_exit_and_unresolved_reference(self):
        src = """Mutex (LOCK, 0)
        Method (METH, 1, Serialized) { Acquire (LOCK, 0xFFFF) Release (LOCK) }
        Method (WORK, 1, NotSerialized) {
            Acquire (LOCK, 0xFFFF)
            If (Arg0) { Release (LOCK) Return (Zero) }
            METH (EXT0 ())
            Release (LOCK)
        }"""
        report = audit([src])
        self.assertEqual(len(report["cyclic_edges"]), 2)
        self.assertEqual(report["unresolved_calls"], {"EXT0": 1})
        self.assertEqual(report["unresolved_under_explicit_lock"],
                         [{"caller": r"\WORK", "held": r"\LOCK", "target": "EXT0"}])

    def test_same_leaf_in_another_scope_does_not_resolve(self):
        src = r"""Mutex (LOCK, 0)
        Method (WORK, 0, NotSerialized) {
            Acquire (LOCK, 0xFFFF)
            \ABC0.READ ()
            Release (LOCK)
            /* \ABC1.READ () */
        }
        Scope (\ABC1) {
            Method (READ, 0, Serialized) { Acquire (\LOCK, 0xFFFF) Release (\LOCK) }
        }"""
        report = audit([src])
        self.assertFalse(report["cyclic_edges"])
        self.assertEqual(report["unresolved_calls"], {r"\ABC0.READ": 1})
