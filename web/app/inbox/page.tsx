"use client";

import { useEffect, useState } from "react";

import { TaskList } from "@/components/TaskList";
import { api, type TaskSummary } from "@/lib/api";
import { useMe } from "@/lib/session";

export default function InboxPage() {
  const me = useMe();
  const [tasks, setTasks] = useState<TaskSummary[] | null>(null);

  useEffect(() => {
    if (me === null) return;
    api.inbox().then(setTasks).catch(() => setTasks([]));
  }, [me]);

  if (me === null || tasks === null) return <p className="text-sm text-gray-500">Loading…</p>;
  return (
    <div className="space-y-3">
      <h1 className="text-xl font-semibold">Inbox</h1>
      <TaskList tasks={tasks} empty="Nothing is waiting for you." />
    </div>
  );
}
