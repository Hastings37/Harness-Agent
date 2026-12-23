export type Project = {
  id: string;
  name: string;
  path: string;
  description: string;
};
export type Session = {
  id: string;
  project_id: string;
  title: string;
  workspace: string | null;
  branch: string | null;
  base_commit: string | null;
};
export type Run = {
  id: string;
  session_id: string;
  prompt: string;
  goal: string;
  mode: string;
  status: string;
  summary: string;
  error: string;
  diff: string;
  files: string[];
  cancel_requested: boolean;
  created_at: number;
  started_at: number | null;
  finished_at: number | null;
  usage: { input_tokens?: number; output_tokens?: number; calls?: number };
};
export type Event = {
  id: number;
  name: string;
  data: Record<string, unknown>;
  created_at: number;
};
export type Approval = {
  id: string;
  tool: string;
  arguments: Record<string, unknown>;
  reason: string;
  status: string;
  expires_at: number;
};
export type Settings = {
  model: string;
  demo: boolean;
  model_configured: boolean;
  repo_roots: string[];
  concurrency: number;
  token_budget: number;
  run_timeout: number;
  version: string;
};
export const active = (status?: string) =>
  ["queued", "running", "waiting_approval"].includes(status || "");
export const stateNames: Record<string, string> = {
  queued: "排队中",
  running: "执行中",
  waiting_approval: "等待审批",
  succeeded: "已完成",
  failed: "执行失败",
  cancelled: "已取消",
  interrupted: "执行中断",
  incomplete: "尚未完成",
};

export async function api<T>(
  path: string,
  token: string,
  options: RequestInit = {},
): Promise<T> {
  const response = await fetch(`/api${path}`, {
    ...options,
    headers: {
      "Content-Type": "application/json",
      Authorization: `Bearer ${token}`,
      ...options.headers,
    },
  });
  if (!response.ok) {
    const error = await response
      .json()
      .catch(() => ({ detail: "请求失败，请检查服务状态" }));
    throw new Error(
      typeof error.detail === "string"
        ? error.detail
        : "输入内容无效，请检查后重试",
    );
  }
  return response.status === 204 ? (undefined as T) : response.json();
}

export async function stream(
  runId: string,
  token: string,
  signal: AbortSignal,
  onEvent: (event: Event) => void,
  onDone: () => void,
) {
  let cursor = 0;
  while (!signal.aborted) {
    try {
      const response = await fetch(
        `/api/runs/${runId}/stream?after=${cursor}`,
        { headers: { Authorization: `Bearer ${token}` }, signal },
      );
      if (!response.ok || !response.body) throw new Error("进度连接失败");
      const reader = response.body.getReader();
      const decoder = new TextDecoder();
      let buffer = "";
      while (!signal.aborted) {
        const { value, done } = await reader.read();
        if (done) break;
        buffer += decoder.decode(value, { stream: true });
        let index: number;
        while ((index = buffer.indexOf("\n\n")) !== -1) {
          const packet = buffer.slice(0, index);
          buffer = buffer.slice(index + 2);
          const data = packet
            .split("\n")
            .find((line) => line.startsWith("data: "));
          if (packet.includes("event: done")) {
            onDone();
            return;
          }
          if (data) {
            const event = JSON.parse(data.slice(6)) as Event;
            if (event.id > cursor) {
              cursor = event.id;
              onEvent(event);
            }
          }
        }
      }
    } catch (error) {
      if (signal.aborted) return;
    }
    await new Promise((resolve) => setTimeout(resolve, 1500));
  }
}
