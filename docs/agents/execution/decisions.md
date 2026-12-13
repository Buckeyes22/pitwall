# Routing decisions

These decisions are settled. Append changes with evidence. Preserve earlier decisions and mark what superseded them.

| ID | Date | Decision | Reason |
|---|---|---|---|
| D01 | 2026-12-13 | Freeze Release 1 at R01–R15, plus release-specific R24 coverage. | The product needs an objective finish line even if monitoring finds additional work. |
| D02 | 2026-12-13 | Separate Releases 2, 3 and 4. Preserve all 24 original packages and dependency edges. | Reporting improvements and routing experiments can ship independently of correctness. |
| D03 | 2026-12-13 | Keep R24 checks inside affected package tests. Defer historical observation review. | A recurring task cannot be a terminal condition. |
| D04 | 2026-12-13 | Cap concurrent packages at three. Reassess after two unsuccessful corrections for the same cause. | Limit context switching and repeated review cycles. |
| D05 | 2026-12-13 | Preserve strict v1 records. Introduce compatible readers before changing writers. Keep the same shim entry points and retain uncertain work. | Current consumers reject unknown fields. Recovery must not replay or falsely accept old work. |
| D06 | 2026-12-13 | Begin with R01 fixtures on public main. Existing audit results count as baseline observations only. | The fixture suite and product fixes have not shipped. |
| D07 | 2026-12-13 | Run Release 2 controlled benchmarks on an idle existing homelab host from a disposable scratch directory, with pinned Python and uv. The integration workstation stays diagnostic only. | The workstation carried a one-minute load of 12–16 on 20 CPUs and full swap during planning, and a second candidate host was also loaded. The chosen host showed a load near 0.5 on 20 CPUs. No hardware purchase or production change. |

## Admission or reopening entry

Record ID, date, affected package, class, failed acceptance item or gate, reproducer, impact, minimum correction, owner, decision and proof. Name the superseded entry and user direction for a changed release boundary. Count a change to a criterion or package boundary as a scope change. A correction inside an existing criterion is not a new package.
