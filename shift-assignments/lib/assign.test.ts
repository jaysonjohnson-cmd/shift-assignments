import { describe, expect, it } from "vitest";
import {
  assignShift,
  evenDistribute,
  evenSplit,
  pinnedCountsByReviewer,
  plannedTotal,
  splitJidCounts,
  withSplitJobs,
} from "./assign";
import type { Row, ShiftDraft } from "./types";

// Helper to create a mock Row
function mockRow(id: string, projectId: string, jobId: string, priority = 999): Row {
  return {
    id,
    jobId,
    projectId,
    projectName: `Project ${projectId}`,
    groupIds: [],
    priority,
    name: `Job ${jobId}`,
    unreviewedCount: 5,
    oldestSubmission: "",
    extras: {},
  };
}

// Helper to create a shift draft with reviewers
function mockShift(reviewers: string[]): ShiftDraft {
  return {
    slots: reviewers.map((r) => ({
      reviewerId: r,
      count: 2,
      locked: false,
    })),
    totalTarget: reviewers.length * 2,
    assignAll: false,
    projectPins: {},
  };
}

describe("assignShift", () => {
  it("never splits a project across two reviewers", () => {
    // My Tasks' "By PID" card opens the whole project in Collection Review, so
    // a split project would show each reviewer the other's responses.
    const pool: Row[] = [
      mockRow("1", "PID-1", "JID-1", 1),
      mockRow("2", "PID-1", "JID-2", 2),
      mockRow("3", "PID-1", "JID-3", 3),
      mockRow("4", "PID-2", "JID-4", 4),
      mockRow("5", "PID-2", "JID-5", 5),
      mockRow("6", "PID-3", "JID-6", 6),
    ];

    const result = assignShift(pool, mockShift(["Saylor", "Laurel"]));

    const ownerOf = new Map<string, string>();
    for (const [reviewer, rows] of Object.entries(result.assignments)) {
      for (const row of rows) {
        const prev = ownerOf.get(row.projectId);
        expect(prev ?? reviewer).toBe(reviewer);
        ownerOf.set(row.projectId, reviewer);
      }
    }

    // ...and the jobs aren't discarded to achieve that.
    const assignedJids = Object.values(result.assignments).flat().map((r) => r.jobId);
    expect(assignedJids.length).toBeGreaterThan(2);
  });

  it("never splits a project across priority tiers", () => {
    // PID-1's first job is aged, so the aged tier hands PID-1 out before the
    // regular tier places its other jobs. Each tier used to start with no
    // project owners, so the rest of PID-1 could go to someone else.
    const aged = { ...mockRow("1", "PID-1", "JID-1", 1), extras: { agedCount: 3 } };
    const pool: Row[] = [
      aged,
      mockRow("3", "PID-1", "JID-3", 3),
      mockRow("4", "PID-1", "JID-4", 4),
      mockRow("2", "PID-2", "JID-2", 6),
      mockRow("5", "PID-3", "JID-5", 7),
    ];
    // Room for 5 each, so after Saylor takes the aged job the regular tier
    // sees Laurel as the emptier reviewer for PID-1's other jobs.
    const draft = { ...mockShift(["Saylor", "Laurel"]), totalTarget: 10 };
    draft.slots = draft.slots.map((sl) => ({ ...sl, count: 5 }));
    const result = assignShift(pool, draft, false, false, false, true);
    const owners = new Set(
      Object.entries(result.assignments)
        .filter(([, rows]) => rows.some((r) => r.projectId === "PID-1"))
        .map(([reviewer]) => reviewer),
    );
    expect(owners.size).toBe(1);
  });

  it("fills each reviewer's count despite indivisible projects", () => {
    // Projects can only be handed out whole, so the order they're placed in
    // decides how well they pack. Placing in priority order left a late 9-job
    // project for whoever had 5 slots and swung the counts; against the live
    // feed that was 16/23/22/25/15 for five reviewers asking 20 each.
    // Biggest-first lets the small projects fill the gaps.
    const pool: Row[] = [];
    let jid = 0;
    // sizes 4, 3, 2, 2, 1 = 12 jobs for two reviewers wanting 6 each
    [4, 3, 2, 2, 1].forEach((size, p) => {
      for (let i = 0; i < size; i++) {
        pool.push(mockRow(String(++jid), `PID-${p}`, `JID-${jid}`, p + 1));
      }
    });

    const draft = mockShift(["Saylor", "Laurel"]);
    draft.slots.forEach((slot) => (slot.count = 6));
    const result = assignShift(pool, draft);

    expect(result.assignments["Saylor"].length).toBe(6);
    expect(result.assignments["Laurel"].length).toBe(6);

    // ...and no project was torn apart to get there.
    for (const rows of Object.values(result.assignments)) {
      for (const pid of new Set(rows.map((r) => r.projectId))) {
        const mine = rows.filter((r) => r.projectId === pid).length;
        const total = pool.filter((r) => r.projectId === pid).length;
        expect(mine).toBe(total);
      }
    }
  });

  it("reserves a whole project's capacity when it is claimed", () => {
    // A project's jobs are scattered through the pool by priority, not grouped.
    // Charging capacity per job leaves a reviewer looking free long enough to
    // claim several big projects, and the counts blow out — 177 handed out
    // against 95 requested when this was measured against the live feed.
    const pool: Row[] = [
      // three 4-job projects, interleaved the way priority ordering leaves them
      mockRow("1", "PID-A", "JID-A1", 1),
      mockRow("2", "PID-B", "JID-B1", 2),
      mockRow("3", "PID-C", "JID-C1", 3),
      mockRow("4", "PID-A", "JID-A2", 4),
      mockRow("5", "PID-B", "JID-B2", 5),
      mockRow("6", "PID-C", "JID-C2", 6),
      mockRow("7", "PID-A", "JID-A3", 7),
      mockRow("8", "PID-B", "JID-B3", 8),
      mockRow("9", "PID-C", "JID-C3", 9),
      mockRow("10", "PID-A", "JID-A4", 10),
      mockRow("11", "PID-B", "JID-B4", 11),
      mockRow("12", "PID-C", "JID-C4", 12),
    ];

    // Two reviewers wanting 4 each: room for two of the three projects.
    const draft = mockShift(["Saylor", "Laurel"]);
    draft.slots.forEach((slot) => (slot.count = 4));
    const result = assignShift(pool, draft);

    const total = Object.values(result.assignments).flat().length;
    // 8 requested. Without reservation both reviewers claim every project and
    // all 12 land.
    expect(total).toBeLessThanOrEqual(8);
    expect(result.leftover.length).toBeGreaterThan(0);

    // Whichever projects went out went out whole.
    for (const rows of Object.values(result.assignments)) {
      const pids = new Set(rows.map((r) => r.projectId));
      for (const pid of pids) {
        expect(rows.filter((r) => r.projectId === pid).length).toBe(4);
      }
    }
  });

  it("keeps every job in a project, deduping only by jobId", () => {
    // Projects used to be deduped too, so only one job per PID was assignable.
    // The feed averages ~3 jobs per project, so that discarded most of the
    // work and reviewers' counts came up short.
    const pool: Row[] = [
      mockRow("1", "PID-1", "JID-1", 1),
      mockRow("2", "PID-1", "JID-2", 2), // same project, different job
      mockRow("3", "PID-2", "JID-3", 3),
      mockRow("4", "PID-3", "JID-4", 4),
    ];

    const draft = mockShift(["Saylor", "Laurel"]);
    const result = assignShift(pool, draft);
    const assigned = Object.values(result.assignments).flat();

    // Both jobs of PID-1 are assignable.
    const jids = assigned.map((r) => r.jobId);
    expect(jids).toContain("JID-1");
    expect(jids).toContain("JID-2");

    // ...but no single job is ever handed to two reviewers.
    expect(new Set(jids).size).toBe(jids.length);
  });

  it("drops a repeated jobId from the pool", () => {
    // The upstream feed can return the same job twice; only the first (most
    // urgent) copy survives.
    const pool: Row[] = [
      mockRow("1", "PID-1", "JID-1", 1),
      mockRow("2", "PID-1", "JID-1", 9), // same jobId again
      mockRow("3", "PID-2", "JID-2", 3),
    ];

    const draft = mockShift(["Saylor"]);
    const result = assignShift(pool, draft);

    const jids = Object.values(result.assignments).flat().map((r) => r.jobId);
    expect(jids.filter((j) => j === "JID-1").length).toBe(1);
  });

  it("puts jobs that exceed capacity in leftover", () => {
    // leftover is what didn't fit the reviewers' counts — not duplicates,
    // which are removed from the pool before distribution.
    const pool: Row[] = [
      mockRow("1", "PID-1", "JID-1", 1),
      mockRow("2", "PID-2", "JID-2", 2),
      mockRow("3", "PID-3", "JID-3", 3),
    ];

    const draft = mockShift(["Saylor"]);
    draft.slots[0].count = 1; // room for one job only
    const result = assignShift(pool, draft);

    expect(Object.values(result.assignments).flat().length).toBe(1);
    expect(result.leftover.length).toBe(2);
  });

  it("does not break pinned projects", () => {
    const pool: Row[] = [
      mockRow("1", "PID-1", "JID-1", 1),
      mockRow("2", "PID-1", "JID-2", 2),
    ];

    const draft: ShiftDraft = {
      slots: [
        { reviewerId: "Saylor", count: 2, locked: false },
        { reviewerId: "Laurel", count: 2, locked: false },
      ],
      totalTarget: 4,
      assignAll: false,
      projectPins: {
        Saylor: ["PID-1"], // Pin PID-1 to Saylor
      },
    };

    const result = assignShift(pool, draft);

    // Both jobs for PID-1 go to Saylor, which is what pinning a project means.
    // The project dedup used to drop JID-2 before this ran, so a pin only ever
    // delivered one job however many the project held.
    const saylorsJobs = result.assignments["Saylor"] ?? [];
    const pid1JobsForSaylor = saylorsJobs.filter((r) => r.projectId === "PID-1");

    expect(pid1JobsForSaylor.length).toBe(2);
    expect(pid1JobsForSaylor.map((r) => r.jobId).sort()).toEqual(["JID-1", "JID-2"]);
    // ...and none of it leaks to the other reviewer.
    expect((result.assignments["Laurel"] ?? []).length).toBe(0);
  });
});

