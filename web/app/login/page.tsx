"use client";

import { useRouter } from "next/navigation";
import { useState } from "react";

import { api } from "@/lib/api";

export default function LoginPage() {
  const router = useRouter();
  const [username, setUsername] = useState("");
  const [error, setError] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);

  return (
    <form
      className="max-w-sm space-y-3"
      onSubmit={async (e) => {
        e.preventDefault();
        setBusy(true);
        setError(null);
        try {
          await api.login(username.trim());
          router.push("/");
        } catch (err) {
          setError(err instanceof Error ? err.message : "Could not sign in.");
          setBusy(false);
        }
      }}
    >
      <h1 className="text-xl font-semibold">Sign in</h1>
      <p className="text-sm text-gray-600 dark:text-gray-400">
        Local sign-in: enter a username from the team configuration. There is no password.
      </p>
      <label className="block text-sm" htmlFor="username">
        Username
      </label>
      <input
        id="username"
        autoFocus
        className="w-full rounded border border-gray-300 px-2 py-1 dark:border-gray-600 dark:bg-transparent"
        value={username}
        onChange={(e) => setUsername(e.target.value)}
      />
      {error && (
        <p role="alert" className="text-sm text-red-700 dark:text-red-400">
          {error}
        </p>
      )}
      <button
        type="submit"
        disabled={busy || username.trim() === ""}
        className="rounded bg-gray-900 px-3 py-1.5 text-sm font-medium text-white disabled:opacity-40 dark:bg-gray-100 dark:text-gray-900"
      >
        Sign in
      </button>
    </form>
  );
}
