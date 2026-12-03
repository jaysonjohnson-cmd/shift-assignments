export type Row = {
  id: string;
  projectId: string;
  projectName: string;
  jobId: string | null;
  groupIds: string[];
  priority: number;
  name: string;
  /** The name agents see. Read by the Special Job Types filter; '' until the
   *  backend's background public-name search has found the job. */
  publicName?: string;
  unreviewedCount: number;
  /** Responses that can't be reviewed here (auto-rejected for distance, etc.) —
   *  cleared on the Responses page. unreviewedCount counts only reviewable work. */
  autoRejected?: number;
  oldestSubmission: string;
  extras: Record<string, unknown>;
  completedAt?: string | null;
  /** Emails of everyone sharing this job when an admin split it across
   *  reviewers (the holder included). Absent on a normal, single-owner job. */
  splitWith?: string[];
  /** My Tasks only: the teammates still sharing this job, and whether each
   *  has checked it off. */
  splitPartners?: { email: string; name: string; done: boolean }[];
  /** My Tasks only: the job's response count when it was split. */
  splitTotal?: number;
  /** My Tasks only: this reviewer's cut of splitTotal — how much to pull in. */
  splitShare?: number;
  /** My Tasks only: the teammate clearing this split job's auto-rejects, when
   *  it isn't this reviewer — their autoRejected then reads 0. */
  rejectsClearedBy?: string;
  /** My Tasks only: other people FieldAgent shows in review on this job right
   *  now (not split sharers) — usually a teammate who left without closing
   *  their assignments. */
  inReviewBy?: string[];
  /** My Tasks only: FieldAgent shows this reviewer in review on the job, so
   *  they've opened it whichever way they got there. */
  inReviewByMe?: boolean;
  /** My Tasks only: the project also holds a job the tool excludes (video,
   *  …), so a By-PID card would open it in Collection Review. */
  projectHasExcluded?: boolean;
  /** My Tasks By PID only: this job would have been grouped with others on
   *  the shift, but projectHasExcluded kept it its own card. */
  keptApart?: boolean;
  /** Composer only: the exclusion rules this job falls under. It's in the
   *  feed because some reviewer is excepted from them, and may only go to a
   *  reviewer excepted from all of them. */
  excludedRules?: string[];
};

export type ProjectSummary = {
  projectId: string;
  projectName: string;
  jidCount: number;
  oldestSubmission: string;
};

export type ShiftSnapshot = {
  id: string;
  published_at: string;
  published_by: string;
  assignments: Record<string, Row[]>;
};

export type MyTasksResponse = {
  snapshot_id: string | null;
  published_at?: string;
  /** Signed-in reviewer's assigned color, if any. */
  color?: string | null;
  rows: Row[];
  /** True once the reviewer has closed out this shift. */
  closed_out?: boolean;
};

export type Reviewer = {
  id: string;
  name: string;
  email: string;
  /** Admin-assigned accent color (hex). When absent, a stable color is derived from the email. */
  color?: string;
  /** ExclusionRule keys this reviewer may still be given (set in Settings). */
  exclusionExceptions?: string[];
};

/** A kind of job the tool excludes, which Settings can except a reviewer from. */
export type ExclusionRule = { key: string; label: string };

export type ReviewerSlot = {
  /** Reviewer.id this slot refers to (empty string until selected). */
  reviewerId: string;
  /** Target task count (admin-editable, auto-rebalanced). */
  count: number;
  /** When true, auto-rebalance leaves this slot's count alone. */
  locked: boolean;
};

export type ShiftDraft = {
  /** Up to 6 slots. */
  slots: ReviewerSlot[];
  /** Sum target for the shift. When assignAll, binds to the pool size. */
  totalTarget: number;
  /** When true, totalTarget auto-tracks the available pool. */
  assignAll: boolean;
  /**
   * Projects pinned to specific reviewers for this shift. Keyed by
   * `reviewerId` → list of `projectId`s. Pinned rows are drawn from the
   * pool first before priority top-up.
   */
  projectPins: Record<string, string[]>;
  /**
   * Jobs split across several reviewers. Keyed by job key (jobId, else id) →
   * the reviewerIds sharing it. Each sharer gets the job on top of their count,
   * unlike a pin, which counts toward it; Collection Review keeps them off each other's responses.
   */
  jobSplits?: Record<string, string[]>;
};

