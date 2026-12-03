"use client";

import Link from "next/link";
import { effectiveSlotCount } from "@/lib/assign";
import type { Reviewer, Row, ShiftDraft } from "@/lib/types";

export type SummaryLine = {
  reviewerId: string;
  reviewerName: string;
  shiftLabel: string;
  count: number;
  /** What the composer was asked for, when known — `count` can be lower. */
  requested?: number;
  firstPriority?: number;
  lastPriority?: number;
};

export function AssignSummary({
  title,
  lines,
  overflow,
  onBack,
}: {
  title: string;
  lines: SummaryLine[];
  overflow: number;
  onBack: () => void;
}) {
  // Only lines that know what was asked for can be short; older callers that
  // don't pass `requested` simply never trigger the banner.
  const requestedTotal = lines.reduce((s, l) => s + (l.requested ?? l.count), 0);
  const assignedTotal = lines.reduce((s, l) => s + l.count, 0);
  const shortfall = Math.max(0, requestedTotal - assignedTotal);

  return (
    <div className="px-6 py-10">
      <h1 className="text-2xl font-semibold tracking-tight text-storesight-ink dark:text-storesight-ink-dark">
        {title}
      </h1>
      <p className="mt-1 text-sm text-storesight-ink-muted dark:text-storesight-ink-muted-dark">
        {lines.length} reviewer assignment{lines.length === 1 ? "" : "s"} · {overflow} task
        {overflow === 1 ? "" : "s"} in overflow
      </p>

      {shortfall > 0 && (
        <div className="mt-4 rounded-xl border border-[#FFA500]/40 bg-[#FFA500]/10 px-4 py-3">
          <p className="text-sm font-semibold text-[#B26A00] dark:text-[#FFA500]">
            {assignedTotal} of {requestedTotal} requested jobs were assigned
          </p>
          <p className="mt-0.5 text-[12px] leading-snug text-storesight-ink-muted dark:text-storesight-ink-muted-dark">
            {shortfall} short — the eligible pool ran out. Refresh from the
            Priority Page for more work, or lower the per-reviewer counts.
          </p>
        </div>
      )}

      <div className="mt-6 overflow-hidden rounded-2xl border border-storesight-border bg-white dark:border-storesight-border-dark dark:bg-storesight-surface-dark">
        <table className="w-full text-sm">
          <thead className="bg-storesight-bg-tint text-[11px] uppercase tracking-wide text-storesight-ink-muted dark:bg-storesight-surface-raised-dark/50 dark:text-storesight-ink-muted-dark">
            <tr>
              <th className="px-4 py-2 text-left">Reviewer</th>
              <th className="px-4 py-2 text-left">Shift</th>
              <th className="px-4 py-2 text-right">Count</th>
              <th className="px-4 py-2 text-right">Priority range</th>
            </tr>
          </thead>
          <tbody>
            {lines.length === 0 ? (
              <tr>
                <td
                  colSpan={4}
                  className="px-4 py-6 text-center text-xs text-storesight-ink-muted dark:text-storesight-ink-muted-dark"
                >
                  Nothing was assigned.
                </td>
              </tr>
            ) : (
              lines.map((l, i) => (
                <tr
                  key={`${l.reviewerId}-${l.shiftLabel}-${i}`}
                  className="border-t border-storesight-border dark:border-storesight-border-dark"
                >
                  <td className="px-4 py-2 text-storesight-ink dark:text-storesight-ink-dark">
                    {l.reviewerName}
                  </td>
                  <td className="px-4 py-2 text-storesight-ink-muted dark:text-storesight-ink-muted-dark">
                    {l.shiftLabel}
                  </td>
                  <td className="px-4 py-2 text-right tabular-nums">
                    {l.requested != null && l.count < l.requested ? (
                      <span className="text-[#B26A00] dark:text-[#FFA500]">
                        {l.count} / {l.requested}
                      </span>
                    ) : (
                      l.count
                    )}
                  </td>
                  <td className="px-4 py-2 text-right tabular-nums text-storesight-ink-muted dark:text-storesight-ink-muted-dark">
                    {l.firstPriority != null && l.lastPriority != null
                      ? `#${l.firstPriority}–${l.lastPriority}`
                      : "—"}
                  </td>
                </tr>
              ))
            )}
          </tbody>
        </table>
      </div>

      <div className="mt-6 flex flex-wrap gap-2">
        <button
          type="button"
          onClick={onBack}
          className="rounded-lg border border-storesight-accent bg-storesight-accent/10 px-4 py-2 text-sm font-semibold text-storesight-primary transition hover:bg-storesight-accent/20 dark:border-storesight-accent-light dark:bg-storesight-accent/20 dark:text-storesight-accent-light"
        >
          Assign another shift
        </button>
        <Link
          href="/my-tasks"
          className="rounded-lg border border-storesight-border bg-white px-4 py-2 text-sm font-medium text-storesight-ink hover:border-storesight-accent hover:text-storesight-primary dark:border-storesight-border-dark dark:bg-storesight-surface-raised-dark dark:text-storesight-ink-dark"
        >
          View My Tasks
        </Link>
      </div>
    </div>
  );
}

export function summarizeShift(
  shiftLabel: string,
  assignments: Record<string, Row[]>,
  reviewers: Reviewer[],
  draft?: ShiftDraft,
  /** Pinned JIDs per reviewer, part of the slot count (or the whole ask when bigger). */
  pinnedCounts: Record<string, number> = {},
  /** Split JIDs per reviewer, which are on top of the slot count. */
  splitCounts: Record<string, number> = {},
): SummaryLine[] {
  const reviewerById = new Map(reviewers.map((r) => [r.id, r]));
  const requestedById = new Map(
    (draft?.slots ?? [])
      .filter((s) => s.reviewerId)
      .map((s) => [
        s.reviewerId,
        effectiveSlotCount(s, pinnedCounts[s.reviewerId] ?? 0) + (splitCounts[s.reviewerId] ?? 0),
      ] as const),
  );
  const lines: SummaryLine[] = [];
  for (const [reviewerId, rows] of Object.entries(assignments)) {
    const requested = requestedById.get(reviewerId);
    // A reviewer who got nothing used to be dropped from the summary entirely,
    // which is exactly the case worth seeing.
    if (rows.length === 0 && !requested) continue;
    const r = reviewerById.get(reviewerId);
    lines.push({
      reviewerId,
      reviewerName: r?.name ?? reviewerId,
      shiftLabel,
      count: rows.length,
      requested,
      firstPriority: rows[0]?.priority,
      lastPriority: rows[rows.length - 1]?.priority,
    });
  }
  return lines;
}
