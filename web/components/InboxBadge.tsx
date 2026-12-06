"use client";

import Link from "next/link";
import { usePathname, useRouter } from "next/navigation";
import { useEffect, useState } from "react";

import { api, type Me } from "@/lib/api";

const POLL_MS = 10_000;

/** The header: inbox link with its count, who is signed in, and sign out. */
export function InboxBadge() {
  const router = useRouter();
  const pathname = usePathname();
  const [me, setMe] = useState<Me | null>(null);

  useEffect(() => {
    let live = true;
    const load = () =>
      api
        .me()
        .then((m) => live && setMe(m))
        .catch(() => live && setMe(null));
    void load();
    const timer = setInterval(load, POLL_MS);
    return () => {
      live = false;
      clearInterval(timer);
    };
  }, [pathname]);

  if (me === null) return null;
  return (
    <nav className="flex items-center gap-4 text-sm" aria-label="Account">
      <Link href="/inbox" className="underline">
        Inbox <span data-testid="inbox-count">{me.inbox_count}</span>
      </Link>
      <span>{me.username}</span>
      <button
        type="button"
        className="underline"
        onClick={async () => {
          await api.logout();
          setMe(null);
          router.replace("/login");
        }}
      >
        Sign out
      </button>
    </nav>
  );
}
