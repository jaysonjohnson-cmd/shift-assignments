"use client";

import type {
  MyTasksResponse,
  ProjectSummary,
  Reviewer,
  ExclusionRule,
  Row,
  ShiftSnapshot,
} from "./types";

export type Role = "admin" | "lead" | "reviewer" | "viewer";

export type Me = {
  email: string;
  name: string;
  role: Role;
};

export type Admin = {
  id: string;
  name: string;
  email: string;
};

async function call<T>(
  method: "GET" | "POST" | "PUT" | "DELETE",
  path: string,
  body?: unknown,
): Promise<T> {
  const resp = await fetch(path, {
    method,
    credentials: "include",
    headers: body ? { "Content-Type": "application/json" } : undefined,
    body: body ? JSON.stringify(body) : undefined,
  });
  if (!resp.ok) {
    let message = `${method} ${path} failed with ${resp.status}`;
    let data: unknown = null;
    try {
      data = await resp.json();
      if ((data as { error?: string })?.error) message = (data as { error: string }).error;
    } catch {
      // non-JSON error body — keep the default message
    }
    throw new ApiError(message, resp.status, data);
  }
  return (await resp.json()) as T;
}

/** Error thrown by `call` on a non-2xx response, carrying status + parsed body. */
export class ApiError extends Error {
  status: number;
  data: unknown;
  constructor(message: string, status: number, data: unknown) {
    super(message);
    this.name = "ApiError";
    this.status = status;
    this.data = data;
  }
}

export async function getMe(): Promise<Me> {
  return call<Me>("GET", "/api/me");
}

export async function listReviewers(): Promise<Reviewer[]> {
  const resp = await call<{ data: Reviewer[] }>("GET", "/api/reviewers");
  return resp.data;
}

export async function createReviewer(
  name: string,
  email: string,
  color?: string,
): Promise<Reviewer> {
  const resp = await call<{ data: Reviewer }>("POST", "/api/reviewers", {
    name,
    email,
    color,
  });
  return resp.data;
}

export async function updateReviewer(
  id: string,
  name: string,
  email: string,
  color?: string,
): Promise<Reviewer> {
  const resp = await call<{ data: Reviewer }>("PUT", `/api/reviewers/${id}`, {
    name,
    email,
    color,
  });
  return resp.data;
}

export async function listExclusionRules(): Promise<ExclusionRule[]> {
  const resp = await call<{ data: ExclusionRule[] }>("GET", "/api/exclusion-rules");
  return resp.data;
}

export async function setReviewerExceptions(
  id: string,
  exclusionExceptions: string[],
): Promise<Reviewer> {
  const resp = await call<{ data: Reviewer }>("PUT", `/api/reviewers/${id}/exceptions`, {
    exclusionExceptions,
  });
  return resp.data;
}

export async function deleteReviewer(id: string): Promise<void> {
  await call<{ data: { id: string } }>("DELETE", `/api/reviewers/${id}`);
}

export async function listAdmins(): Promise<Admin[]> {
  const resp = await call<{ data: Admin[] }>("GET", "/api/admins");
  return resp.data;
}

export async function createAdmin(name: string, email: string): Promise<Admin> {
  const resp = await call<{ data: Admin }>("POST", "/api/admins", {
    name,
    email,
  });
  return resp.data;
}

export async function deleteAdmin(id: string): Promise<void> {
  await call<{ data: { id: string } }>("DELETE", `/api/admins/${id}`);
}

export type Lead = {
  id: string;
  name: string;
  email: string;
};

export async function listLeads(): Promise<Lead[]> {
  const resp = await call<{ data: Lead[] }>("GET", "/api/leads");
  return resp.data;
}

export async function createLead(name: string, email: string): Promise<Lead> {
  const resp = await call<{ data: Lead }>("POST", "/api/leads", { name, email });
  return resp.data;
}

export async function deleteLead(id: string): Promise<void> {
  await call<{ data: { id: string } }>("DELETE", `/api/leads/${id}`);
}

export async function syncTeamScheduler(): Promise<{ synced: number; total: number }> {
  const resp = await call<{ synced: number; total: number }>(
    "POST",
    "/api/sync/team-scheduler",
  );
  return resp;
}

// ---------- Bloom feed + shift snapshots + My Tasks ----------

export async function getSubmissionAges(): Promise<{ data: Record<string, string>; loading: boolean }> {
  return call<{ data: Record<string, string>; loading: boolean }>(
    "GET",
    "/api/bloom/submission-ages",
  );
}

export async function getBloomJobs(force = false, status?: string, aged = false): Promise<Row[]> {
  const params = new URLSearchParams();
  if (force) params.set("force", "1");
  if (status) params.set("status", status);
  if (aged) params.set("aged", "1");
  const qs = params.toString() ? `?${params.toString()}` : "";
  const resp = await call<{ data: Row[] }>("GET", `/api/bloom/jobs${qs}`);
  return resp.data;
}

export async function getBloomProjects(): Promise<ProjectSummary[]> {
  const resp = await call<{ data: ProjectSummary[] }>(
    "GET",
    "/api/bloom/projects",
  );
  return resp.data;
}

