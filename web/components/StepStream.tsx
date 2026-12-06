import type { Step } from "@/lib/api";
import { SafeText } from "./SafeText";

type Props = { steps: Step[]; live: boolean; siteUrl: string; projects: string[] };

export function StepStream({ steps, live, siteUrl, projects }: Props) {
  return (
    <section aria-label="Agent steps">
      <h2 className="mb-1 text-lg font-semibold">Steps</h2>
      {steps.length === 0 && <p className="text-sm text-gray-500">{live ? "Working…" : "No steps."}</p>}
      <ol className="space-y-1 text-sm">
        {steps.map((s, i) => (
          <li key={`${s.at}-${i}`}>
            <span className="mr-2 rounded bg-gray-100 px-1 font-mono text-xs dark:bg-gray-800">
              {s.kind}
            </span>
            <SafeText text={s.text} siteUrl={siteUrl} projects={projects} />
          </li>
        ))}
      </ol>
      {live && steps.length > 0 && <p className="mt-1 text-sm text-gray-500">Working…</p>}
    </section>
  );
}
