import type { TimelineEntry } from "@/lib/api";
import { SafeText } from "./SafeText";

type Props = { entries: TimelineEntry[]; siteUrl: string; projects: string[] };

export function Timeline({ entries, siteUrl, projects }: Props) {
  if (entries.length === 0) return null;
  return (
    <section aria-label="Timeline">
      <h2 className="mb-1 text-lg font-semibold">Timeline</h2>
      <ol className="space-y-1 text-sm">
        {entries.map((e, i) => (
          <li key={`${e.at}-${i}`}>
            <time className="mr-2 font-mono text-xs text-gray-500" dateTime={new Date(e.at).toISOString()}>
              {new Date(e.at).toLocaleTimeString()}
            </time>
            {e.label}
            {e.text !== null && (
              <>
                {": "}
                <SafeText text={e.text} siteUrl={siteUrl} projects={projects} />
              </>
            )}
          </li>
        ))}
      </ol>
    </section>
  );
}