export async function publishShift(
  assignments: Record<string, Row[]>,
  flags?: {
    prioritizeNew?: boolean;
    balanceByResponses?: boolean;
    prioritizeUrgency?: boolean;
    prioritizeAged?: boolean;
    specialJobTypes?: boolean;
    retailPipelineOnly?: boolean;
    pgStoreWalkOnly?: boolean;
  },
): Promise<{ id: string; published_at: string }> {
  const resp = await call<{ data: { id: string; published_at: string } }>(
    "POST",
    "/api/shifts/publish",
    { assignments, flags: flags || {} },
  );
  return resp.data;
}

/** Either a publish, or `skipped` with a reason (switched off, nobody
 *  scheduled, nothing new to hand out) — nothing was written then. */
export type AutoPublishResult =
  | { skipped?: false; snapshot_id: string; assigned_jobs: number; reviewer_count: number; published_at: string }
  | { skipped: true; reason: string };

export async function autoPublishShift(shiftTime?: string): Promise<AutoPublishResult> {
  const url = shiftTime
    ? `/api/shifts/auto-publish?shift_time=${encodeURIComponent(shiftTime)}`
    : "/api/shifts/auto-publish";
  return call<AutoPublishResult>("POST", url);
}

export async function getAutoPublishEnabled(): Promise<boolean> {
  const resp = await call<{ data: { enabled: boolean } }>(
    "GET",
    "/api/shifts/auto-publish/settings",
  );
  return resp.data.enabled;
}

export async function setAutoPublishEnabled(enabled: boolean): Promise<boolean> {
  const resp = await call<{ data: { enabled: boolean } }>(
    "POST",
    "/api/shifts/auto-publish/settings",
    { enabled },
  );
  return resp.data.enabled;
}

export async function getAutoClearEnabled(): Promise<boolean> {
  const resp = await call<{ data: { enabled: boolean } }>(
    "GET",
    "/api/shifts/auto-clear/settings",
  );
  return resp.data.enabled;
}

export async function setAutoClearEnabled(enabled: boolean): Promise<boolean> {
  const resp = await call<{ data: { enabled: boolean } }>(
    "POST",
    "/api/shifts/auto-clear/settings",
    { enabled },
  );
  return resp.data.enabled;
}

export async function getLatestShift(): Promise<ShiftSnapshot | null> {
  const resp = await call<{ data: ShiftSnapshot | null }>(
    "GET",
    "/api/shifts/latest",
  );
  return resp.data;
}

export async function getMyTasks(): Promise<MyTasksResponse> {
  const resp = await call<{ data: MyTasksResponse }>("GET", "/api/shifts/my");
  return resp.data;
}

export async function markTaskDone(
  jobId: string,
  note?: string,
  override?: boolean,
): Promise<void> {
  await call<{ data: unknown }>("POST", "/api/shifts/my/complete", {
    job_id: jobId,
    note,
    ...(override ? { override: true } : {}),
  });
}

export type SplitOpenCheck = {
  /** Seconds to hold off before opening; 0 means go now (and the open is recorded). */
  wait: number;
  /** Name of the teammate whose load is registering, when wait > 0. */
  teammate?: string;
};

/** Ask before opening a split job in Collection Review — see api_shifts_my_split_open. */
export async function checkSplitOpen(jobId: string): Promise<SplitOpenCheck> {
  const resp = await call<{ data: SplitOpenCheck }>("POST", "/api/shifts/my/split-open", {
    job_id: jobId,
  });
  return resp.data;
}

export type CloseShiftResult = {
  snapshot_id: string;
  already_closed: boolean;
  completed: number;
  released: number;
};

export async function closeMyShift(): Promise<CloseShiftResult> {
  const resp = await call<{ data: CloseShiftResult }>(
    "POST",
    "/api/shifts/my/close",
  );
  return resp.data;
}

export async function unmarkTaskDone(jobId: string): Promise<void> {
  await call<{ data: unknown }>(
    "DELETE",
    `/api/shifts/my/complete/${encodeURIComponent(jobId)}`,
  );
}

export type Completion = {
  id: string;
  kind: "completion";
  reviewer_email: string;
  project_id: string;
  shift_snapshot_id: string;
  completed_at: string;
  note?: string;
};

export async function listAllCompletions(): Promise<{
  snapshot_id: string | null;
  completions: Completion[];
}> {
  const resp = await call<{
    data: { snapshot_id: string | null; completions: Completion[] };
  }>("GET", "/api/shifts/completions");
  return resp.data;
}

export async function resetAllCompletions(): Promise<{ deleted: number }> {
  const resp = await call<{ data: { deleted: number } }>(
    "DELETE",
    "/api/shifts/completions",
  );
  return resp.data;
}

export type ReviewerProgress = {
  email: string;
  name: string;
  color?: string | null;
  total: number;
  completed: number;
  pending: number;
  first_priority: number | null;
  last_priority: number | null;
};

export type ShiftOverview = {
  snapshot_id: string | null;
  published_at?: string;
  reviewers: ReviewerProgress[];
};

