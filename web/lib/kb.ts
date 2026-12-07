// Same rules as src/lockkeeper/kb.py: sections start at "## ", slug is the lowercased
// heading with runs of non-alphanumerics replaced by "-".
export type KbSection = { title: string; id: string; body: string };

const NON_ALNUM = /[^a-z0-9]+/g;
const FILE = /^[a-z0-9-]+\.md$/;

export function slug(heading: string): string {
  return heading.toLowerCase().replace(NON_ALNUM, "-").replace(/^-+|-+$/g, "");
}

export function isKbFile(name: string): boolean {
  return FILE.test(name);
}

export function sections(source: string): KbSection[] {
  const out: KbSection[] = [];
  let title: string | null = null;
  let body: string[] = [];
  const flush = () => {
    if (title !== null) out.push({ title, id: slug(title), body: body.join("\n").trim() });
  };
  for (const line of source.split(/\r?\n/)) {
    if (line.startsWith("## ")) {
      flush();
      title = line.slice(3).trim();
      body = [];
    } else if (title !== null) {
      body.push(line);
    }
  }
  flush();
  return out;
}
