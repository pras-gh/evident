import type {
  CardDetail,
  CitationRef,
  CompanyListItem,
  CompanyTimeline,
  DocumentDetail,
  DocumentSummary,
  DocumentView,
  EntityDetail,
  MemoryCard,
  MemorySummary,
  PageView,
  ResolvedCitation,
  ResolvedEvidence,
  AskResponse,
  SearchOutcome,
  SearchResponse,
  SyncStatus,
  Filing,
  Financials,
} from "./types";

/**
 * The API, from server components. Server-only: it reads the session cookie
 * (next/headers) and forwards it, so the API sees who is asking. Client
 * components use lib/client-api.ts, which goes through the /api proxy.
 *
 * Research is per person, so a gated call is never cached; public data
 * (the company list, what was just filed, the plans) is, and is fetched
 * without the cookie so one person's response can never be served to another.
 */
import { cache } from "react";
import { cookies, headers } from "next/headers";
import { redirect } from "next/navigation";
import type { AlertFiling, AlertSettings, Me, MyFilings, Plan, ResearchAccess, Subscription,
              Usage } from "./types";

const BASE = process.env.API_URL ?? "http://localhost:8000/v1";
export const SESSION_COOKIE = "parallx_session";

/** An API refusal, with its status and body, for the page to act on. */
export class ApiFailure extends Error {
  constructor(public status: number, public body: Record<string, unknown> | null, path: string) {
    super(`${status} — ${path}`);
  }
}

async function auth(): Promise<Record<string, string>> {
  const token = (await cookies()).get(SESSION_COOKIE)?.value;
  return token ? { cookie: `${SESSION_COOKIE}=${token}` } : {};
}

/** A session that has expired mid-visit: sign in, and come back here. */
async function signInAgain(): Promise<never> {
  const here = (await headers()).get("x-parallx-path") ?? "/";
  redirect(`/signin?next=${encodeURIComponent(here)}`);
}

async function get<T>(path: string, revalidate = 60, opts: { public?: boolean } = {}): Promise<T> {
  const res = await fetch(`${BASE}${path}`, opts.public
    ? { next: { revalidate } }
    : { headers: await auth(), cache: "no-store" });
  if (res.status === 401 && !opts.public) await signInAgain();
  if (!res.ok) throw new ApiFailure(res.status, await res.json().catch(() => null), path);
  return res.json() as Promise<T>;
}

export const getCompanies = () => get<CompanyListItem[]>(`/companies`, 60, { public: true });
export const getSyncStatus = () => get<SyncStatus>(`/sync`, 30, { public: true });
export const getPlans = () => get<Plan[]>(`/plans`, 300, { public: true });
/** What was filed lately: news, not the history a backfill indexes. */
export const getLatestFilings = (limit = 8, days = 14) =>
  get<Filing[]>(`/filings/latest?limit=${limit}&days=${days}&forms=10-K,10-Q,8-K`, 30,
                { public: true });

/** The signed-in person, or null. Once per request however many ask. */
export const getViewer = cache(async (): Promise<Me | null> => {
  const h = await auth();
  if (!h.cookie) return null;
  const res = await fetch(`${BASE}/me`, { headers: h, cache: "no-store" }).catch(() => null);
  return res && res.ok ? ((await res.json()) as Me) : null;
});

export const getUsage = cache(async (): Promise<Usage | null> => {
  const h = await auth();
  if (!h.cookie) return null;
  const res = await fetch(`${BASE}/me/usage`, { headers: h, cache: "no-store" }).catch(() => null);
  return res && res.ok ? ((await res.json()) as Usage) : null;
});

export const getSubscription = cache(async (): Promise<Subscription | null> => {
  const h = await auth();
  if (!h.cookie) return null;
  const res = await fetch(`${BASE}/me/subscription`, { headers: h, cache: "no-store" })
    .catch(() => null);
  return res && res.ok ? ((await res.json()) as Subscription) : null;
});

export type AccessOutcome =
  | { ok: true; access: ResearchAccess }
  | { ok: false; status: number; body: Record<string, any> | null };

/** Start researching a company — spends a credit the first time, never
 *  again. The page renders the paywall on 402, and nothing on 404. */
export async function researchAccess(ticker: string): Promise<AccessOutcome> {
  const res = await fetch(`${BASE}/research/access`, {
    method: "POST", cache: "no-store",
    headers: { ...(await auth()), "content-type": "application/json" },
    body: JSON.stringify({ ticker }),
  });
  if (res.status === 401) await signInAgain();
  const body = await res.json().catch(() => null);
  return res.ok ? { ok: true, access: body as ResearchAccess }
                : { ok: false, status: res.status, body };
}
/** Filing alerts: your settings, your companies' new filings, one filing. */
export const getAlertSettings = () => get<AlertSettings>(`/me/alerts`);
export const getMyFilings = (limit = 10) => get<MyFilings>(`/me/filings?limit=${limit}`);
export const getFiling = (accession: string) =>
  get<AlertFiling>(`/filings/${encodeURIComponent(accession)}`);

export const getCompanyFilings = (t: string, limit = 12) =>
  get<Filing[]>(`/companies/${t}/filings?limit=${limit}`, 60);
export const getFinancials = (t: string, period: "annual" | "quarterly" = "annual") =>
  get<Financials>(`/companies/${t}/financials?period=${period}&periods=${period === "annual" ? 5 : 8}`, 300);
