"use client";

import { useParams } from "next/navigation";
import { useCallback, useEffect, useState } from "react";

import { ApprovalCard } from "@/components/ApprovalCard";
import { FeedbackForm } from "@/components/FeedbackForm";
import { SafeText } from "@/components/SafeText";
import { StepStream } from "@/components/StepStream";
import { Timeline } from "@/components/Timeline";
import {
  api,
  FINISHED,
  OUTCOME_BADGE,
  RATABLE,
  STOP_AT,
  streamUrl,
  type DecisionInput,
  type Step,
  type TaskView,
} from "@/lib/api";
import { useMe } from "@/lib/session";

const RECONNECT_MS = 1000;

export default function TaskPage() {
  const params = useParams<{ id: string }>();
  const id = params.id;
  const me = useMe();
  const [view, setView] = useState<TaskView | null>(null);
  const [steps, setSteps] = useState<Step[]>([]);
  const [error, setError] = useState<string | null>(null);
  const [round, setRound] = useState(0);

  const apply = useCallback((v: TaskView) => {
    setView(v);
    setSteps(v.steps);
  }, []);

  const reload = useCallback(async () => {
    try {
      apply(await api.task(id));
      setError(null);
    } catch (e) {
      setError(e instanceof Error ? e.message : "Could not load the task.");
    }
  }, [id, apply]);

  useEffect(() => {
    if (me === null) return;
    let live = true;
    api
      .task(id)
      .then((v) => live && apply(v))
      .catch((e: unknown) => live && setError(e instanceof Error ? e.message : "Could not load the task."));
    return () => {
      live = false;
    };
  }, [me, id, apply]);

  const streaming = view !== null && !STOP_AT.has(view.lifecycle);

  useEffect(() => {
    if (!streaming) return;
    const source = new EventSource(streamUrl(id));
    let timer: ReturnType<typeof setTimeout> | undefined;
    const finish = () => {
      source.close();
      // Read the settled state, then, if the task is still going, listen again.
      void reload().then(() => {
        timer = setTimeout(() => setRound((n) => n + 1), RECONNECT_MS);
      });
    };
    source.addEventListener("step", (e) => {
      const step = JSON.parse((e as MessageEvent<string>).data) as Step;
      setSteps((cur) =>
        cur.some((s) => s.at === step.at && s.kind === step.kind && s.text === step.text)
          ? cur
          : [...cur, step],
      );
    });
    source.addEventListener("state", (e) => {
      const { lifecycle } = JSON.parse((e as MessageEvent<string>).data) as {
        lifecycle: string | null;
      };
      setView((cur) => (cur && lifecycle ? { ...cur, lifecycle } : cur));
      if (lifecycle && STOP_AT.has(lifecycle)) finish();
    });
    source.onerror = finish;
    return () => {
      source.close();
      if (timer) clearTimeout(timer);
    };
  }, [id, streaming, round, reload]);

  if (me === null) return <p className="text-sm text-gray-500">Loading…</p>;
  if (view === null) {
    return error ? (
      <p role="alert" className="text-sm text-red-700 dark:text-red-400">
        {error}
      </p>
    ) : (
      <p className="text-sm text-gray-500">Loading…</p>
    );
  }

  const badge = OUTCOME_BADGE[view.outcome_kind];
  const decide = async (input: DecisionInput) => {
    if (view.plan_hash === null) return;
    try {
      apply(await api.decide(id, view.plan_hash, input));
      setError(null);
    } catch (e) {
      setError(e instanceof Error ? e.message : "The decision was not accepted.");
    }
  };

  return (
    <div className="space-y-6">
      <header className="space-y-1">
        <h1 className="text-xl font-semibold">
          <SafeText text={view.request} siteUrl={me.site_url} projects={me.projects} />
        </h1>
        <p className="text-sm text-gray-600 dark:text-gray-400">
          {view.requester} · <span data-testid="lifecycle">{view.lifecycle}</span>
        </p>
      </header>

      <StepStream steps={steps} live={streaming} siteUrl={me.site_url} projects={me.projects} />

      {view.answer !== null && (
        <section aria-label="Answer" className="rounded border border-gray-200 p-3 dark:border-gray-700">
          {badge && (
            <span className="mb-1 mr-2 inline-block rounded bg-gray-200 px-2 py-0.5 text-xs font-semibold dark:bg-gray-700">
              {badge}
            </span>
          )}
          <SafeText text={view.answer} siteUrl={me.site_url} projects={me.projects} />
        </section>
      )}

      {view.plan.length > 0 && view.lifecycle === "awaiting_approval" && (
        <ApprovalCard
          view={view}
          siteUrl={me.site_url}
          projects={me.projects}
          onDecide={decide}
          error={error}
        />
      )}
      {view.plan.length > 0 && view.lifecycle !== "awaiting_approval" && (
        <ApprovalCard
          view={{ ...view, can_approve: false, can_edit: false, can_reject: false }}
          siteUrl={me.site_url}
          projects={me.projects}
          onDecide={decide}
        />
      )}
      {view.lifecycle !== "awaiting_approval" && error && (
        <p role="alert" className="text-sm text-red-700 dark:text-red-400">
          {error}
        </p>
      )}

      {!FINISHED.has(view.lifecycle) && view.requester === me.username && (
        <button
          type="button"
          className="rounded border border-gray-400 px-3 py-1.5 text-sm"
          onClick={async () => {
            try {
              apply(await api.cancel(id, "Cancelled by the requester."));
            } catch (e) {
              setError(e instanceof Error ? e.message : "Could not cancel.");
            }
          }}
        >
          Cancel task
        </button>
      )}

      <Timeline entries={view.timeline} siteUrl={me.site_url} projects={me.projects} />

      {RATABLE.has(view.lifecycle) && view.requester === me.username && (
        <FeedbackForm
          existing={view.feedback}
          onSubmit={async (score, correction) => apply(await api.feedback(id, score, correction))}
        />
      )}
    </div>
  );
}
