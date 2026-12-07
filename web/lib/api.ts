export type Json = string | number | boolean | null | Json[] | { [key: string]: Json };

export type FieldDiff = { field: string; before: string | null; after: string | null };

export type ActionView = {
  index: number;
  tool: string;
  target_ref: string | null;
  target_version: string | null;
  current_version: string | null;
  stale: boolean;
  args: Record<string, Json>;
  diff: FieldDiff[];
  state: string;
};

export type Step = { at: number; kind: string; text: string };
export type TimelineEntry = { at: number; label: string; text: string | null };
export type Feedback = {
  task_id: string;
  user: string;
  score: number;
  correction: string;
  at: number;
};
export type OutcomeKind = "write" | "answer" | "clarify" | "refuse" | "unsupported" | "none";

export type TaskView = {
  task_id: string;
  requester: string;
  request: string;
  lifecycle: string;
  status: string;
  steps: Step[];
  answer: string | null;
  outcome_kind: OutcomeKind;
  plan: ActionView[];
  plan_hash: string | null;
  policy: string | null;
  eligible: string[];
  can_approve: boolean;
  can_edit: boolean;
  can_reject: boolean;
  timeline: TimelineEntry[];
  feedback: Feedback | null;
  created_at: number;
};

export type TaskSummary = {
  task_id: string;
  requester: string;
  request: string;
  lifecycle: string;
  created_at: number;
  plan_hash: string | null;
  actions: number;
  policy: string | null;
};

export type Me = {
  username: string;
  inbox_count: number;
  site_url: string;
  projects: string[];
};

export type DecisionInput = {
  decision: "approve" | "reject";
  reason?: string;
  modified?: { index: number; args: Record<string, Json> }[];
};

export class ApiError extends Error {
  readonly status: number;

  constructor(status: number, message: string) {
    super(message);
    this.status = status;
  }
}

async function request<T>(method: string, path: string, body?: unknown): Promise<T> {
  const headers: Record<string, string> = {};
  if (method !== "GET") headers["X-Requested-With"] = "lockkeeper";
  if (body !== undefined) headers["Content-Type"] = "application/json";
  const res = await fetch(`/api${path}`, {
    method,
    headers,
    body: body === undefined ? undefined : JSON.stringify(body),
    credentials: "same-origin",
  });
  if (!res.ok) {
    let detail = res.statusText || `HTTP ${res.status}`;
    try {
      const data: unknown = await res.json();
      if (data && typeof data === "object" && "detail" in data && typeof data.detail === "string") {
        detail = data.detail;
      }
    } catch {
      // keep the status text
    }
    throw new ApiError(res.status, detail);
  }
  return (await res.json()) as T;
}

export const api = {
  login: (username: string) => request<{ username: string }>("POST", "/session", { username }),
  logout: () => request<{ ok: boolean }>("DELETE", "/session"),
  me: () => request<Me>("GET", "/me"),
  tasks: () => request<TaskSummary[]>("GET", "/tasks"),
  submit: (text: string) => request<{ task_id: string }>("POST", "/tasks", { request: text }),
  task: (id: string) => request<TaskView>("GET", `/tasks/${encodeURIComponent(id)}`),
  decide: (id: string, planHash: string, input: DecisionInput) =>
    request<TaskView>("POST", `/tasks/${encodeURIComponent(id)}/decision`, {
      plan_hash: planHash,
      decision: input.decision,
      reason: input.reason ?? "",
      modified: input.modified ?? null,
    }),
  cancel: (id: string, reason: string) =>
    request<TaskView>("POST", `/tasks/${encodeURIComponent(id)}/cancel`, { reason }),
  feedback: (id: string, score: number, correction: string) =>
    request<TaskView>("POST", `/tasks/${encodeURIComponent(id)}/feedback`, { score, correction }),
  inbox: () => request<TaskSummary[]>("GET", "/inbox"),
};

export function streamUrl(id: string): string {
  return `/api/tasks/${encodeURIComponent(id)}/stream`;
}

export const OUTCOME_BADGE: Partial<Record<OutcomeKind, string>> = {
  clarify: "Question",
  refuse: "Refused",
  unsupported: "Unsupported",
};

// The stream ends at these lifecycles, so there is nothing more to wait for.
export const STOP_AT = new Set([
  "awaiting_approval",
  "notified",
  "feedback_collected",
  "needs_attention",
  "cancelled",
  "answered",
]);

export const FINISHED = new Set(["notified", "feedback_collected", "needs_attention", "cancelled", "answered"]);

export const RATABLE = new Set(["notified", "feedback_collected", "needs_attention", "answered"]);
