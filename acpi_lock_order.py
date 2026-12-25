#!/usr/bin/env python3
"""Build a local ACPI override for a recognized GBAP/ECMX lock inversion.

No kernel memory, firmware, boot configuration, or system files are written.
"""
from __future__ import annotations

import argparse
from dataclasses import dataclass
import difflib
import hashlib
import json
from pathlib import Path
import re
import shutil
import stat
import struct
import subprocess
import tempfile


class Unsupported(ValueError):
    """Input cannot be safely handled by this narrow transformation."""


def require(condition, message):
    if not condition:
        raise Unsupported(message)


def sha(data):
    return hashlib.sha256(data).hexdigest()


def validate_table(data, signature=b"DSDT"):
    require(36 <= len(data) <= 16 * 1024 * 1024, "Invalid table size")
    require(data[:4] == signature, "Expected a single raw " + signature.decode() + " table")
    require(struct.unpack_from("<I", data, 4)[0] == len(data), "Table length mismatch")
    require(sum(data) % 256 == 0, "Invalid ACPI checksum")


def mask_noncode(source):
    """Hide comments/strings while preserving character positions and newlines."""
    token = r'"(?:\\.|[^"\\])*"|/\*[\s\S]*?\*/|//[^\n]*'

    def blank(match):
        return "\n".join(" " * len(line) for line in match[0].split("\n"))

    return re.sub(token, blank, source)


def matching(mask, start, opening="(", closing=")"):
    depth = 1
    for pos in range(start + 1, len(mask)):
        depth += (mask[pos] == opening) - (mask[pos] == closing)
        if depth == 0:
            return pos
    raise Unsupported("Unbalanced disassembly")


def canonical_name(name):
    name = re.sub(r"\s", "", name)
    absolute = name.startswith("\\")
    name = name.lstrip("\\")
    up = len(name) - len(name.lstrip("^"))
    name = name[up:]
    parts = name.split(".") if name else []
    require(all(re.fullmatch(r"[A-Z_][A-Z0-9_]{0,3}", p) for p in parts), "Unsupported ACPI name: " + name)
    return absolute, up, tuple(p.ljust(4, "_") for p in parts)


def resolve(name, parent):
    absolute, up, parts = canonical_name(name)
    require(up <= len(parent), "ACPI parent prefix exceeds scope")
    return (() if absolute else parent[:len(parent) - up]) + parts


def path_text(parts):
    return "\\" + ".".join(parts)


@dataclass
class Node:
    kind: str
    name: str
    args: list[str]
    start: int
    brace: int
    end: int
    parents: list
    path: tuple
    depth: int = 0


def parse_nodes(source):
    mask = mask_noncode(source)
    # Include anonymous blocks (If, Buffer, etc.) so a hidden container
    # around either method still fails the package-length safety check.
    depth = 0
    nodes, active = [], []
    pattern = r"\b(DefinitionBlock|Scope|Device|Method|Processor|PowerResource|ThermalZone)\s*\(|[{}]"
    for m in re.finditer(pattern, mask):
        if m[0] == "{":
            depth += 1
            continue
        if m[0] == "}":
            depth -= 1
            require(depth >= 0, "Unbalanced disassembly")
            if active and active[-1].depth == depth:
                active.pop().end = m.end()
            continue
        paren = mask.index("(", m.start())
        close = matching(mask, paren)
        brace = close + 1
        while brace < len(mask) and mask[brace].isspace():
            brace += 1
        require(brace < len(mask) and mask[brace] == "{", "Expected declaration body")
        require(not active or active[-1].brace < m.start(), "Overlapping declarations")
        require("{" not in mask[paren:close] and "}" not in mask[paren:close], "Unexpected declaration arguments")
        args = [s.strip() for s in source[paren + 1:close].split(",")]
        parents = active.copy()
        parent_path = parents[-1].path if parents else ()
        path = () if m[1] == "DefinitionBlock" else resolve(args[0], parent_path)
        node = Node(m[1], args[0], args, m.start(), brace, 0, parents, path, depth)
        nodes.append(node)
        active.append(node)
    require(depth == 0 and not active, "Unbalanced disassembly")
    return mask, nodes


