import type { Metadata } from "next";
import Link from "next/link";

import { InboxBadge } from "@/components/InboxBadge";
import "./globals.css";

export const metadata: Metadata = {
  title: "lockkeeper",
  description: "Jira requests with an approval step.",
};

export default function RootLayout({ children }: { children: React.ReactNode }) {
  return (
    <html lang="en">
      <body>
        <header className="flex items-center justify-between border-b border-gray-200 px-6 py-3 dark:border-gray-700">
          <Link href="/" className="font-semibold">
            lockkeeper
          </Link>
          <InboxBadge />
        </header>
        <main className="mx-auto max-w-3xl px-6 py-6">{children}</main>
      </body>
    </html>
  );
}
