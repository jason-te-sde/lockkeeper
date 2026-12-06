"use client";

import { useState } from "react";

import type { ActionView, DecisionInput, Json, TaskView } from "@/lib/api";
import { DiffTable } from "./DiffTable";
import { SafeText } from "./SafeText";

type Props = {
  view: TaskView;
  siteUrl: string;
  projects: string[];
  onDecide: (input: DecisionInput) => Promise<void> | void;
  error?: string | null;
};

// Which argument of each tool a diff field is edited through.
const ARGS_FOR_FIELD: Record<string, string[]> = {
  priority: ["priority"],
  labels: ["labels", "labels_add", "labels_remove"],
  components: ["components"],
  duedate: ["duedate"],
  summary: ["summary"],
  description: ["description"],
  issue_type: ["issue_type"],
  assignee: ["assignee"],
  status: ["to_status"],
  comment: ["body"],
};

export function editableArgs(action: ActionView): string[] {
  const names = new Set<string>();
  for (const d of action.diff) {
    for (const arg of ARGS_FOR_FIELD[d.field] ?? []) {
      const value = action.args[arg];
      if (typeof value === "string" || Array.isArray(value)) names.add(arg);
    }
  }
  return [...names];
}

function toText(value: Json | undefined): string {
  if (Array.isArray(value)) return value.map(String).join(", ");
  return typeof value === "string" ? value : "";
}

function fromText(original: Json | undefined, text: string): Json {
  if (!Array.isArray(original)) return text;
  return text
    .split(",")
    .map((s) => s.trim())
    .filter((s) => s !== "");
}

export function ApprovalCard({ view, siteUrl, projects, onDecide, error }: Props) {
  const [editing, setEditing] = useState(false);
  const [drafts, setDrafts] = useState<Record<string, string>>({});
  const [reason, setReason] = useState("");
  const [busy, setBusy] = useState(false);

  const stale = view.plan.some((a) => a.stale);
  const decidable = view.can_approve || view.can_reject;

  const key = (index: number, arg: string) => `${index}:${arg}`;
  const changed = (a: ActionView, arg: string) =>
    drafts[key(a.index, arg)] !== undefined && drafts[key(a.index, arg)] !== toText(a.args[arg]);

  const edits = () =>
    view.plan
      .filter((a) => editableArgs(a).some((arg) => changed(a, arg)))
      .map((a) => {
        const args: Record<string, Json> = { ...a.args };
        for (const arg of editableArgs(a)) {
          if (changed(a, arg)) args[arg] = fromText(a.args[arg], drafts[key(a.index, arg)]);
        }
        return { index: a.index, args };
      });

  const run = async (input: DecisionInput) => {
    setBusy(true);
    try {
      await onDecide(input);
    } finally {
      setBusy(false);
    }
  };

  const canSubmitEdits = edits().length > 0;
  const button =
    "rounded px-3 py-1.5 text-sm font-medium disabled:cursor-not-allowed disabled:opacity-40";

  return (
    <section
      aria-label="Proposed changes"
      className="rounded-lg border border-gray-300 p-4 dark:border-gray-700"
    >
      <h2 className="mb-2 text-lg font-semibold">Proposed changes</h2>
      <ol className="space-y-4">
        {view.plan.map((a) => (
          <li key={a.index} className="rounded border border-gray-200 p-3 dark:border-gray-700">
            <p className="font-mono text-sm font-semibold">{a.tool}</p>
            {a.target_ref !== null && (
              <p className="text-sm">
                Target: <SafeText text={a.target_ref} siteUrl={siteUrl} projects={projects} />
              </p>
            )}
            {a.target_version !== null && (
              <p className="text-xs text-gray-600 dark:text-gray-400">
                Version at proposal: {a.target_version}. Current: {a.current_version ?? "unknown"}
              </p>
            )}
            {a.stale && (
              <p role="alert" className="my-1 text-sm font-medium text-amber-700 dark:text-amber-400">
                Changed since proposed. Reload before approving.
              </p>
            )}
            <DiffTable diff={a.diff} />
            {editing &&
              editableArgs(a).map((arg) => (
                <div key={arg} className="mt-2">
                  <label className="block text-xs font-medium" htmlFor={`edit-${a.index}-${arg}`}>
                    {arg}
                  </label>
                  <input
                    id={`edit-${a.index}-${arg}`}
                    className="w-full rounded border border-gray-300 px-2 py-1 text-sm dark:border-gray-600 dark:bg-transparent"
                    value={drafts[key(a.index, arg)] ?? toText(a.args[arg])}
                    onChange={(e) => setDrafts({ ...drafts, [key(a.index, arg)]: e.target.value })}
                  />
                </div>
              ))}
          </li>
        ))}
      </ol>

      {view.policy !== null && (
        <p className="mt-3 text-sm">Needs approval from: {view.eligible.join(", ")}</p>
      )}
      {error && (
        <p role="alert" className="mt-2 text-sm text-red-700 dark:text-red-400">
          {error}
        </p>
      )}

      {decidable && (
        <div className="mt-4 space-y-3">
          <div className="flex flex-wrap gap-2">
            {view.can_approve && !editing && (
              <button
                type="button"
                className={`${button} bg-green-700 text-white`}
                disabled={busy || stale}
                onClick={() => run({ decision: "approve" })}
              >
                Approve
              </button>
            )}
            {view.can_approve && view.can_edit && !editing && (
              <button
                type="button"
                className={`${button} border border-gray-400`}
                disabled={busy || stale}
                onClick={() => setEditing(true)}
              >
                Approve with edits
              </button>
            )}
            {editing && (
              <>
                <button
                  type="button"
                  className={`${button} bg-green-700 text-white`}
                  disabled={busy || stale || !canSubmitEdits}
                  onClick={() => run({ decision: "approve", modified: edits() })}
                >
                  Submit edits
                </button>
                <button
                  type="button"
                  className={`${button} border border-gray-400`}
                  onClick={() => {
                    setEditing(false);
                    setDrafts({});
                  }}
                >
                  Cancel edits
                </button>
              </>
            )}
          </div>
          {view.can_reject && (
            <div className="flex flex-wrap items-end gap-2">
              <div className="grow">
                <label className="block text-xs font-medium" htmlFor="reject-reason">
                  Reason
                </label>
                <input
                  id="reject-reason"
                  className="w-full rounded border border-gray-300 px-2 py-1 text-sm dark:border-gray-600 dark:bg-transparent"
                  value={reason}
                  onChange={(e) => setReason(e.target.value)}
                />
              </div>
              <button
                type="button"
                className={`${button} bg-red-700 text-white`}
                disabled={busy || reason.trim() === ""}
                onClick={() => run({ decision: "reject", reason: reason.trim() })}
              >
                Reject
              </button>
            </div>
          )}
        </div>
      )}
    </section>
  );
}