def read_pkg(data, pos):
    require(0 <= pos < len(data), "Package outside table")
    width = 1 + (data[pos] >> 6)
    require(width == 1 or not data[pos] & 0x30, "Reserved AML package-length bits are set")
    require(pos + width <= len(data), "Truncated AML package length")
    length = data[pos] & (15 if width > 1 else 63)
    for i in range(width - 1):
        length |= data[pos + i + 1] << (4 + 8 * i)
    require(length >= width, "Invalid AML package length")
    return length, width


def encode_pkg(body_size):
    require(body_size >= 0, "Negative AML package body size")
    for width in range(1, 5):
        length = body_size + width
        if length < (64 if width == 1 else 1 << (4 + 8 * (width - 1))):
            if width == 1:
                return bytes([length])
            return bytes([((width - 1) << 6) | (length & 15)]) + bytes(
                (length >> (4 + 8 * i)) & 255 for i in range(width - 1))
    raise Unsupported("AML package exceeds format limit")


def read_name(data, pos):
    start = pos
    if data[pos] == 0x5C:
        pos += 1
    while pos < len(data) and data[pos] == 0x5E:
        pos += 1
    prefix = data[start:pos].decode("ascii")
    require(pos < len(data), "Truncated AML name")
    if data[pos] == 0x2E:
        count, pos = 2, pos + 1
    elif data[pos] == 0x2F:
        require(pos + 1 < len(data), "Truncated MultiName")
        count, pos = data[pos + 1], pos + 2
        require(count > 0, "Empty MultiName")
    else:
        count = 1
    end = pos + count * 4
    require(end <= len(data), "Truncated NameSeg")
    names = [data[p:p + 4].decode("ascii") for p in range(pos, end, 4)]
    require(all(re.fullmatch(r"[A-Z_][A-Z0-9_]{3}", n) for n in names), "Invalid NameSeg")
    return canonical_name(prefix + ".".join(names)), end


OPS = {"Scope": b"\x10", "Device": b"\x5b\x82", "Method": b"\x14",
       "Processor": b"\x5b\x83", "PowerResource": b"\x5b\x84", "ThermalZone": b"\x5b\x85"}


def declarations(data, node):
    op = OPS[node.kind]
    found = []
    start = 36
    while (pos := data.find(op, start)) >= 0:
        start = pos + 1
        try:
            length, width = read_pkg(data, pos + len(op))
            name, body = read_name(data, pos + len(op) + width)
            end = pos + len(op) + length
            if name == canonical_name(node.name) and body < end <= len(data):
                found.append((pos, end, pos + len(op), width))
        except (Unsupported, UnicodeDecodeError, IndexError):
            continue
    return found


def locate(data, node):
    chain = [p for p in node.parents if p.kind != "DefinitionBlock"] + [node]
    options = [[]]
    for item in chain:
        require((item.kind in OPS and item.kind != "Method") or item is node, "Nested method unsupported")
        candidates = declarations(data, item)
        options = [path + [candidate] for path in options for candidate in candidates
                   if not path or path[-1][0] < candidate[0] < candidate[1] <= path[-1][1]]
        require(len(options) <= 1000, "Ambiguous declaration search")
    require(len(options) == 1, "Cannot unambiguously locate " + path_text(node.path))
    return options[0]


