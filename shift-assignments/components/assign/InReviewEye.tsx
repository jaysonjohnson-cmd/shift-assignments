/**
 * The admin-side twin of My Tasks' eye: FieldAgent says this reviewer is in
 * review on the job right now. Reads the feed's activeReviewerNames, so it
 * lags the feed cache by up to a minute.
 */
export function InReviewEye({ who }: { who?: string }) {
  const label = `${who || "Reviewer"} is in review on this in FieldAgent`;
  return (
    <span
      title={label}
      aria-label={label}
      className="mr-1.5 inline-flex h-6 w-6 shrink-0 items-center justify-center rounded-full border border-storesight-accent/40 bg-storesight-accent/10 align-middle text-storesight-primary dark:border-storesight-accent-light/40 dark:bg-storesight-accent/20 dark:text-storesight-accent-light"
    >
      <svg width="13" height="13" viewBox="0 0 24 24" fill="none" aria-hidden>
        <path
          d="M2 12s3.5-7 10-7 10 7 10 7-3.5 7-10 7S2 12 2 12Z"
          stroke="currentColor"
          strokeWidth="1.8"
          strokeLinejoin="round"
        />
        <circle cx="12" cy="12" r="3" stroke="currentColor" strokeWidth="1.8" />
      </svg>
    </span>
  );
}