export async function getShiftOverview(): Promise<ShiftOverview> {
  const resp = await call<{ data: ShiftOverview }>("GET", "/api/shifts/overview");
  return resp.data;
}

export type LeaderboardReviewer = {
  email: string;
  name: string;
  color?: string | null;
  total: number;
  /** Mon–Sun jobs-completed counts. */
  days: number[];
  /** Responses cleared this week (volume). */
  responses: number;
  /** Mon–Sun responses-cleared counts. */
  resp_days: number[];
  /** Hours from shift start to last check-off, across the period. */
  hours: number;
  /** The same hours, per day. 0 for days logged before hours were recorded. */
  hours_days: number[];
  /** Responses on days that have hours — the numerator for responses/hr. */
  timed_responses: number;
};

export type LeaderboardPeriod = "week" | "month";

export type Leaderboard = {
  period: LeaderboardPeriod;
  /** ISO week key ("2026-W41") — week period only. */
  week?: string;
  week_start?: string;
  /** "YYYY-MM" — month period only. */
  month?: string;
  month_start?: string;
  /** Mon–Sun for a week; "1".."31" for a month. */
  day_labels: string[];
  /** ISO date for each entry in day_labels. */
  day_keys: string[];
  reviewers: LeaderboardReviewer[];
  team_total: number;
  team_responses: number;
  /** Reviewer-hours, summed across the team. */
  team_hours: number;
  team_timed_responses: number;
  totals_by_day: number[];
  best_day: number | null;
};

/** Weekly standings by default (resets Monday); pass `period: "month"` and an
 *  optional `month` ("YYYY-MM") for the monthly view. */
export async function getLeaderboard(
  opts: { period?: LeaderboardPeriod; month?: string } = {},
): Promise<Leaderboard> {
  const params = new URLSearchParams();
  if (opts.period) params.set("period", opts.period);
  if (opts.month) params.set("month", opts.month);
  const qs = params.toString();
  const resp = await call<{ data: Leaderboard }>(
    "GET",
    `/api/shifts/leaderboard${qs ? `?${qs}` : ""}`,
  );
  return resp.data;
}

export type ShiftJob = {
  id: string;
  projectId: string;
  jobId: string;
  priority: number | null;
  unreviewedCount: number;
  name: string;
  completed: boolean;
  oldestSubmission: string;
  groupIds: string[];
  /** Emails sharing this job when it was split across reviewers; empty otherwise. */
  splitWith?: string[];
  /** FieldAgent says this reviewer is in review on the job right now. */
  inReview?: boolean;
};

export type ReviewerJobs = {
  email: string;
  name: string;
  color?: string;
  jobs: ShiftJob[];
};

export type ShiftJobs = {
  snapshot_id: string | null;
  published_at?: string;
  jobs_by_reviewer: ReviewerJobs[];
};

export async function getShiftJobs(): Promise<ShiftJobs> {
  const resp = await call<{ data: ShiftJobs }>("GET", "/api/shifts/jobs");
  return resp.data;
}


/** One checkmark on the current shift, for Team Assignments' Check-offs tab. */
export type Checkoff = {
  id: string;
  reviewerEmail: string;
  reviewerName: string;
  reviewerColor?: string | null;
  jobId: string;
  projectId: string;
  jobName: string;
  completedAt: string | null;
  /** Checked off past the "still has unreviewed responses" warning. */
  overridden: boolean;
  note: string;
  /** The job came back with new responses after this check-off. */
  superseded: boolean;
  /** Unreviewed in the feed right now; null when it has left the feed. */
  unreviewedNow: number | null;
};

export type CheckoffDay = {
  /** The local (Central) day shown, YYYY-MM-DD. */
  date: string;
  /** The days the log keeps: the last two weeks, today included. */
  window: { oldest: string; newest: string };
  checkoffs: Checkoff[];
};

/** Check-offs for one day; omit `date` for today. */
export async function getCheckoffs(date?: string): Promise<CheckoffDay> {
  const qs = date ? `?date=${encodeURIComponent(date)}` : "";
  const resp = await call<{ data: CheckoffDay }>("GET", `/api/shifts/checkoffs${qs}`);
  return resp.data;
}

export type ClearMode = "active" | "completed" | "all" | "reset";

/**
 * Clear shift tasks/completions. Pass `reviewerEmail` to scope the clear to a
 * single reviewer — the shift stays live for everyone else.
 */
export async function clearShift(
  mode: ClearMode,
  reviewerEmail?: string,
): Promise<{
  mode: ClearMode;
  cleared_rows: number;
  cleared_completions: number;
}> {
  const body: { mode: ClearMode; reviewer_email?: string } = { mode };
  if (reviewerEmail) body.reviewer_email = reviewerEmail;
  const resp = await call<{
    data: { mode: ClearMode; cleared_rows: number; cleared_completions: number };
  }>("POST", "/api/shifts/clear", body);
  return resp.data;
}

export async function removeJobFromReviewer(
  reviewerEmail: string,
  jobId: string,
): Promise<void> {
  await call<{ data: unknown }>(
    "POST",
    "/api/shifts/remove-job",
    { reviewer_email: reviewerEmail, job_id: jobId },
  );
}