def analyze(source):
    mask, nodes = parse_nodes(source)
    names = ("_Q08", "_Q09", "GBAP")
    scopes = {}
    for node in nodes:
        if node.kind == "Method" and node.path and node.path[-1] in names:
            scope = scopes.setdefault(node.path[:-1], {})
            scope.setdefault(node.path[-1], []).append(node)
    groups = [s for s in scopes.values() if len(s) == len(names)]
    require(len(groups) == 1 and all(len(v) == 1 for v in groups[0].values()),
            "Need exactly one _Q08/_Q09/GBAP group in the same scope")
    q08, q09, gbap = (groups[0][name][0] for name in names)
    for q in (q08, q09):
        require(len(q.args) == 3 and q.args[1:] == ["0", "NotSerialized"], "Unexpected query signature")
        # No hidden If/Else/Buffer packages may surround a declaration we resize.
        require(q.depth == len(q.parents), "Conditional or unsupported declaration container")
    require(len(gbap.args) == 3 and gbap.args[1:] == ["0", "Serialized"], "GBAP must be a zero-argument Serialized method")
    require(re.search(r"Acquire\s*\(\s*ECMX\s*,\s*0xFFFF\s*\)", mask[gbap.brace:gbap.end]), "GBAP does not acquire ECMX")
    changed = {}
    for q in (q08, q09):
        text = source[q.start:q.end]
        masked = mask[q.start:q.end]
        if q is q08:
            pattern = r"Acquire\s*\(\s*ECMX\s*,\s*0xFFFF\s*\)\s*If\s*\(\s*\(\s*GBAP\s*\(\s*\)\s*==\s*One\s*\)\s*\)"
            locals_used = set(re.findall(r"\bLocal[0-7]\b", masked))
            free = next(("Local" + str(i) for i in range(8) if "Local" + str(i) not in locals_used), None)
            require(free is not None, "_Q08 has no unused local for the battery-presence snapshot")
            replacement = f"{free} = GBAP ()\n                Acquire (ECMX, 0xFFFF)\n                If (({free} == One))"
        else:
            pattern = r"Acquire\s*\(\s*ECMX\s*,\s*0xFFFF\s*\)\s*(Local[0-7])\s*=\s*GBAP\s*\(\s*\)"
            replacement = None
        matches = list(re.finditer(pattern, masked))
        require(len(matches) == 1, "Unrecognized or already-fixed " + q.name + " lock sequence")
        m = matches[0]
        locks = list(re.finditer(r"\b(Acquire|Release)\s*\(\s*([^,)]+)", masked))
        require([(x[1], x[2].strip()) for x in locks] == [("Acquire", "ECMX"), ("Release", "ECMX")],
                q.name + " has additional or unsupported explicit locking")
        require(locks[0].start() == m.start(), "Rewrite does not begin at the only lock acquisition")
        for lock in locks:
            require(masked.count("{", 0, lock.start()) - masked.count("}", 0, lock.start()) == 1,
                    "Conditional lock sequence requires manual review")
        critical_calls = list(re.finditer(r"\bGBAP\s*\(\s*\)", masked[locks[0].end():locks[1].start()]))
        require(len(critical_calls) == 1, "Additional GBAP call under ECMX requires manual review")
        check_calls(masked[locks[0].end():locks[1].start()])
        line_start = text.rfind("\n", 0, m.start()) + 1
        indent = re.match(r"[ \t]*", text[line_start:m.start()])[0]
        require("/*" not in text[m.start():m.end()] and "//" not in text[m.start():m.end()], "Comments inside rewrite span require manual review")
        if replacement is None:
            replacement = f"{m[1]} = GBAP ()\n                Acquire (ECMX, 0xFFFF)"
        replacement = replacement.replace("\n                ", "\n" + indent)
        changed[q.name] = text[:m.start()] + replacement + text[m.end():]
    return q08, q09, changed


def check_calls(critical):
    calls = re.findall(r"\b([A-Z_][A-Z0-9_]{0,3})\s*\(", critical)
    require(calls == ["GBAP"] and not re.search(r"\bReturn\b", critical),
            "Unexpected method call or early return under ECMX")


