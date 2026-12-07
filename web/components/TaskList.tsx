import Link from "next/link";

import type { TaskSummary } from "@/lib/api";

export function TaskList({ tasks, empty }: { tasks: TaskSummary[]; empty: string }) {
  if (tasks.length === 0) return <p className="text-sm text-gray-500">{empty}</p>;
  return (
    <ul className="divide-y divide-gray-200 dark:divide-gray-700">
      {tasks.map((t) => (
        <li key={t.task_id} className="py-2">
          <Link href={`/tasks/${encodeURIComponent(t.task_id)}`} className="underline">
            {t.request}
          </Link>
          <p className="text-xs text-gray-600 dark:text-gray-400">
            {t.requester} · {t.lifecycle}
            {t.actions > 0 ? ` · ${t.actions} action${t.actions === 1 ? "" : "s"}` : ""}
          </p>
        </li>
      ))}
    </ul>
  );
}
