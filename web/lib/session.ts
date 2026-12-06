"use client";

import { useRouter } from "next/navigation";
import { useEffect, useState } from "react";

import { ApiError, api, type Me } from "./api";

/** The signed-in user, or a redirect to /login when there is none. */
export function useMe(): Me | null {
  const router = useRouter();
  const [me, setMe] = useState<Me | null>(null);
  useEffect(() => {
    let live = true;
    api
      .me()
      .then((m) => live && setMe(m))
      .catch((e: unknown) => {
        if (live && e instanceof ApiError && e.status === 401) router.replace("/login");
      });
    return () => {
      live = false;
    };
  }, [router]);
  return me;
}