def analyze_odvp(source, ec_scope):
    """Recognize one unconditional, adjacent Acquire/Store pair in DptfTabl."""
    mask, nodes = parse_nodes(source)
    targets = [n for n in nodes if n.kind == "Method" and n.path[-1] == "ODVP"]
    require(len(targets) == 1 and targets[0].path == ("_SB_", "IETM", "ODVP"),
            "Need exactly one ODVP at the expected IETM path")
    node = targets[0]
    require(node.depth == len(node.parents) and node.args == ["ODVP", "0", "Serialized"],
            "Unexpected ODVP container or signature")
    body = mask[node.brace + 1:node.end - 1]
    path = r"\\(?:[A-Z_][A-Z0-9_]{0,3}\.)+"
    pattern = (rf"(?P<lock>Acquire\s*\(\s*(?P<ec>{path})ECMX\s*,\s*0xFFFF\s*\))"
               rf"(?P<gap>\s+)(?P<store>Local0\s*=\s*(?P=ec)GBAP\s*\(\s*\))")
    pair = re.search(pattern, body)
    require(pair is not None and resolve(pair["ec"][:-1], ()) == ec_scope,
            "ODVP must acquire the query ECMX immediately before reading its GBAP")
    release = re.search(r"Release\s*\(\s*" + re.escape(pair["ec"]) + r"ECMX\s*\)", body)
    require(release is not None and release.start() > pair.end() and
            re.findall(r"\b(Acquire|Release|GBAP)\b", body) == ["Acquire", "GBAP", "Release"],
            "Unexpected locks or battery calls in ODVP")
    check_calls(body[pair.start():release.start()])
    for pos in (pair.start(), release.start()):
        require(body.count("{", 0, pos) == body.count("}", 0, pos), "Conditional ODVP lock")
    start, end = node.brace + 1 + pair.start(), node.brace + 1 + pair.end()
    require(source[start:end] == pair[0], "Comments inside ODVP rewrite span")
    changed = source[node.start:start] + pair["store"] + pair["gap"] + pair["lock"] + source[end:node.end]
    return node, {node.name: changed}


def external_declarations(method, node):
    """Compiler-only placeholders; exact original byte round-trip is mandatory."""
    body = mask_noncode(method)[method.index("{") + 1:]
    names = {}
    token = r"[\\^]*(?:[A-Z_][A-Z0-9_]{0,3}\.)*[A-Z_][A-Z0-9_]{0,3}(?![A-Za-z0-9_])"
    for m in re.finditer(token, body):
        name = m[0]
        if m.start() and (body[m.start() - 1].isalnum() or body[m.start() - 1] == "_"):
            continue
        if name in ("One", "Zero", "Ones"):
            continue
        context = node.path if name.startswith("^") else node.path[:-1]
        path = resolve(name, context)
        kind = "MethodObj" if re.match(r"\s*\(", body[m.end():]) else "IntObj"
        names[path] = kind if kind == "MethodObj" else names.get(path, kind)
    for op, kind in (("Acquire", "MutexObj"), ("Release", "MutexObj"), ("Notify", "DeviceObj")):
        for m in re.finditer(op + r"\s*\(\s*(" + token + r")", body):
            names[resolve(m[1], node.path if m[1].startswith("^") else node.path[:-1])] = kind
    names[node.path[:-1]] = "DeviceObj"
    return names


def run_iasl(iasl, args):
    try:
        result = subprocess.run([iasl, *map(str, args)], capture_output=True, text=True, timeout=60)
    except (OSError, subprocess.TimeoutExpired) as e:
        raise Unsupported("iasl could not complete: " + str(e)) from e
    require(result.returncode == 0, "iasl failed; no override produced:\n" + (result.stdout + result.stderr)[-3000:])
    return result.stdout + result.stderr


def disassemble(data, directory, name, iasl):
    path = directory / (name + ".aml")
    path.write_bytes(data)
    run_iasl(iasl, ["-d", path])
    return path.with_suffix(".dsl").read_text()


