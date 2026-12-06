"use client";

import { useState } from "react";

import type { Feedback } from "@/lib/api";

type Props = {
  existing: Feedback | null;
  onSubmit: (score: number, correction: string) => Promise<void>;
};

export function FeedbackForm({ existing, onSubmit }: Props) {
  const [score, setScore] = useState(existing?.score ?? 5);
  const [correction, setCorrection] = useState(existing?.correction ?? "");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);

  return (
    <form
      aria-label="Feedback"
      className="space-y-2"
      onSubmit={async (e) => {
        e.preventDefault();
        setBusy(true);
        setError(null);
        try {
          await onSubmit(score, correction);
        } catch (err) {
          setError(err instanceof Error ? err.message : "Could not send feedback.");
        } finally {
          setBusy(false);
        }
      }}
    >
      <h2 className="text-lg font-semibold">Feedback</h2>
      {existing && <p className="text-sm">Thanks. You rated this {existing.score} of 5.</p>}
      <label className="block text-sm" htmlFor="fb-score">
        Score
      </label>
      <select
        id="fb-score"
        className="rounded border border-gray-300 px-2 py-1 text-sm dark:border-gray-600 dark:bg-transparent"
        value={score}
        onChange={(e) => setScore(Number(e.target.value))}
      >
        {[1, 2, 3, 4, 5].map((n) => (
          <option key={n} value={n}>
            {n}
          </option>
        ))}
      </select>
      <label className="block text-sm" htmlFor="fb-correction">
        What should it have done? (optional)
      </label>
      <textarea
        id="fb-correction"
        className="w-full rounded border border-gray-300 px-2 py-1 text-sm dark:border-gray-600 dark:bg-transparent"
        rows={2}
        maxLength={4000}
        value={correction}
        onChange={(e) => setCorrection(e.target.value)}
      />
      {error && (
        <p role="alert" className="text-sm text-red-700 dark:text-red-400">
          {error}
        </p>
      )}
      <button
        type="submit"
        disabled={busy}
        className="rounded border border-gray-400 px-3 py-1.5 text-sm font-medium disabled:opacity-40"
      >
        {existing ? "Update feedback" : "Send feedback"}
      </button>
    </form>
  );
}