/**
 * Clients whose jobs must never be assigned to the QC team — handled by a
 * third party (Cloud Factory) first and not approvable here until they return.
 * Lowercase emails; keep in sync with bloom.EXCLUDED_CLIENTS on the backend.
 */
export const EXCLUDED_CLIENTS = new Set<string>(["joanna.riney@menasha.com"]);

/**
 * Name fragments behind the composer's "Special Job Types" filter — a
 * case-insensitive substring match on the job's internal name or its public
 * name (the one agents see), either one being enough. Keep in sync with
 * _SPECIAL_JOB_TYPE_FRAGMENTS in main.py, which auto-refill uses to scope a
 * Special-Job-Types shift the same way.
 *
 * Phrases, never bare words: "buy" alone would drag in every Best Buy job in
 * the feed, and "part" alone would catch "Napa Auto Parts". The rating
 * variants are spelled out because "ratings" is not a substring of "rating &
 * review" — the plural has to be listed separately from the singular.
 *
 * "online" is deliberately broad: the ask was every online job, and it also
 * rescues rows whose name is truncated mid-phrase ("… Walmart Online Ratings
 * &"), which the rating fragments miss.
 *
 * The split-job fragments carry their slash. "part 1"/"part 2" match nothing
 * in the current feed — the convention is "(Job 1/2)" — but they are kept for
 * older names. The slash is load-bearing: a bare "job 1" would match
 * "Advance Auto Parts - Job 1", which is an unrelated job type.
 *
 * "guest experience" catches both "Subway Guest Experience" and the
 * "Competitive Program Guest Experience: <chain>" jobs; "competitive program"
 * is listed too in case a name drops the second half.
 */
export const SPECIAL_JOB_TYPE_FRAGMENTS = [
  "online",
  "ratings & review",
  "ratings and review",
  "rating & review",
  "rating and review",
  "buy & try",
  "buy and try",
  "part 1",
  "part 2",
  "job 1/2",
  "job 2/2",
  "competitive program",
  "guest experience",
  "softsoap",
  "delivery mystery shop",
  "product eval",
  "dine-in",
  "drive-thru",
  "truranch",
] as const;

/** True when any of a job's names (internal, public) matches the Special Job
 *  Types filter. */
export function isSpecialJobType(...names: (string | null | undefined)[]): boolean {
  return names.some((name) => {
    const n = String(name ?? "").toLowerCase();
    return SPECIAL_JOB_TYPE_FRAGMENTS.some((f) => n.includes(f));
  });
}

export const MAX_SLOTS_PER_SHIFT = 100;

export const SHIFT_ACCENTS = [
  "#4e339c",
  "#7554c2",
  "#9c5cff",
  "#c386ff",
  "#ffa450",
  "#00b8a3",
] as const;

export function accentFor(index: number): string {
  return SHIFT_ACCENTS[index % SHIFT_ACCENTS.length];
}

/**
 * Palette offered when an admin assigns a color to a reviewer. Wider and more
 * distinct than SHIFT_ACCENTS so reviewers are easy to tell apart at a glance.
 */
export const REVIEWER_COLORS = [
  "#7554c2", // purple
  "#9c5cff", // violet
  "#3b82f6", // blue
  "#0ea5e9", // sky
  "#00b8a3", // teal
  "#16a34a", // green
  "#ffa450", // amber
  "#d97706", // orange
  "#e0457b", // pink
  "#db2777", // magenta
  "#ef4444", // red
  "#64748b", // slate
] as const;

/** Stable color derived from an email, used when no explicit color is assigned. */
export function colorForEmail(email: string): string {
  const e = (email || "").trim().toLowerCase();
  let h = 0;
  for (let i = 0; i < e.length; i++) h = (h * 31 + e.charCodeAt(i)) >>> 0;
  return REVIEWER_COLORS[h % REVIEWER_COLORS.length];
}

/** Resolve a reviewer's display color: explicit assignment first, else derived from email. */
export function reviewerColor(
  reviewer?: { color?: string; email?: string } | null,
): string {
  if (reviewer?.color) return reviewer.color;
  if (reviewer?.email) return colorForEmail(reviewer.email);
  return REVIEWER_COLORS[0];
}

export function emptyShiftDraft(): ShiftDraft {
  return {
    slots: [],
    totalTarget: 0,
    assignAll: false,
    projectPins: {},
    jobSplits: {},
  };
}