def compile_methods(source, queries, directory, name, iasl):
    externals = {}
    for node in queries:
        for path, kind in external_declarations(source[node.name], node).items():
            prior = externals.get(path)
            require(prior in (None, "IntObj", kind) or kind == "IntObj", "Conflicting compiler placeholder types")
            if prior is None or kind != "IntObj":
                externals[path] = kind
    header = 'DefinitionBlock ("", "SSDT", 2, "FIXTOO", "LOCKTEST", 1) {\n'
    header += "\n".join("External (" + path_text(p) + ", " + t + ")" for p, t in sorted(externals.items()))
    text = header + "\nScope (" + path_text(queries[0].path[:-1]) + ") {\n" + "\n".join(source.values()) + "\n}}\n"
    # Keep the firmware's explicit Store/Divide encoding for exact baseline round-trip.
    text = re.sub(r"ODVA\s*=\s*\(\(BDC\s*\*\s*BDV\)\s*/\s*(0x[0-9A-Fa-f]+)\)",
                  r"Store (Divide (Multiply (BDC, BDV), \1, ), ODVA)", text)
    # iasl folds these two indexed stores into the arithmetic target otherwise.
    text = re.sub(r"(ODVX \[0x0[4A]\]) = (\([^\n]*\))", r"Store (\2, \1)", text)
    path = directory / (name + ".dsl")
    path.write_text(text)
    run_iasl(iasl, ["-oa", path])
    return path.with_suffix(".aml").read_bytes(), text


def single_method(data, name):
    node = Node("Method", name, [], 0, 0, 0, [], ())
    matches = declarations(data, node)
    require(len(matches) == 1, "Compiled method is ambiguous: " + name)
    return data[matches[0][0]:matches[0][1]]


def rewrite_table(original, source, directory, iasl):
    validate_table(original)
    (queries, changed), _ = paired_inputs(source, None, directory, iasl)
    return rewrite_methods(original, source, directory, iasl, queries, changed)


# Digests cover whole MethodOps, including the declaration, flags and body.
# These two reviewed accessors use no shared scratch objects and keep
# all hardware reads under ECMX. Never apply this to arbitrary methods.
READERS = {
    ("_TZ_", "GFVE"): (1, "7181f171d65a6d271f0f2ee0e4206f664ab83534ccdb0d66b5816ca5359fe33a"),
    ("_SB_", "PC00", "LPCB", "EC0_", "EC19"): (0, "9a47df158344078137c4eb6c5af1b8519d39311135934904a15d64c9c5179138"),
}


def reader_edits(original, source, queries, directory, iasl):
    require(original[10:24] == b"HPQOEM8B63    " and queries[0].path[:-1] == ("_SB_", "PC00", "LPCB", "EC0_"),
            "Reader hardening requires the reviewed HP 8B63 layout")
    _, nodes = parse_nodes(source)
    results = []
    for path, (argc, digest) in READERS.items():
        matches = [n for n in nodes if n.kind == "Method" and n.path == path]
        require(len(matches) == 1, "Missing or ambiguous reader " + path_text(path))
        node = matches[0]
        require(node.depth == len(node.parents) and node.args == [path[-1], str(argc), "Serialized"],
                "Unexpected reader signature or container")
        start, end, pos, width = locate(original, node)[-1]
        raw = original[start:end]
        _, flag = read_name(original, pos + width)
        require(sha(raw) == digest and original[flag] == (argc | 8),
                "Unreviewed reader bytecode for " + path_text(path))
        before = source[node.start:node.end]
        after = before.replace("Serialized", "NotSerialized", 1)
        expected = bytearray(raw)
        expected[flag - start] = argc
        for suffix, text, target in (("-original", before, raw), ("-fixed", after, expected)):
            aml, _ = compile_methods({node.name: text}, [node], directory, node.name + suffix, iasl)
            require(single_method(aml, node.name) == target, "Reader does not reproduce exact AML " + node.name)
        results.append((node, after, flag, argc, len(raw)))
    return results