export const getCompany   = (t: string) => get<MemorySummary>(`/companies/${t}`);
export const getCards     = (t: string) => get<MemoryCard[]>(`/companies/${t}/cards`);

async function post<T>(path: string, body: unknown): Promise<T> {
  const res = await fetch(`${BASE}${path}`, {
    method: "POST",
    headers: { ...(await auth()), "content-type": "application/json" },
    body: JSON.stringify(body),
    // resolution depends on what is extracted right now, so never cache it
    cache: "no-store",
  });
  if (res.status === 401) await signInAgain();
  if (!res.ok) throw new ApiFailure(res.status, await res.json().catch(() => null), path);
  return res.json() as Promise<T>;
}

export const getEntity = (t: string, slug: string) =>
  get<EntityDetail>(`/companies/${t}/entities/${encodeURIComponent(slug)}`);

export const getDocumentPages = (documentId: number) =>
  get<DocumentView>(`/documents/${documentId}/pages`, 300);

/** One citation: `entity` scopes its confidence and sets its colour. */
export const getEvidence = (chunkId: number, paragraphId?: string | null, entity?: string | null) => {
  const q = new URLSearchParams();
  if (paragraphId) q.set("paragraph_id", paragraphId);
  if (entity) q.set("entity", entity);
  return get<ResolvedEvidence>(`/evidence/${chunkId}${q.size ? `?${q}` : ""}`, 0);
};

/** A filing and every page, with image URLs, for the viewer. */
export const getDocument = (documentId: number) =>
  get<DocumentDetail>(`/document/${documentId}`, 60);

export { asset } from "./client-api";

/** A company's filings, newest first, with what each supports. */
export const getCompanyDocuments = (t: string) =>
  get<{ ticker: string | null; company: string; documents: DocumentSummary[] }>(
    `/company/${encodeURIComponent(t)}/documents`,
  );

/** One page of a filing: its paragraphs, anchors and — for PDFs — boxes. */
export const getDocumentPage = (documentId: number, page: number) =>
  get<PageView>(`/document/${documentId}/page/${page}`, 300);

/** The most citations POST /v1/evidence/resolve accepts in one call —
 *  MAX_RESOLVE in apps/api/schemas.py. */
export const RESOLVE_BATCH = 1000;

/** Resolve an answer's citations, in as many calls as the API's per-request
 *  limit needs, in parallel. Order is preserved, and a bad citation comes
 *  back `resolved: false` rather than failing the rest. */
export async function resolveCitations(
  citations: CitationRef[],
  post_ = post,
): Promise<ResolvedCitation[]> {
  const batches: CitationRef[][] = [];
  for (let i = 0; i < citations.length; i += RESOLVE_BATCH) {
    batches.push(citations.slice(i, i + RESOLVE_BATCH));
  }
  const results = await Promise.all(
    batches.map((batch) =>
      post_<{ citations: ResolvedCitation[] }>("/evidence/resolve", { citations: batch }),
    ),
  );
  // each batch numbers from 0; renumber so `index` is the position in the whole
  return results.flatMap((r, b) =>
    r.citations.map((c) => ({ ...c, index: c.index + b * RESOLVE_BATCH })),
  );
}

/** What changed between a company's filings. Filtering by category happens in
 *  the API so the facet counts stay honest. */
export const getCompanyTimeline = (t: string, category?: string, entity?: string) => {
  const q = new URLSearchParams({ limit: "500" });
  if (category) q.set("category", category);
  if (entity) q.set("entity", entity);
  return get<CompanyTimeline>(`/company/${encodeURIComponent(t)}/timeline?${q}`);
};

/** Passages from the filings nearest a question, each with its citation.
 *  Never cached: the same question after a re-index should see the new index.
 *  The API's refusals come back as values, so the page can say what to do. */
export async function searchFilings(query: string, ticker?: string,
                                    k = 20): Promise<SearchOutcome> {
  let res: Response;
  try {
    res = await fetch(`${BASE}/search`, {
      method: "POST",
      headers: { ...(await auth()), "content-type": "application/json" },
      body: JSON.stringify({ query, k, ...(ticker ? { ticker } : {}) }),
      cache: "no-store",
    });
  } catch {
    return { ok: false, error: "unreachable",
             message: "The API is not reachable. Start it with tools/dev.sh api." };
  }
  if (res.status === 401) await signInAgain();
  const body = await res.json().catch(() => null);
  if (res.ok) return { ok: true, result: body as SearchResponse };
  if (res.status === 503 && body?.error)
    return { ok: false, error: body.error, message: body.message ?? "" };
  if (res.status === 422)
    return { ok: false, error: "too_short", message: "Type at least two characters." };
  return { ok: false, error: "failed", message: `Search failed: HTTP ${res.status}.` };
}

/** An answer to the query, given what search worked out about it. Null when
 *  the API cannot be asked; an answer it could not write comes back as mode
 *  "none" with a notice saying why. Never cached: live answers go stale, and
 *  Google's terms forbid caching grounded results. */
export async function askQuestion(query: string, kind: string | null | undefined,
                                  chunkIds: number[]): Promise<AskResponse | null> {
  try {
    const res = await fetch(`${BASE}/ask`, {
      method: "POST",
      headers: { ...(await auth()), "content-type": "application/json" },
      body: JSON.stringify({ query, kind: kind ?? null, chunk_ids: chunkIds }),
      cache: "no-store",
    });
    return res.ok ? ((await res.json()) as AskResponse) : null;
  } catch {
    return null;
  }
}
