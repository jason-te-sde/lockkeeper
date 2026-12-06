import type { ReactNode } from "react";

type Props = { text: string; siteUrl: string; projects: string[] };

const KEY = "[A-Z][A-Z0-9_]*-[0-9]+";
const NOT_WORD = "(?<![A-Za-z0-9_/.#-])";
const AFTER_KEY = "(?![A-Za-z0-9_-])";

function escape(value: string): string {
  return value.replace(/[.*+?^${}()|[\]\\]/g, "\\$&");
}

/** Plain text with a few safe anchors: allowlisted issue keys and kb refs. Never raw HTML. */
export function SafeText({ text, siteUrl, projects }: Props) {
  const base = siteUrl.replace(/\/+$/, "");
  const allowed = new Set(projects);
  const parts = [
    `(?<url>${escape(base)}/browse/(?<urlKey>${KEY}))${AFTER_KEY}`,
    `${NOT_WORD}(?<key>${KEY})${AFTER_KEY}`,
    `${NOT_WORD}(?<kb>kb/(?<file>[a-z0-9-]+\\.md)#(?<anchor>[a-z0-9-]+))(?![a-z0-9-])`,
  ];
  const pattern = new RegExp(parts.join("|"), "g");
  const inProject = (key: string) => allowed.has(key.slice(0, key.lastIndexOf("-")));
  const out: ReactNode[] = [];
  let last = 0;
  for (const m of text.matchAll(pattern)) {
    const g = m.groups ?? {};
    let href: string | null = null;
    let label = m[0];
    if (g.url && g.urlKey && inProject(g.urlKey)) {
      href = `${base}/browse/${g.urlKey}`;
      label = g.url;
    } else if (g.key && inProject(g.key)) {
      href = `${base}/browse/${g.key}`;
    } else if (g.kb && g.file && g.anchor) {
      href = `/kb/${g.file}#${g.anchor}`;
      label = g.kb;
    }
    if (href === null) continue;
    const start = m.index ?? 0;
    if (start > last) out.push(text.slice(last, start));
    out.push(
      <a
        key={start}
        href={href}
        rel="noopener noreferrer"
        className="text-blue-700 underline dark:text-blue-400"
      >
        {label}
      </a>,
    );
    last = start + label.length;
  }
  if (last < text.length) out.push(text.slice(last));
  return <span className="whitespace-pre-wrap break-words">{out}</span>;
}