def rewrite_methods(original, source, directory, iasl, queries, changed, readers=()):
    signature = original[:4]
    label = signature.decode("ascii")
    require(struct.unpack_from("<I", original, 24)[0] < 0xFFFFFFFF, "OEM revision cannot be incremented")
    before = {q.name: source[q.start:q.end] for q in queries}
    baseline, _ = compile_methods(before, queries, directory, "methods-original", iasl)
    compiled, _ = compile_methods(changed, queries, directory, "methods-fixed", iasl)
    edits, containers, method_report = [], {}, []
    for q in queries:
        chain = locate(original, q)
        start, end, _, _ = chain[-1]
        require(original[start:end] == single_method(baseline, q.name), "Original " + q.name + " does not reproduce firmware bytes exactly")
        replacement = single_method(compiled, q.name)
        edits.append((start, end, replacement))
        containers.update({x[0]: x for x in chain[:-1]})
        method_report.append({"path": path_text(q.path), "old_size": end - start, "new_size": len(replacement), "baseline_roundtrip_exact": True})
    # These fixed-width edits never resize any package.
    changed = dict(changed)
    for node, text, flag, argc, size in readers:
        edits.append((flag, flag + 1, bytes([argc])))
        changed[node.name] = text
        method_report.append({"path": path_text(node.path), "old_size": size, "new_size": size,
                              "baseline_roundtrip_exact": True, "change": "clear Serialized bit only"})
    for start, end, pkg_pos, width in sorted(containers.values(), key=lambda x: x[1] - x[0]):
        old_length, _ = read_pkg(original, pkg_pos)
        delta = sum(len(data) - (b - a) for a, b, data in edits if start < a < b <= end)
        edits.append((pkg_pos, pkg_pos + width, encode_pkg(old_length - width + delta)))
    edits.sort()
    require(all(a[1] <= b[0] for a, b in zip(edits, edits[1:])), "Overlapping edits")
    fixed = bytearray(original)
    for a, b, data in reversed(edits):
        fixed[a:b] = data
    struct.pack_into("<I", fixed, 4, len(fixed))
    revision = struct.unpack_from("<I", original, 24)[0] + 1
    struct.pack_into("<I", fixed, 24, revision)
    fixed[9] = 0
    fixed[9] = (-sum(fixed)) & 255
    validate_table(fixed, signature)
    reverse, delta = bytearray(fixed), 0
    mapped = []
    for a, b, data in edits:
        mapped.append((a + delta, a + delta + len(data), original[a:b]))
        delta += len(data) - (b - a)
    for a, b, data in reversed(mapped):
        reverse[a:b] = data
    reverse[:36] = original[:36]
    require(reverse == original, "Reverse reconstruction failed")
    expected = source
    for q in sorted([*queries, *(r[0] for r in readers)], key=lambda n: n.start, reverse=True):
        expected = expected[:q.start] + changed[q.name] + expected[q.end:]
    expected = re.sub(r'(DefinitionBlock\s*\([^\n]*,\s*)0x[0-9A-Fa-f]+(\))',
                      lambda m: m[1] + f"0x{revision:08X}" + m[2], expected, count=1)
    actual = disassemble(fixed, directory, label + "-fixed", iasl)
    require(expected[expected.index("DefinitionBlock"): ] == actual[actual.index("DefinitionBlock"): ],
            "Whole-table disassembly differs from the intended change; no override produced")
    manifest = {"format_version": 1, "experimental": True, "hardware_tested": False,
                "original_sha256": sha(original), "fixed_sha256": sha(fixed),
                "original_size": len(original), "fixed_size": len(fixed), "oem_revision": revision,
                "oem_id": original[10:16].decode("ascii", errors="replace"),
                "oem_table_id": original[16:24].decode("ascii", errors="replace"),
                "methods": method_report, "unrelated_bytes_preserved": True,
                "full_disassembly_verified": True}
    diff = "".join(difflib.unified_diff(source[source.index("DefinitionBlock"):].splitlines(True),
                                    expected[expected.index("DefinitionBlock"):].splitlines(True),
                                    fromfile=f"original/{label}.dsl", tofile=f"fixed/{label}.dsl"))
    return bytes(fixed), manifest, diff


