"""Finite lock model; an abstraction, not a proof about all firmware execution."""
from collections import deque
import unittest

gb=(('a','G'),('a','B'),('r','B'),('a','E'),('r','E'),('r','G'))
pw=(('a','B'),('r','B'))
def query(n,fixed):
    tail=gb+(('a','E'),('r','E')) if fixed else (('a','E'),)+gb+(('r','E'),)
    return pw+(gb+pw if n==8 else ())+tail

def explore(programs):
    order = {lock: i for i, lock in enumerate("GBEOR")}
    first = ((0,) * len(programs), (None,) * len(order), (0,) * len(order))
    seen={first}; pending=deque([first]); deadlocks=0; completed=0; witness=None
    while pending:
        state=pending.popleft(); pcs,owners,depths=state; successors=[]
        if all(pc==len(programs[t]) for t,pc in enumerate(pcs)):
            completed+=1;continue
        for t,pc in enumerate(pcs):
            if pc==len(programs[t]):continue
            op,lock=programs[t][pc]; lock=order[lock]
            if op=='a' and owners[lock] not in (None,t):continue
            nxtpcs=list(pcs); nxtowners=list(owners); nxtdepths=list(depths)
            nxtpcs[t]+=1
            if op=='a': nxtowners[lock]=t; nxtdepths[lock]+=1
            else:
                assert owners[lock]==t and depths[lock]>0
                nxtdepths[lock]-=1
                if nxtdepths[lock]==0:nxtowners[lock]=None
            nxt=(tuple(nxtpcs),tuple(nxtowners),tuple(nxtdepths)); successors.append(nxt)
            if nxt not in seen:seen.add(nxt);pending.append(nxt)
        if not successors:
            deadlocks+=1;witness=state
        assert len(seen)<2000000,'Model bound exceeded'
    return {'states':len(seen),'deadlocks':deadlocks,'completed':completed,'witness':witness}


class LockModelTests(unittest.TestCase):
    def test_known_cycle_removed(self):
        for names in ((8,"battery"),(9,"battery"),(8,9),(8,8),(9,9),(8,9,"battery"),(8,8,"battery"),(9,9,"battery"),(8,9,"battery","battery")):
            for fixed in (False,True):
                result=explore([gb if n=="battery" else query(n,fixed) for n in names])
                with self.subTest(tasks=names,fixed=fixed):
                    if fixed or names==(9,9): self.assertEqual(result["deadlocks"],0)
                    else: self.assertGreater(result["deadlocks"],0)
                    self.assertGreater(result["completed"],0)

    def test_indirect_odvp_cycle_after_query_only_fix(self):
        # ODVP serializes on O. The query has already dropped E on entry.
        for fixed in (False, True):
            body = gb + (('a', 'E'), ('r', 'E')) if fixed else (('a', 'E'),) + gb + (('r', 'E'),)
            odvp = (('a', 'O'),) + body + (('r', 'O'),)
            for n in (8, 9):
                for other in (gb, query(8, True) + odvp, query(9, True) + odvp):
                    result = explore([query(n, True) + odvp, other])
                    self.assertGreater(result["completed"], 0)
                    self.assertEqual(result["deadlocks"] == 0, fixed)

    def test_reader_called_with_and_without_ecmx(self):
        # R denotes either reader's implicit method mutex. Only GFVE has a
        # known independent second entry in the firmware under review.
        take, drop = (('a', 'E'),), (('r', 'E'),)
        for serialized in (True, False):
            read = take + drop
            if serialized:
                read = (('a', 'R'),) + read + (('r', 'R'),)
            nested = take + read + drop
            mixed = explore([nested, read])
            self.assertEqual(bool(mixed["deadlocks"]), serialized)
            self.assertGreater(mixed["completed"], 0)
            self.assertEqual(explore([nested, nested])["deadlocks"], 0)
