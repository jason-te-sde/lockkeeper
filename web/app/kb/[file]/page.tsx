import { readFile } from "node:fs/promises";
import path from "node:path";

import { notFound } from "next/navigation";

import { isKbFile, sections } from "@/lib/kb";

export const dynamic = "force-dynamic";

export default async function KbPage({ params }: { params: Promise<{ file: string }> }) {
  const { file } = await params;
  if (!isKbFile(file)) notFound();
  const dir = path.resolve(/*turbopackIgnore: true*/ process.env.LOCKKEEPER_KB_DIR ?? "../kb");
  let source: string;
  try {
    source = await readFile(path.join(dir, file), "utf8");
  } catch {
    notFound();
  }
  return (
    <article className="space-y-6">
      <h1 className="text-xl font-semibold">{file}</h1>
      {sections(source).map((s) => (
        <section key={s.id}>
          <h2 id={s.id} className="mb-1 text-lg font-semibold">
            {s.title}
          </h2>
          <p className="whitespace-pre-wrap text-sm">{s.body}</p>
        </section>
      ))}
    </article>
  );
}
