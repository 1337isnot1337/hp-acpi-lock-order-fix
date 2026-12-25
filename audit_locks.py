#!/usr/bin/env python3
"""Find candidate lock-order cycles across local iasl disassemblies.

Lexical scan only. Does not execute AML or determine concurrent reachability.
"""
from collections import Counter, defaultdict, deque
import argparse
import json
from pathlib import Path
import re

from acpi_lock_order import canonical_name, parse_nodes, path_text, resolve


NAME = r"[\\^]*(?:[A-Z_][A-Z0-9_]{0,3}\.)*[A-Z_][A-Z0-9_]{0,3}"
EVENT = re.compile(rf"\b(Acquire|Release)\s*\(\s*({NAME})|(?<![\w.])({NAME})\s*\(")


def lookup(name, caller, symbols):
    absolute, up, parts = canonical_name(name)
    if absolute or up or len(parts) != 1:
        result = resolve(name, caller)
        return result if result in symbols else None
    for depth in range(len(caller), -1, -1):
        result = caller[:depth] + parts
        if result in symbols:
            return result
    return None


def reachable(graph, start):
    queue = deque([(start, (start,))])
    seen = set()
    while queue:
        node, path = queue.popleft()
        if node in seen:
            continue
        seen.add(node)
        yield node, path
        queue.extend((target, path + (target,)) for target in sorted(graph.get(node, ())))


def audit(sources):
    methods, serialized, mutexes = defaultdict(list), set(), {("_GL_",)}
    for source in sources:
        mask, nodes = parse_nodes(source)
        for node in nodes:
            if node.kind == "Method":
                methods[node.path].append(mask[node.brace:node.end])
                if node.args[2] == "Serialized":
                    serialized.add(node.path)
        for match in re.finditer(rf"\bMutex\s*\(\s*({NAME})\s*,", mask):
            scope = next((n.path for n in reversed(nodes) if n.brace < match.start() < n.end), ())
            mutexes.add(resolve(match[1], scope))

    # The target of a call can itself call other methods before it returns.
    # Expand those paths below, including through non-serialized helpers.
    calls, starts = defaultdict(set), set()
    unknown, warnings = Counter(), Counter()
    unknown_under_lock = []
    for caller, bodies in methods.items():
        if caller in serialized:
            starts.add((caller, caller, caller))
        for body in bodies:
            held = Counter()
            for event in EVENT.finditer(body):
                op, lock, method = event.groups()
                if op:
                    target = lookup(lock, caller, mutexes)
                    if target is None:
                        warnings["unresolved lock " + lock] += 1
                        continue
                    if op == "Release":
                        # An early return does not unlock the fall-through path.
                        tail = body[event.end():]
                        if re.match(r"\s*\)\s*Return\s*\(", tail) and re.search(
                                rf"Release\s*\(\s*{re.escape(lock)}\s*\)", tail):
                            continue
                        if held[target]:
                            held[target] -= 1
                        else:
                            warnings["alternative or unmatched release " + path_text(target)] += 1
                        continue
                else:
                    target = lookup(method, caller, methods)
                    if target is None:
                        unknown[method] += 1
                        for key, depth in held.items():
                            if depth:
                                unknown_under_lock.append({"caller": path_text(caller),
                                                           "held": path_text(key), "target": method})
                        continue
                calls[caller].add(target)
                starts.update((key, caller, target) for key, depth in held.items() if depth)
                if op == "Acquire":
                    held[target] += 1
            for key, depth in held.items():
                if depth:
                    warnings["unmatched acquire " + path_text(key)] += depth

    edges = defaultdict(dict)
    for lock, caller, first in sorted(starts):
        for dest, chain in reachable(calls, first):
            if dest != lock and (dest in serialized or dest in mutexes):
                path = chain if caller == first else (caller,) + chain
                edges[lock].setdefault(dest, path)
    cycles = []
    for lock in sorted(edges):
        for dest, chain in sorted(edges[lock].items()):
            if any(node == lock for node, _ in reachable(edges, dest)):
                cycles.append({"held": path_text(lock), "requested": path_text(dest),
                               "example": list(map(path_text, chain))})
    return {"method_declarations": sum(map(len, methods.values())),
            "duplicate_paths": sorted(path_text(p) for p, bodies in methods.items() if len(bodies) > 1),
            "order_edges": sum(map(len, edges.values())), "cyclic_edges": cycles,
            "unresolved_calls": dict(unknown), "unresolved_under_explicit_lock": unknown_under_lock,
            "warnings": dict(warnings)}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("dsl", type=Path, nargs="+", help="Local DSDT and SSDT iasl disassemblies")
    args = parser.parse_args()
    print(json.dumps(audit(path.read_text() for path in args.dsl), sort_keys=True, indent=2))
