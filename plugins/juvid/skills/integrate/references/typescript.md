# TypeScript pattern (fetch)

Adapt to the project (Node 18+ has global `fetch`; use the project's HTTP client if it has one).

```ts
// Call configureJuvid once at startup with the key from the project's own settings or secret store.
let config: { apiKey: string; base: string } | undefined;
export function configureJuvid(opts: { apiKey: string; baseUrl?: string }): void {
  config = { apiKey: opts.apiKey, base: `${(opts.baseUrl ?? "https://juvid.ai/api").replace(/\/$/, "")}/v1` };
}
const RETRY = new Set([429, 502, 503, 504]);

export type Segment = { start: number; end: number; score: number };
export type Slot = { start: number; end: number; p: number };
export type Answer =
  | { type: "noul"; noul: number }
  | { type: "choice"; choice: string; probabilities: Record<string, number>; confidence?: number }
  | { type: "score"; score: number; legend: Record<string, string>; probabilities: Record<string, number>; confidence?: number }
  | {
      type: "time";
      presence: number;
      // Default output. Absent when the question sets `output: "slots"`.
      best?: Segment | null;
      segments?: Segment[];
      // Only with `output: "slots"`: the probability for each slot, in time order.
      slots?: Slot[];
      resolution_s?: number;
    };

export type Job = {
  job_id: string;
  status: "queued" | "processing" | "succeeded" | "failed";
  model: string;
  result: { id: string; answers: Record<string, Answer>; partial_failures?: Record<string, unknown> } | null;
  error: string | null;
};

export class JuvidError extends Error {
  constructor(public status: number, public code: string | undefined, public detail: unknown) {
    super(`${status} ${code ?? ""}: ${typeof detail === "string" ? detail : JSON.stringify(detail)}`);
  }
}

const sleep = (ms: number) => new Promise((r) => setTimeout(r, ms));

async function call<T>(method: string, path: string, body?: unknown, retries = 5): Promise<T> {
  if (!config) throw new Error("call configureJuvid first");
  const { apiKey: key, base: BASE } = config;
  for (let attempt = 0; ; attempt++) {
    const res = await fetch(`${BASE}${path}`, {
      method,
      headers: { Authorization: `Bearer ${key}`, ...(body ? { "Content-Type": "application/json" } : {}) },
      body: body ? JSON.stringify(body) : undefined,
    });
    if (RETRY.has(res.status) && attempt < retries) {
      const ra = Number(res.headers.get("retry-after"));
      await sleep((Number.isFinite(ra) && ra > 0 ? ra : Math.min(2 ** attempt, 30)) * 1000 + Math.random() * 1000);
      continue;
    }
    const text = await res.text();
    const json = text ? JSON.parse(text) : undefined;
    if (!res.ok) throw new JuvidError(res.status, json?.code, json?.detail ?? text);
    return json as T;
  }
}

export async function createJob(
  video: { url: string } | { upload_id: string } | { video_id: string },
  questions: Record<string, unknown>,
  opts: { state?: string; callbackUrl?: string } = {},
): Promise<string> {
  const { job_id } = await call<{ job_id: string }>("POST", "/ask/jobs", {
    state: opts.state ?? "A video submitted for review.",
    video,
    questions,
    ...(opts.callbackUrl ? { callback_url: opts.callbackUrl } : {}),
  });
  return job_id;
}

export const getJob = (jobId: string) => call<Job>("GET", `/ask/jobs/${encodeURIComponent(jobId)}`);

export async function waitJob(jobId: string, timeoutMs = 900_000): Promise<Job> {
  const deadline = Date.now() + timeoutMs;
  for (let interval = 2000; ; interval = Math.min(interval * 1.5, 10_000)) {
    const job = await getJob(jobId);
    if (job.status === "succeeded" || job.status === "failed") return job;
    if (Date.now() > deadline) throw new Error(`juvid job ${jobId} timed out`);
    await sleep(interval);
  }
}
```

Uploads: send `multipart/form-data` with a known length (for example `FormData` with a `Blob` from `fs.openAsBlob(path)` on Node 20+). The API rejects chunked bodies (`411`) and videos over 1080p (`422 ask_upload_resolution_too_high`).