def paired_inputs(source, ssdt, directory, iasl):
    q08, q09, edits = analyze(source)
    dsdt = ((q08, q09), edits)
    calls_odvp = bool(re.search(r"\bODVP\b", mask_noncode(source)))
    require(calls_odvp == (ssdt is not None),
            "DSDT references ODVP: supply its DptfTabl with --ssdt" if calls_odvp
            else "No ODVP dependency in this DSDT")
    if ssdt is None:
        return dsdt, None
    validate_table(ssdt, b"SSDT")
    require(ssdt[10:24] == b"DptfTbDptfTabl", "Expected DptfTb / DptfTabl SSDT")
    for q in (q08, q09):
        body = mask_noncode(source[q.brace:q.end])
        calls = list(re.finditer(r"([\\^]*(?:[A-Z_][A-Z0-9_]{0,3}\.)*ODVP)\s*\(\s*\)", body))
        require(len(calls) == 1 and calls[0].start() > body.index("Release") and
                resolve(calls[0][1], q.path) == ("_SB_", "IETM", "ODVP"),
                "Expected one post-release call to the same IETM.ODVP in each query")
    dptf = disassemble(ssdt, directory, "SSDT", iasl)
    node, changed = analyze_odvp(dptf, q08.path[:-1])
    return dsdt, (dptf, node, changed)


def verify_odvp_swap(original, fixed, ec_scope):
    """Only the two complete AML instructions and header revision/checksum may differ."""
    require(2 < len(ec_scope) < 255, "Expected an absolute EC MultiName")
    prefix = b"\\/" + bytes([len(ec_scope) + 1]) + "".join(ec_scope).encode("ascii")
    acquire = b"\x5b\x23" + prefix + b"ECMX\xff\xff"
    store = b"\x70" + prefix + b"GBAP\x60"
    require(original[36:].count(acquire + store) == 1 and
            original[36:].replace(acquire + store, store + acquire) == fixed[36:],
            "Expected an exact ODVP instruction swap")


