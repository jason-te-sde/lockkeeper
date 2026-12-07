import type { ActionView, TaskView } from "@/lib/api";

export const SITE = "https://mock.atlassian.net";
export const PROJECTS = ["WEB", "API"];

export function action(over: Partial<ActionView> = {}): ActionView {
  return {
    index: 0,
    tool: "update_fields",
    target_ref: "WEB-3",
    target_version: "v1",
    current_version: "v1",
    stale: false,
    args: { key: "WEB-3", priority: "Highest" },
    diff: [{ field: "priority", before: "Medium", after: "Highest" }],
    state: "proposed",
    ...over,
  };
}

export function view(over: Partial<TaskView> = {}): TaskView {
  return {
    task_id: "t1",
    requester: "dana",
    request: "raise the priority of WEB-3",
    lifecycle: "awaiting_approval",
    status: "awaiting_approval",
    steps: [],
    answer: null,
    outcome_kind: "write",
    plan: [action()],
    plan_hash: "h1",
    policy: "self",
    eligible: ["dana"],
    can_approve: true,
    can_edit: true,
    can_reject: true,
    timeline: [],
    feedback: null,
    created_at: 0,
    ...over,
  };
}
