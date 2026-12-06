"use client";

import { useRouter } from "next/navigation";
import { useEffect, useState } from "react";

import { TaskList } from "@/components/TaskList";
import { api, type TaskSummary } from "@/lib/api";
import { useMe } from "@/lib/session";

export default function HomePage() {
  const router = useRouter();
  const me = useMe();
  const [text, setText] = useState("");
  const [tasks, setTasks] = useState<TaskSummary[]>([]);
  const [error, setError] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);

  useEffect(() => {
    if (me === null) return;
    api.tasks().then(setTasks).catch(() => setTasks([]));
  }, [me]);

  if (me === null) return <p className="text-sm text-gray-500">Loading…</p>;
  return (
    <div className="space-y-8">
      <form
        className="space-y-2"
        onSubmit={async (e) => {
          e.preventDefault();
          setBusy(true);
          setError(null);
          try {
            const { task_id } = await api.submit(text.trim());
            router.push(`/tasks/${encodeURIComponent(task_id)}`);
          } catch (err) {
            setError(err instanceof Error ? err.message : "Could not send the request.");
            setBusy(false);
          }
        }}
      >
        <h1 className="text-xl font-semibold">New request</h1>
        <label className="block text-sm" htmlFor="request">
          What should change in Jira?
        </label>
        <textarea
          id="request"
          rows={3}
          maxLength={4000}
          className="w-full rounded border border-gray-300 px-2 py-1 dark:border-gray-600 dark:bg-transparent"
          value={text}
          onChange={(e) => setText(e.target.value)}
        />
        {error && (
          <p role="alert" className="text-sm text-red-700 dark:text-red-400">
            {error}
          </p>
        )}
        <button
          type="submit"
          disabled={busy || text.trim() === ""}
          className="rounded bg-gray-900 px-3 py-1.5 text-sm font-medium text-white disabled:opacity-40 dark:bg-gray-100 dark:text-gray-900"
        >
          Send request
        </button>
      </form>
      <section>
        <h2 className="mb-2 text-lg font-semibold">Recent requests</h2>
        <TaskList tasks={tasks} empty="No requests yet." />
      </section>
    </div>
  );
}
