import type {
  AssetCollection,
  ImageResult,
  Policy,
  SignReaderJob,
  ZoneCollection,
} from "./types";

async function getJson<T>(url: string, signal?: AbortSignal): Promise<T> {
  const res = await fetch(url, { signal });
  if (!res.ok) {
    const detail = await res.text().catch(() => "");
    throw new Error(`${res.status} ${res.statusText} ${detail.slice(0, 200)}`.trim());
  }
  return res.json() as Promise<T>;
}

const q = (refresh: boolean) => (refresh ? "?refresh=true" : "");
export const fetchZones = (refresh = false) =>
  getJson<ZoneCollection>(`/api/zones${q(refresh)}`);
export const fetchPolicies = (refresh = false) =>
  getJson<Record<string, Policy>>(`/api/policies${q(refresh)}`);
export const fetchJobs = () => getJson<SignReaderJob[]>("/api/sign-reader-jobs");
export const fetchConfig = () =>
  getJson<{ api_db_schema: string; staging_db_schema: string; sign_reader_job_ids: string[]; mapbox_token: string | null }>(
    "/api/config",
  );

export function fetchAssets(
  bbox: [number, number, number, number],
  jobId: string,
  signal: AbortSignal,
) {
  const q = new URLSearchParams({ bbox: bbox.join(",") });
  if (jobId) q.set("job_ids", jobId);
  return getJson<AssetCollection>(`/api/assets?${q}`, signal);
}

export async function fetchImageUrls(imageIds: string[]): Promise<Record<string, ImageResult>> {
  if (imageIds.length === 0) return {};
  const res = await fetch("/api/images/urls", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ image_ids: imageIds.slice(0, 50) }),
  });
  if (!res.ok) throw new Error(`Image URL request failed (${res.status})`);
  return res.json();
}