describe("evenSplit", () => {
  it("distributes evenly with front-loaded remainder", () => {
    expect(evenSplit(10, 3)).toEqual([4, 3, 3]);
    expect(evenSplit(11, 3)).toEqual([4, 4, 3]);
    expect(evenSplit(5, 2)).toEqual([3, 2]);
  });

  it("handles edge cases", () => {
    expect(evenSplit(0, 3)).toEqual([0, 0, 0]);
    expect(evenSplit(3, 0)).toEqual([]);
    expect(evenSplit(-5, 3)).toEqual([0, 0, 0]);
  });
});

describe("evenDistribute", () => {
  it("preserves locked slot counts", () => {
    const slots = [
      { reviewerId: "A", count: 2, locked: true },
      { reviewerId: "B", count: 0, locked: false },
      { reviewerId: "C", count: 0, locked: false },
    ];

    const result = evenDistribute(slots, 10);

    expect(result[0].count).toBe(2); // Locked, unchanged
    expect(result[1].count + result[2].count).toBe(8); // Split remainder
  });
});

describe("pins count toward the count", () => {
  // A pinned project is part of the reviewer's number, not extra: pinning the
  // 14-JID Costco project to a reviewer set to 20 gives them 20 (the 14 plus
  // 6 from the pool), not 34.
  const pool = [
    ...Array.from({ length: 14 }, (_, i) => mockRow(`a${i}`, "1635268", `A${i}`, 1)),
    ...Array.from({ length: 30 }, (_, i) => mockRow(`b${i}`, `P-${i}`, `B${i}`, 2)),
  ];
  const draftWith = (counts: Record<string, number>, pins: Record<string, string[]>): ShiftDraft => ({
    slots: Object.entries(counts).map(([reviewerId, count]) => ({ reviewerId, count, locked: false })),
    totalTarget: Object.values(counts).reduce((a, b) => a + b, 0),
    assignAll: false,
    projectPins: pins,
  });

  it("fills the rest of the count around the pinned project", () => {
    const draft = draftWith({ r1: 20, r2: 5 }, { r1: ["1635268"] });
    const { assignments } = assignShift(pool, draft);
    expect(assignments.r1).toHaveLength(20);
    expect(assignments.r1.filter((r) => r.projectId === "1635268")).toHaveLength(14);
    expect(assignments.r2).toHaveLength(5);
    expect(assignments.r2.some((r) => r.projectId === "1635268")).toBe(false);
  });

  it("keeps the planned total equal to the counts, matching what's handed out", () => {
    const draft = draftWith({ r1: 20, r2: 5 }, { r1: ["1635268"] });
    const planned = plannedTotal(draft, pinnedCountsByReviewer(pool, draft));
    expect(planned).toBe(25);
    const { assignments } = assignShift(pool, draft);
    expect(assignments.r1.length + assignments.r2.length).toBe(planned);
  });

  it("gives the whole project when it's bigger than the count", () => {
    // Projects never split, so a 10 with a 14-JID pin gets the 14 and no more.
    const draft = draftWith({ r1: 10 }, { r1: ["1635268"] });
    expect(plannedTotal(draft, pinnedCountsByReviewer(pool, draft))).toBe(14);
    const r1 = assignShift(pool, draft).assignments.r1;
    expect(r1).toHaveLength(14);
    expect(r1.every((r) => r.projectId === "1635268")).toBe(true);
  });

  it("gives a zero-count slot just its pinned project", () => {
    const draft = draftWith({ r1: 0 }, { r1: ["1635268"] });
    expect(plannedTotal(draft, pinnedCountsByReviewer(pool, draft))).toBe(14);
    expect(assignShift(pool, draft).assignments.r1).toHaveLength(14);
  });
});

