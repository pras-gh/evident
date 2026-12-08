import type { Metadata } from "next";
import { AppHeader } from "@/components/brand/AppHeader";
import { Unsubscribe } from "@/components/account/Unsubscribe";

export const metadata: Metadata = {
  title: "Unsubscribe — Parallx",
  robots: { index: false },
};
export const dynamic = "force-dynamic";

/** Where an email's unsubscribe link lands: one click, signed in or not. */
export default async function UnsubscribePage({ searchParams }: {
  searchParams: Promise<{ token?: string }>;
}) {
  const { token } = await searchParams;
  return (
    <>
      <AppHeader />
      <main className="doc">
        <Unsubscribe token={token?.trim() || null} />
      </main>
    </>
  );
}