def make_cpio(table, ssdt=None):
    """Deterministic root-owned newc archive; no external archive utility needed."""
    output = bytearray()
    entries = [("kernel", b"", stat.S_IFDIR | 0o755),
               ("kernel/firmware", b"", stat.S_IFDIR | 0o755),
               ("kernel/firmware/acpi", b"", stat.S_IFDIR | 0o755),
               ("kernel/firmware/acpi/DSDT.aml", table, stat.S_IFREG | 0o644)]
    if ssdt is not None:
        entries.append(("kernel/firmware/acpi/SSDT.aml", ssdt, stat.S_IFREG | 0o644))
    entries.append(("TRAILER!!!", b"", 0))
    for ino, (name, data, mode) in enumerate(entries):
        fields = (ino, mode, 0, 0, 2 if stat.S_ISDIR(mode) else 1, 0, len(data), 0, 0, 0, 0, len(name) + 1, 0)
        output += b"070701" + "".join(f"{x:08x}" for x in fields).encode()
        output += name.encode() + b"\0"
        output += b"\0" * (-len(output) % 4)
        output += data
        output += b"\0" * (-len(output) % 4)
    output += b"\0" * (-len(output) % 512)
    return bytes(output)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--iasl", default="iasl", help="ACPICA iasl executable")
    commands = parser.add_subparsers(dest="command", required=True)
    for name in ("inspect", "build", "verify"):
        sub = commands.add_parser(name)
        sub.add_argument("--input", required=True, type=Path, help="A single raw DSDT .aml file")
        sub.add_argument("--ssdt", type=Path, help="Matching raw DptfTb / DptfTabl SSDT with ODVP")
        if name != "verify":
            sub.add_argument("--harden-readers", action="store_true",
                             help="Also remove redundant method locks on two exact HP 8B63 readers")
        if name == "build":
            sub.add_argument("--output", required=True, type=Path, help="New private output directory; must not exist")
        if name == "verify":
            sub.add_argument("--manifest", required=True, type=Path)
    args = parser.parse_args(argv)
    try:
        original = args.input.read_bytes()
        validate_table(original)
        ssdt = args.ssdt.read_bytes() if args.ssdt else None
        if args.command == "verify":
            manifest = json.loads(args.manifest.read_text())
            require(isinstance(manifest, dict), "Malformed manifest")
            paired = manifest.get("format_version") == 2
            require(manifest.get("format_version") in (1, 2) and paired == ("ssdt" in manifest)
                    and paired == (ssdt is not None), "Table set does not match manifest. Paired builds require --ssdt")
            require(sha(original) == manifest.get("fixed_sha256"), "DSDT does not match manifest")
            if paired:
                validate_table(ssdt, b"SSDT")
                require(isinstance(manifest["ssdt"], dict) and sha(ssdt) == manifest["ssdt"].get("fixed_sha256"), "SSDT does not match manifest")
            print("Verified DSDT and SSDT." if paired else "Verified DSDT only. ODVP was not verified.")
            print("Hardware behavior still requires testing.")
            return 0
        iasl = shutil.which(args.iasl)
        require(iasl is not None, "Install ACPICA iasl (acpica-tools on Debian/Ubuntu; acpica on Arch)")
        if args.command == "build":
            require(not args.output.exists(), "Output directory already exists; refusing to overwrite")
        with tempfile.TemporaryDirectory(prefix="acpi-lock-order-") as tmp:
            directory = Path(tmp)
            source = disassemble(original, directory, "DSDT", iasl)
            (queries, edits), companion = paired_inputs(source, ssdt, directory, iasl)
            readers = ()
            if args.harden_readers:
                require(companion is not None, "Reader hardening requires a paired build")
                readers = reader_edits(original, source, queries, directory, iasl)
            if args.command == "inspect":
                methods = [*queries, companion[1]] if companion else list(queries)
                methods.extend(r[0] for r in readers)
                print(json.dumps({"recognized": True, "original_sha256": sha(original),
                                  "ssdt_sha256": sha(ssdt) if ssdt else None,
                                  "scope": path_text(queries[0].path[:-1]), "methods": [path_text(q.path) for q in methods],
                                  "build_validation_required": True}, indent=2))
                return 0
            fixed, manifest, diff = rewrite_methods(original, source, directory, iasl, queries, edits, readers)
            fixed_ssdt = None
            if companion:
                dptf, node, changed = companion
                fixed_ssdt, info, changes = rewrite_methods(ssdt, dptf, directory, iasl, (node,), changed)
                verify_odvp_swap(ssdt, fixed_ssdt, queries[0].path[:-1])
                manifest.update(format_version=2, ssdt=info)
                diff += changes
            archive = make_cpio(fixed, fixed_ssdt)
            manifest["archive_sha256"] = sha(archive)
            manifest["archive_blake2b"] = hashlib.blake2b(archive).hexdigest()
            manifest["iasl_version"] = run_iasl(iasl, ["-v"]).strip()
            args.output.mkdir(mode=0o700, parents=True)
            outputs = {"DSDT-fixed.aml": fixed, "acpi-lock-order.cpio": archive,
                       "manifest.json": (json.dumps(manifest, indent=2) + "\n").encode(),
                       "changes.patch": diff.encode()}
            if fixed_ssdt is not None:
                outputs["SSDT-fixed.aml"] = fixed_ssdt
            for name, data in outputs.items():
                path = args.output / name
                path.write_bytes(data)
                path.chmod(0o600)
            print(json.dumps(manifest, indent=2))
            print("Prepared locally. Nothing installed; no boot configuration changed.")
        return 0
    except (Unsupported, OSError, ValueError) as e:
        parser.exit(2, f"Refused: {e}\n")


if __name__ == "__main__":
    raise SystemExit(main())