describe("split JIDs", () => {
  const pool: Row[] = [
    { ...mockRow("1", "PID-1", "BIG", 1), unreviewedCount: 240 },
    mockRow("2", "PID-2", "JID-2", 2),
    mockRow("3", "PID-3", "JID-3", 3),
    mockRow("4", "PID-4", "JID-4", 4),
    mockRow("5", "PID-5", "JID-5", 5),
  ];

  it("gives a split job to every sharer, on top of their count", () => {
    const draft = { ...mockShift(["Saylor", "Laurel", "Austin"]), jobSplits: { BIG: ["Saylor", "Laurel"] } };
    const { assignments } = assignShift(pool, draft);
    const has = (who: string) => assignments[who].some((r) => r.jobId === "BIG");
    expect(has("Saylor")).toBe(true);
    expect(has("Laurel")).toBe(true);
    expect(has("Austin")).toBe(false);
    // Count of 2 each is still filled from the rest of the pool (4 jobs, 3 reviewers).
    const others = Object.values(assignments).flat().filter((r) => r.jobId !== "BIG");
    expect(new Set(others.map((r) => r.jobId)).size).toBe(others.length);
    expect(others).toHaveLength(4);
  });

  it("ignores a split until two sharers are on the shift", () => {
    const draft = { ...mockShift(["Saylor", "Laurel"]), jobSplits: { BIG: ["Saylor", "Gone"] } };
    const { assignments } = assignShift(pool, draft);
    const holders = Object.entries(assignments).filter(([, rows]) => rows.some((r) => r.jobId === "BIG"));
    expect(holders.length).toBeLessThanOrEqual(1);
  });

  it("counts a split job once for the shift and once per sharer", () => {
    const draft = { ...mockShift(["Saylor", "Laurel", "Austin"]), jobSplits: { BIG: ["Saylor", "Laurel", "Austin"] } };
    expect(splitJidCounts(pool, draft)).toEqual({ jobs: 1, byReviewer: { Saylor: 1, Laurel: 1, Austin: 1 } });
  });

  it("keeps a split job an Options filter scoped out of the pool", () => {
    // e.g. "Special job types" on: BIG isn't special, so the scoped pool lacks it.
    const scoped = pool.filter((r) => r.jobId !== "BIG");
    const draft = { ...mockShift(["Saylor", "Laurel"]), jobSplits: { BIG: ["Saylor", "Laurel"] } };
    const { assignments } = assignShift(withSplitJobs(scoped, pool, draft), draft);
    expect(assignments.Saylor.some((r) => r.jobId === "BIG")).toBe(true);
    expect(assignments.Laurel.some((r) => r.jobId === "BIG")).toBe(true);
  });

  it("adds back only split jobs, once each", () => {
    const scoped = pool.filter((r) => r.jobId === "JID-2");
    const draft = { ...mockShift(["Saylor", "Laurel"]), jobSplits: { BIG: ["Saylor", "Laurel"] } };
    const keys = withSplitJobs(scoped, [...pool, pool[0]], draft).map((r) => r.jobId);
    expect(keys).toEqual(["JID-2", "BIG"]);
    expect(withSplitJobs(scoped, pool, mockShift(["Saylor"]))).toBe(scoped);
  });
});

