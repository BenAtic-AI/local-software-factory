import type {
  ActionPayload,
  Bootstrap,
  NewProject,
  Project,
  ProjectResponse,
  Publication,
  RepairPayload,
  RunLocation,
  RunResponse,
} from "./types";

export class ApiError extends Error {
  constructor(message: string, readonly status: number) {
    super(message);
    this.name = "ApiError";
  }
}

export function errorMessage(error: unknown): string {
  if (error instanceof Error && error.message) return error.message;
  return "The request could not finish. Please try again.";
}

function detailMessage(value: unknown): string | undefined {
  if (value !== null && typeof value === "object" && "detail" in value) {
    const detail = (value as { detail: unknown }).detail;
    if (typeof detail === "string") return detail;
  }
  return undefined;
}

async function request<T>(path: string, options: { signal?: AbortSignal; body?: object } = {}): Promise<T> {
  let response: Response;
  try {
    response = await fetch(path, {
      method: options.body === undefined ? "GET" : "POST",
      credentials: "same-origin",
      cache: "no-store",
      headers: {
        Accept: "application/json",
        ...(options.body === undefined ? {} : { "Content-Type": "application/json" }),
      },
      body: options.body === undefined ? undefined : JSON.stringify(options.body),
      signal: options.signal,
    });
  } catch (error) {
    if (options.signal?.aborted) throw error;
    throw new ApiError("Cannot reach your local factory. Check that Docker is running, then refresh this view.", 0);
  }

  const isJson = response.headers.get("content-type")?.includes("application/json");
  let data: unknown;
  if (isJson) {
    try {
      data = await response.json();
    } catch {
      throw new ApiError("The server returned an unreadable response. Refresh this view to try again.", response.status);
    }
  }
  if (!response.ok) {
    const fallback = response.status === 401
      ? "Sign in as factory with your local interface password, then reload this page."
      : `The request could not finish (HTTP ${response.status}). Refresh this view before trying again.`;
    throw new ApiError(detailMessage(data) || fallback, response.status);
  }
  if (!isJson) throw new ApiError("The server returned an unexpected response. Refresh this view to try again.", response.status);
  return data as T;
}

const projectPath = (slug: string) => `/api/projects/${encodeURIComponent(slug)}`;
const runPath = (slug: string, runId: string) => `${projectPath(slug)}/runs/${encodeURIComponent(runId)}`;

export const api = {
  bootstrap: (signal?: AbortSignal) => request<Bootstrap>("/api/bootstrap", { signal }),
  projects: (signal?: AbortSignal) => request<{ projects: Project[] }>("/api/projects", { signal }),
  project: (slug: string, signal?: AbortSignal) => request<ProjectResponse>(projectPath(slug), { signal }),
  createProject: (body: NewProject) => request<{ project: Project; url: string }>("/api/projects", { body }),
  createDemo: () => request<RunLocation>("/api/demo", { body: {} }),
  startRun: (slug: string, task: string) => request<RunLocation>(`${projectPath(slug)}/runs`, { body: { task } }),
  run: (slug: string, runId: string, signal?: AbortSignal) => request<RunResponse>(runPath(slug, runId), { signal }),
  runAction: (slug: string, runId: string, body: ActionPayload) => request<RunLocation>(`${runPath(slug, runId)}/actions`, { body }),
  repairRun: (slug: string, runId: string, body: RepairPayload) => request<RunLocation>(`${runPath(slug, runId)}/repair`, { body }),
  preparePublication: (slug: string, runId: string) => request<{ publication: Publication }>(`${runPath(slug, runId)}/publication/prepare`, { body: {} }),
  publishRun: (slug: string, runId: string, authorizationId: string) => request<{ publication: Publication }>(`${runPath(slug, runId)}/publication/publish`, { body: { authorization_id: authorizationId } }),
  refreshPublication: (slug: string, runId: string) => request<{ publication: Publication }>(`${runPath(slug, runId)}/publication/refresh`, { body: {} }),
};