describe("assignShift with exclusion exceptions", () => {
  const video = (id: string, projectId: string, priority: number): Row => ({
    ...mockRow(id, projectId, id, priority),
    excludedRules: ["video"],
  });
  const exceptions = { Saylor: ["video"] };

  it("gives an excluded job only to a reviewer excepted from it", () => {
    // Laurel would win the first job on balance; she isn't allowed it.
    const pool = [video("V1", "PV1", 1), video("V2", "PV2", 2), mockRow("3", "P3", "J3", 3), mockRow("4", "P4", "J4", 4)];
    for (const balance of [false, true]) {
      const { assignments } = assignShift(pool, mockShift(["Laurel", "Saylor"]), false, balance, false, false, exceptions);
      expect(assignments.Laurel.some((r) => r.excludedRules)).toBe(false);
      expect(assignments.Saylor.map((r) => r.jobId).sort()).toEqual(["V1", "V2"]);
    }
  });

  it("leaves an excluded job unassigned when nobody on the shift may take it", () => {
    const pool = [video("V1", "PV1", 1), mockRow("2", "P2", "J2", 2)];
    const { assignments, leftover } = assignShift(pool, mockShift(["Laurel"]), false, false, false, false, exceptions);
    expect(assignments.Laurel.map((r) => r.jobId)).toEqual(["J2"]);
    expect(leftover.map((r) => r.jobId)).toEqual(["V1"]);
  });

  it("keeps an excluded job off a project owner who can't take it", () => {
    const pool = [mockRow("1", "P1", "J1", 1), video("V1", "P1", 2)];
    const draft = { ...mockShift(["Laurel"]), projectPins: { Laurel: ["P1"] } };
    const { assignments } = assignShift(pool, draft, false, false, false, false, exceptions);
    expect(assignments.Laurel.map((r) => r.jobId)).toEqual(["J1"]);
  });
});
