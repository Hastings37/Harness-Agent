import React, { useEffect, useRef, useState } from "react";
import { createRoot } from "react-dom/client";
import {
  Activity,
  ArrowUp,
  BookOpen,
  Check,
  CheckCheck,
  ChevronDown,
  ChevronRight,
  Clock3,
  Code2,
  Copy,
  Download,
  FileCode2,
  FileDiff,
  FolderGit2,
  GitBranch,
  Layers3,
  LoaderCircle,
  LockKeyhole,
  MessageSquare,
  MoreHorizontal,
  PanelRightClose,
  Play,
  Plus,
  Search,
  Settings2,
  ShieldCheck,
  Square,
  Terminal,
  Trash2,
  Unplug,
  X,
  Zap,
} from "lucide-react";
import Markdown from "react-markdown";
import remarkGfm from "remark-gfm";
import {
  active,
  api,
  stateNames,
  stream,
  type Approval,
  type Event,
  type Project,
  type Run,
  type Session,
  type Settings,
} from "./api";
import "./style.css";

const formatTime = (time: number) =>
  new Date(time * 1000).toLocaleTimeString("zh-CN", {
    hour: "2-digit",
    minute: "2-digit",
    second: "2-digit",
  });
const modeNames: Record<string, string> = {
  read: "只读分析",
  code: "编程任务",
  review: "审查变更",
};
const eventNames: Record<string, string> = {
  intent_routed: "意图识别",
  intent_resolved: "执行策略",
  team_phase: "团队协作",
  parallel_applied: "并行补丁已应用",
  memory_layers: "记忆分层统计",
  team_evidence: "共享调查依据",
  checkpoint: "执行前检查点",
  verification_rejected: "未通过测试验收",
  checkpoint_forked: "从检查点恢复",
  memory_updated: "长期记忆更新",
  adaptive_plan: "调查计划",
  reflection: "复核未通过，重新规划",
  experience: "保存本次经验",
  experience_recalled: "检索项目经验",
  loop_blocked: "拦截无进展的重复调用",
  queued: "任务已加入队列",
  run_started: "开始执行",
  workspace_ready: "独立工作区已就绪",
  permission_decision: "权限检查",
  tool_started: "正在调用工具",
  tool_finished: "工具执行结果",
  model_response: "模型完成一轮处理",
  goal_decision: "检查完成条件",
  approval_requested: "需要你的审批",
  approval_decided: "审批已处理",
  run_finished: "执行结束",
  cancel_requested: "已发送取消请求",
  interrupted: "执行进程中断",
  workflow_started: "启动并行审查",
  workflow_step_started: "审查分支启动",
  workflow_step_completed: "审查分支完成",
  workflow_completed: "审查汇总完成",
};

function answerText(run: Run, liveText: string) {
  if (run.mode !== "review" || !run.summary) return run.summary || liveText;
  try {
    const value = JSON.parse(run.summary);
    return `${value.summary || ""}\n\n### 需要处理的问题\n\n${value.blocking?.length ? value.blocking.map((item: string) => `- ${item}`).join("\n") : "未发现阻断问题。"}\n\n### 改进建议\n\n${value.recommendations?.length ? value.recommendations.map((item: string) => `- ${item}`).join("\n") : "暂无额外建议。"}`;
  } catch {
    return run.summary;
  }
}

const sources: Record<string, string> = {
  rules: "规则匹配",
  embedding: "本地向量",
  context: "上下文指代",
  fallback: "保守判断",
  llm: "模型复核",
};
type Intent = {
  mode: string;
  intent: string;
  reason: string;
  source: string;
  sequence: string[];
  refine: boolean;
  delegate: boolean;
};

const teamRoles: Record<string, string> = {
  writer_1: "并行编辑一",
  writer_2: "并行编辑二",
  planner: "规划",
  reflector: "反思",
  explorer: "代码调查",
  tester: "测试分析",
  lead: "主执行者",
  verifier: "独立复核",
};
const phaseLabels: Record<string, string> = {
  running: "进行中",
  done: "已完成",
  pass: "已核对",
  needs_review: "待确认",
  failed: "失败",
  cancelled: "已取消",
  pending: "等待中",
  skipped: "未执行",
  stopped: "已停止",
};
function TeamProgress({
  events,
  running,
}: {
  events: Event[];
  running: boolean;
}) {
  const phases = events.filter((e) => e.name === "team_phase");
  if (
    !phases.length &&
    !events.some(
      (e) => e.name === "intent_resolved" && e.data.team_active === true,
    )
  )
    return null;
  return (
    <section className="team-progress" aria-label="团队进度">
      {Object.entries(teamRoles)
        .filter(([role]) =>
          ["explorer", "tester", "lead", "verifier"].includes(role),
        )
        .map(([role, name]) => {
          const latest = phases
            .filter((e) => e.data.role === role)
            .at(-1)?.data;
          let status = String(latest?.status || "pending");
          if (!running && status === "pending") status = "skipped";
          if (!running && status === "running") status = "stopped";
          const files = Array.isArray(latest?.files)
            ? latest.files.map(String)
            : [];
          return (
            <div key={role} data-phase={status}>
              <strong>{name}</strong>
              <span>{phaseLabels[status]}</span>
              {files.length > 0 && (
                <small title={files.join("\n")}>
                  {files[0]}
                  {files.length > 1 && " +" + (files.length - 1)}
                </small>
              )}
            </div>
          );
        })}
    </section>
  );
}

type Guide = {
  name: string;
  status: string;
  description: string;
  body: string;
  count: number;
  evidence: string[];
};
function ProjectGuides({
  id,
  token,
  version,
}: {
  id: string;
  token: string;
  version: string;
}) {
  const [items, setItems] = useState<Guide[]>([]);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const path = "/projects/" + id + "/skills";
  useEffect(() => {
    let ignore = false;
    api<Guide[]>(path, token)
      .then((result) => {
        if (!ignore) setItems(result);
      })
      .catch((e) => {
        if (!ignore) setError(e.message);
      });
    return () => {
      ignore = true;
    };
  }, [path, token, version]);
  async function decide(name: string, status: string) {
    setBusy(true);
    setError("");
    try {
      const updated = await api<Guide>(path + "/" + name, token, {
        method: "POST",
        body: JSON.stringify({ status }),
      });
      setItems((list) => list.map((g) => (g.name === name ? updated : g)));
    } catch (e) {
      setError((e as Error).message);
    } finally {
      setBusy(false);
    }
  }
  const labels: Record<string, string> = {
    approved: "已启用",
    pending: "待审核",
    rejected: "已拒绝",
    revoked: "已撤销",
  };
  return (
    <details className="project-guides">
      <summary>
        项目技能 · {items.length} 条{" "}
        {items.some((g) => g.status === "pending") && " · 有待审核流程"}
      </summary>
      {error && <p role="alert">{error}</p>}
      {!items.length && (
        <p>
          在两个不同会话中完成同类改码、测试和独立复核后，符合条件的流程会出现在这里。
        </p>
      )}
      {items.map((g) => (
        <article key={g.name}>
          <strong>
            {labels[g.status]} · {g.description}
          </strong>
          <p>{g.body}</p>
          <p>
            来自 {g.count} 个会话 · 运行记录{" "}
            {g.evidence.map((id) => id.slice(0, 8)).join(" / ")}
          </p>
          <button
            disabled={busy}
            onClick={() =>
              void decide(
                g.name,
                g.status === "approved" ? "revoked" : "approved",
              )
            }
          >
            {g.status === "approved" ? "撤销技能" : "批准启用"}
          </button>
          {g.status === "pending" && (
            <button
              disabled={busy}
              onClick={() => void decide(g.name, "rejected")}
            >
              拒绝
            </button>
          )}
        </article>
      ))}
    </details>
  );
}
function RunProfile({ events }: { events: Event[] }) {
  const layers = events.find((e) => e.name === "memory_layers")?.data;
  const calls = events.filter((e) => e.name === "usage");
  if (!calls.length) return null;
  const groups = new Map<string, { calls: number; tokens: number }>();
  for (const { data } of calls) {
    const label =
      (teamRoles[String(data.role)] || "运行时") + " · " + String(data.model);
    const group = groups.get(label) || { calls: 0, tokens: 0 };
    group.calls++;
    group.tokens +=
      Number(data.call_input || 0) + Number(data.call_output || 0);
    groups.set(label, group);
  }
  const showTokens = calls.every((e) => e.data.call_input !== undefined);
  return (
    <details className="evidence" aria-label="模型与记忆">
      <summary>
        模型调用 · {calls.length} 次{" "}
        {layers && (layers.scope === "session" ? " · 仅本会话" : " · 四层记忆")}
      </summary>
      {layers && (
        <div className="memory-stats">
          {[
            ["工作消息", "working"],
            ["历史任务", "episodes"],
            ["事实召回峰值", "facts"],
            ["可用流程", "procedures"],
          ].map(([label, key]) => (
            <span key={key}>
              {label}
              <b>{String(layers[key])}</b>
            </span>
          ))}
        </div>
      )}
      {Array.from(groups, ([key, v]) => (
        <div className="usage-row" key={key}>
          <span>{key}</span>
          <span>
            {v.calls} 次{" "}
            {showTokens && " · " + v.tokens.toLocaleString() + " tokens"}
          </span>
        </div>
      ))}
    </details>
  );
}
function Evidence({ events }: { events: Event[] }) {
  const cards = events.filter((e) => e.name === "team_evidence");
  if (!cards.length) return null;
  const learned = events.find((e) => e.name === "memory_updated");
  const history = events.find((e) => e.name === "experience_recalled")?.data;
  const counts = (history?.outcomes || {}) as Record<string, number>;
  return (
    <details className="evidence" aria-label="共享调查依据">
      <summary>共享调查依据 · {cards.length} 条</summary>
      <p>
        参考同类执行 {Object.values(counts).reduce((n, x) => n + x, 0)} 次
        {learned && " · 新增长期记忆 " + String(learned.data.added) + " 条"}
      </p>
      {cards.map(({ id, data }) => {
        const needs = Array.isArray(data.needs) ? data.needs : [];
        const dependencies = cards.filter(
          (c) =>
            c.data.revision === data.revision && needs.includes(c.data.focus),
        );
        return (
          <article key={id}>
            <strong>
              第 {Number(data.revision) + 1} 轮 · {String(data.title)}
            </strong>
            {dependencies.length > 0 && (
              <small>
                依赖 {dependencies.map((c) => String(c.data.title)).join("、")}
              </small>
            )}
            <code>
              {Array.isArray(data.files) ? data.files.join(" · ") : ""}
            </code>
          </article>
        );
      })}
    </details>
  );
}
function PlanView({ events }: { events: Event[] }) {
  const plans = events.filter((e) => e.name === "adaptive_plan");
  if (!plans.length) return null;
  const recall = events.find((e) => e.name === "experience_recalled")?.data;
  return (
    <section aria-label="动态计划" className="plan-view">
      {plans.map((e) => {
        const layers = e.data.layers as { title: string; role: string }[][];
        return (
          <div key={e.id}>
            <strong>
              {e.data.revision ? "重新规划" : "初始计划"} ·{" "}
              {String(e.data.cause)}
              {e.data.origin === "fallback" && " · 本地降级"}
            </strong>
            {layers.map((stage, i) => (
              <div className="plan-stage" key={i}>
                <b>{i + 1}</b>
                <div>
                  {stage.map((job) => (
                    <div key={job.title}>
                      {teamRoles[job.role]} · {job.title}
                    </div>
                  ))}
                </div>
              </div>
            ))}
          </div>
        );
      })}
      {Array.isArray(recall?.skills) && recall.skills.length > 0 && (
        <small>可复用技能 · {recall.skills.join(" / ")}</small>
      )}
    </section>
  );
}
function IntentPreview({
  prompt,
  goal,
  token,
  team,
  adaptive,
}: {
  team: boolean;
  adaptive: boolean;
  prompt: string;
  goal: string;
  token: string;
}) {
  const [preview, setPreview] = useState<Intent | null>(null);
  const [failed, setFailed] = useState(false);

  useEffect(() => {
    setPreview(null);
    setFailed(false);
    if (!prompt) return;
    const controller = new AbortController();
    const timer = window.setTimeout(async () => {
      try {
        const result = await api<Intent>("/intent/preview", token, {
          method: "POST",
          body: JSON.stringify({ prompt, goal, mode: "auto" }),
          signal: controller.signal,
        });
        if (!controller.signal.aborted) setPreview(result);
      } catch {
        if (!controller.signal.aborted) setFailed(true);
      }
    }, 300);
    return () => {
      window.clearTimeout(timer);
      controller.abort();
    };
  }, [prompt, goal, token]);

  if (!prompt) return null;
  return (
    <div className="intent-preview" data-mode={preview?.mode} role="status">
      {preview ? (
        <>
          <strong>{modeNames[preview.mode]}</strong>
          <span>
            {sources[preview.source]} · {preview.reason}
            {preview.refine &&
              !preview.reason.includes("复核") &&
              " · 提交后复核"}
            {!team && preview.delegate && " · 可委派子任务"}
            {team && (
              <small>
                {preview.mode === "review"
                  ? "沿用并行审查流程"
                  : preview.intent === "mixed"
                    ? "请分开提交审查和改动"
                    : preview.refine
                      ? "复核意图后决定是否启动团队"
                      : adaptive
                        ? "动态调查 → 执行与复核 · 最多重新规划一次"
                        : "双路调查 → 主执行 → 独立复核 · 额外模型用量"}
              </small>
            )}
            {preview.sequence.length > 1 && (
              <small>{preview.sequence.join(" → ")}</small>
            )}
          </span>
        </>
      ) : failed ? (
        "无法预览，请检查输入或手动选择模式"
      ) : (
        "识别任务意图…"
      )}
    </div>
  );
}

function App() {
  const [token, setToken] = useState(
    sessionStorage.getItem("harness-token") || "",
  );
  const [authenticated, setAuthenticated] = useState(false);
  const [loginAttempt, setLoginAttempt] = useState(0);
  const [settings, setSettings] = useState<Settings | null>(null);
  const [health, setHealth] = useState({ database: "", redis: "", workers: 0 });
  const [projects, setProjects] = useState<Project[]>([]);
  const [projectId, setProjectId] = useState(
    localStorage.getItem("harness-project") || "",
  );
  const [sessions, setSessions] = useState<Session[]>([]);
  const [sessionId, setSessionId] = useState("");
  const [runs, setRuns] = useState<Run[]>([]);
  const [runId, setRunId] = useState("");
  const [events, setEvents] = useState<Event[]>([]);
  const [approvals, setApprovals] = useState<Approval[]>([]);
  const [prompt, setPrompt] = useState("");
  const [goal, setGoal] = useState("");
  const [mode, setMode] = useState("auto");
  const [filesToEdit, setFilesToEdit] = useState(["", ""]);
  const [parallel, setParallel] = useState(false);
  const [sessionOnly, setSessionOnly] = useState(false);
  useEffect(() => {
    setFilesToEdit(["", ""]);
    setParallel(false);
  }, [projectId, sessionId, mode]);
  const [tab, setTab] = useState("activity");
  const [files, setFiles] = useState<string[]>([]);
  const [file, setFile] = useState<{ path: string; content: string } | null>(
    null,
  );
  const [fileSearch, setFileSearch] = useState("");
  const [modal, setModal] = useState<"project" | "settings" | null>(null);
  const [projectForm, setProjectForm] = useState({
    name: "",
    path: "",
    description: "",
  });
  const [editId, setEditId] = useState("");
  const [error, setError] = useState("");
  const [busy, setBusy] = useState(false);
  const [stats, setStats] = useState({ total_runs: 0, tokens: 0 });
  const [repoSummary, setRepoSummary] = useState({
    branch: "",
    head: "",
    status: "",
  });
  const [showInspector, setShowInspector] = useState(
    () => window.innerWidth >= 1100,
  );
  const timeline = useRef<HTMLDivElement>(null);
  const latest = useRef({ projectId, sessionId, runId });
  latest.current = { projectId, sessionId, runId };
  const project = projects.find((item) => item.id === projectId);
  const session = sessions.find((item) => item.id === sessionId);
  const run = runs.find((item) => item.id === runId);
  const currentActive = runs.find((item) => active(item.status));

  async function perform(action: () => Promise<void>) {
    setError("");
    setBusy(true);
    try {
      await action();
    } catch (error) {
      setError((error as Error).message);
    } finally {
      setBusy(false);
    }
  }

  async function refreshProjects() {
    const data = await api<Project[]>("/projects", token);
    setProjects(data);
    if (!data.some((item) => item.id === projectId))
      setProjectId(data[0]?.id || "");
  }
  async function refreshRuns(id = sessionId) {
    if (!id) return;
    const requestedProject = projectId;
    const data = await api<Run[]>(`/sessions/${id}/runs`, token);
    if (latest.current.sessionId !== id) return;
    setRuns(data);
    if (!latest.current.runId) setRunId(data[0]?.id || "");
    setStats(await api("/stats", token));
    const values = await api<Session[]>(
      `/projects/${requestedProject}/sessions`,
      token,
    );
    if (latest.current.projectId === requestedProject) setSessions(values);
  }
  async function refreshApprovals() {
    if (!runId) return;
    const values = await api<Approval[]>(`/runs/${runId}/approvals`, token);
    if (latest.current.runId === runId) setApprovals(values);
  }

  useEffect(() => {
    if (!token) return;
    let cancelled = false;
    api<Settings>("/settings", token)
      .then(async (value) => {
        if (cancelled) return;
        setSettings(value);
        setAuthenticated(true);
        sessionStorage.setItem("harness-token", token);
        await refreshProjects();
        setStats(await api("/stats", token));
      })
      .catch((error) => {
        if (!cancelled) {
          setAuthenticated(false);
          setError(error.message);
        }
      });
    return () => {
      cancelled = true;
    };
  }, [token, loginAttempt]);

  useEffect(() => {
    if (!authenticated) return;
    const refresh = () =>
      api<typeof health>("/health", token)
        .then(setHealth)
        .catch(() => setHealth({ database: "", redis: "", workers: 0 }));
    void refresh();
    const timer = setInterval(refresh, 5000);
    return () => clearInterval(timer);
  }, [authenticated, token]);

  useEffect(() => {
    setSessionId("");
    setSessions([]);
    setRuns([]);
    setRunId("");
    if (!projectId || !authenticated) return;
    localStorage.setItem("harness-project", projectId);
    let cancelled = false;
    api<Session[]>(`/projects/${projectId}/sessions`, token)
      .then((data) => {
        if (!cancelled) {
          setSessions(data);
          setSessionId(data[0]?.id || "");
        }
      })
      .catch((error) => setError(error.message));
    api<typeof repoSummary>(`/projects/${projectId}/summary`, token)
      .then((value) => {
        if (!cancelled) setRepoSummary(value);
      })
      .catch((error) => setError(error.message));
    return () => {
      cancelled = true;
    };
  }, [projectId, authenticated]);

  useEffect(() => {
    setRuns([]);
    setRunId("");
    setFile(null);
    setFiles([]);
    if (!sessionId) return;
    let cancelled = false;
    api<Run[]>(`/sessions/${sessionId}/runs`, token)
      .then((data) => {
        if (!cancelled) {
          setRuns(data);
          setRunId(data[0]?.id || "");
        }
      })
      .catch((error) => setError(error.message));
    api<string[]>(`/sessions/${sessionId}/files`, token)
      .then((value) => {
        if (!cancelled) setFiles(value);
      })
      .catch((error) => setError(error.message));
    return () => {
      cancelled = true;
    };
  }, [sessionId]);

  useEffect(() => {
    setEvents([]);
    setApprovals([]);
    if (!runId) return;
    const controller = new AbortController();
    void refreshApprovals().catch((error) => setError(error.message));
    void stream(
      runId,
      token,
      controller.signal,
      (event) => {
        if (latest.current.runId !== runId) return;
        setEvents((previous) =>
          previous.some((item) => item.id === event.id)
            ? previous
            : [...previous, event],
        );
        if (
          [
            "approval_requested",
            "approval_decided",
            "run_started",
            "run_finished",
          ].includes(event.name)
        ) {
          void refreshRuns().catch((error) => setError(error.message));
          void refreshApprovals();
        }
      },
      () => {
        void refreshRuns();
        void refreshApprovals();
        if (sessionId)
          void api<string[]>(`/sessions/${sessionId}/files`, token).then(
            (values) => {
              if (latest.current.sessionId === sessionId) setFiles(values);
            },
          );
      },
    );
    const timer = setInterval(() => {
      void refreshRuns().catch(() => {});
      void refreshApprovals().catch(() => {});
    }, 2500);
    return () => {
      controller.abort();
      clearInterval(timer);
    };
  }, [runId]);

  useEffect(() => {
    timeline.current?.scrollTo({
      top: timeline.current.scrollHeight,
      behavior: "smooth",
    });
  }, [events.length]);

  async function newSession() {
    if (!projectId) {
      setModal("project");
      return;
    }
    const data = await api<Session>(`/projects/${projectId}/sessions`, token, {
      method: "POST",
      body: JSON.stringify({ title: "新的编程会话" }),
    });
    setSessions((previous) => [data, ...previous]);
    setSessionId(data.id);
    setPrompt("");
    setGoal("");
  }

  async function submit() {
    if (!prompt.trim() || !projectId) return;
    let id = sessionId;
    if (!id) {
      const value = await api<Session>(
        `/projects/${projectId}/sessions`,
        token,
        {
          method: "POST",
          body: JSON.stringify({ title: prompt.slice(0, 35) }),
        },
      );
      setSessions((previous) => [value, ...previous]);
      setSessionId(value.id);
      id = value.id;
    }
    const value = await api<Run>(`/sessions/${id}/runs`, token, {
      method: "POST",
      headers: { "Idempotency-Key": crypto.randomUUID() },
      body: JSON.stringify({
        prompt: prompt.trim(),
        goal: goal.trim(),
        mode,
        ...(mode === "adaptive"
          ? {
              memory_scope: sessionOnly ? "session" : "project",
              parallel_files: parallel ? filesToEdit.map((s) => s.trim()) : [],
            }
          : {}),
      }),
    });
    setRuns((previous) => [value, ...previous]);
    setRunId(value.id);
    setPrompt("");
    setGoal("");
    setTab("activity");
  }

  async function saveProject() {
    const path = editId ? `/projects/${editId}` : "/projects";
    const value = await api<Project>(path, token, {
      method: editId ? "PATCH" : "POST",
      body: JSON.stringify(projectForm),
    });
    setModal(null);
    await refreshProjects();
    setProjectId(value.id);
    setProjectForm({ name: "", path: "", description: "" });
    setEditId("");
  }

  async function download() {
    if (!run) return;
    const response = await fetch(`/api/runs/${run.id}/patch`, {
      headers: { Authorization: `Bearer ${token}` },
    });
    if (!response.ok) throw new Error("下载失败");
    const url = URL.createObjectURL(await response.blob());
    const anchor = document.createElement("a");
    anchor.href = url;
    anchor.download = `${run.id.slice(0, 8)}.patch`;
    anchor.click();
    URL.revokeObjectURL(url);
  }

  const liveText = events
    .filter((item) => item.name === "text_delta")
    .map((item) => String(item.data.text || ""))
    .join("");
  const visibleEvents = events.filter(
    (item) => !["text_delta", "usage", "model_response"].includes(item.name),
  );
  const pendingApprovals = approvals.filter(
    (item) => item.status === "pending",
  );

  if (!authenticated)
    return (
      <Login
        token={token}
        error={error}
        onSubmit={(value) => {
          setError("");
          setToken(value);
          setLoginAttempt((previous) => previous + 1);
        }}
      />
    );

  return (
    <div className="app-shell">
      <aside className="sidebar">
        <a className="brand" href="/" aria-label="Harness 工作台首页">
          <span className="brand-mark">
            <Layers3 size={23} />
          </span>
          <span>
            harness<span className="brand-sub">编程工作台</span>
          </span>
          <span className="version">BETA</span>
        </a>
        <button
          className="new-session"
          disabled={busy}
          onClick={() => void perform(newSession)}
        >
          <Plus size={18} /> 新建会话 <kbd>＋</kbd>
        </button>
        <div className="sidebar-label">
          工作空间{" "}
          <button
            aria-label="添加仓库"
            onClick={() => {
              setEditId("");
              setProjectForm({ name: "", path: "", description: "" });
              setModal("project");
            }}
          >
            <Plus size={16} />
          </button>
        </div>
        <div className="project-list">
          {projects.map((item) => (
            <button
              key={item.id}
              className={`project-item ${item.id === projectId ? "selected" : ""}`}
              onClick={() => setProjectId(item.id)}
            >
              <FolderGit2 size={18} />
              <span>{item.name}</span>
              <ChevronRight size={14} />
            </button>
          ))}
        </div>
        <div className="sidebar-label">
          最近会话 <span>{sessions.length.toString().padStart(2, "0")}</span>
        </div>
        <nav className="session-list">
          {sessions.map((item) => (
            <button
              key={item.id}
              className={item.id === sessionId ? "selected" : ""}
              onClick={() => setSessionId(item.id)}
            >
              <MessageSquare size={15} />
              <span>{item.title}</span>
            </button>
          ))}
          {!sessions.length && (
            <p className="muted sidebar-empty">从一个问题开始探索仓库</p>
          )}
        </nav>
        <div className="sidebar-bottom">
          <div className="worker-line">
            <span className={`status-dot ${health.workers ? "online" : ""}`} />
            <span>
              {health.workers
                ? `${health.workers} 个执行器在线`
                : "等待执行器连接"}
            </span>
          </div>
          <button onClick={() => setModal("settings")}>
            <Settings2 size={17} /> 设置与服务状态
          </button>
          <div className="owner">
            <span className="avatar">我</span>
            <div>
              个人工作空间<small>Local workspace</small>
            </div>
            <LockKeyhole size={15} />
          </div>
        </div>
      </aside>
      <div className="workspace">
        <header className="topbar">
          <div className="breadcrumb">
            <FolderGit2 size={17} />
            <span>{project?.name || "工作空间"}</span>
            <ChevronRight size={14} />
            <strong>{session?.title || "概览"}</strong>
          </div>
          <div className="header-actions">
            {settings?.demo && <span className="demo-badge">离线演示</span>}
            <span className="model-chip">
              <Zap size={13} />
              {settings?.model}
            </span>
            <button
              className="icon-button inspector-toggle"
              aria-label="切换检查面板"
              onClick={() => setShowInspector(!showInspector)}
            >
              <PanelRightClose size={18} />
            </button>
          </div>
        </header>
        {error && (
          <div className="toast" role="alert">
            <span>{error}</span>
            <button aria-label="关闭提示" onClick={() => setError("")}>
              <X size={16} />
            </button>
          </div>
        )}
        {settings?.demo && (
          <div className="demo-notice">
            <Zap size={14} />
            正在使用固定模型响应体验真实工作流。配置 DeepSeek
            密钥并关闭演示模式后，即可执行你的任务。
          </div>
        )}
        <div className="workspace-body">
          <main className="main-panel">
            <div className="project-heading">
              <div className="eyebrow">YOUR CODING WORKSPACE</div>
              <div className="heading-row">
                <h1>{project?.name || "让想法，成为经过验证的代码。"}</h1>
                {project && (
                  <button
                    className="icon-button"
                    aria-label="编辑项目"
                    onClick={() => {
                      setEditId(project.id);
                      setProjectForm(project);
                      setModal("project");
                    }}
                  >
                    <MoreHorizontal size={20} />
                  </button>
                )}
              </div>
              <p>
                {project?.description ||
                  "接入代码仓库，在独立工作区中阅读、构建和验证。"}
              </p>
              {project && (
                <div className="repo-meta">
                  <span>
                    <GitBranch size={14} />
                    {repoSummary.branch || "—"}
                  </span>
                  <code>{repoSummary.head}</code>
                  <span>
                    <ShieldCheck size={14} />
                    独立 Worktree
                  </span>
                </div>
              )}
            </div>
            {project && (
              <ProjectGuides
                key={project.id}
                id={project.id}
                token={token}
                version={(run?.id || "") + (run?.status || "")}
              />
            )}
            {run ? (
              <div className="conversation">
                <div className="run-switch">
                  <span className={`run-status ${run.status}`}>
                    <span className="status-dot" />
                    {stateNames[run.status]}
                  </span>
                  <select
                    aria-label="执行历史"
                    value={runId}
                    onChange={(event) => setRunId(event.target.value)}
                  >
                    {runs.map((item) => (
                      <option key={item.id} value={item.id}>
                        {formatTime(item.created_at)} ·{" "}
                        {item.prompt.slice(0, 25)}
                      </option>
                    ))}
                  </select>
                </div>
                <div className="user-message">
                  <span className="message-label">
                    <span className="avatar small">我</span>任务要求
                    <time>{formatTime(run.created_at)}</time>
                  </span>
                  <p>{run.prompt}</p>
                  {run.goal && (
                    <div className="goal">
                      <CheckCheck size={16} />
                      <span>完成条件：{run.goal}</span>
                    </div>
                  )}
                </div>
                <div className="assistant-message">
                  <span className="message-label">
                    <span className="assistant-avatar">
                      <Layers3 size={16} />
                    </span>
                    Harness{" "}
                    <span className="message-model">{modeNames[run.mode]}</span>
                  </span>
                  <PlanView events={events} />
                  <Evidence events={events} />
                  <RunProfile events={events} />
                  <TeamProgress events={events} running={active(run.status)} />
                  {run.summary || liveText ? (
                    <div className="markdown">
                      <Markdown remarkPlugins={[remarkGfm]}>
                        {answerText(run, liveText)}
                      </Markdown>
                    </div>
                  ) : active(run.status) ? (
                    <div className="working">
                      <LoaderCircle size={17} className="spin" />
                      <span>
                        {run.status === "waiting_approval"
                          ? "等待你检查并批准操作…"
                          : run.status === "queued"
                            ? "任务已保存，等待执行器认领…"
                            : "正在分析仓库并执行任务…"}
                      </span>
                    </div>
                  ) : (
                    <p className="muted">
                      该次执行没有生成最终报告。请查看执行记录。
                    </p>
                  )}
                  {run.error && <div className="run-error">{run.error}</div>}
                  {!active(run.status) && (
                    <div className="result-footer">
                      <span>
                        <FileDiff size={14} />
                        {run.files.length} 个变更文件
                      </span>
                      <span>
                        <Zap size={14} />
                        {(
                          (run.usage.input_tokens || 0) +
                          (run.usage.output_tokens || 0)
                        ).toLocaleString()}{" "}
                        tokens
                      </span>
                      {[
                        "failed",
                        "interrupted",
                        "incomplete",
                        "cancelled",
                      ].includes(run.status) && (
                        <button
                          disabled={busy}
                          onClick={() =>
                            void perform(async () => {
                              const value = await api<Run>(
                                `/runs/${run.id}/resume`,
                                token,
                                { method: "POST" },
                              );
                              setRuns((previous) => [value, ...previous]);
                              setRunId(value.id);
                              setTab("activity");
                            })
                          }
                        >
                          检查现场并继续
                        </button>
                      )}
                      {events.some(
                        (e) => e.name === "checkpoint" && e.data.ready === true,
                      ) && (
                        <button
                          title="在新会话还原执行前的文件，不覆盖本会话。重复点击会打开已恢复的会话。"
                          disabled={busy}
                          onClick={() =>
                            void perform(async () => {
                              const session = await api<Session>(
                                "/runs/" + run.id + "/fork",
                                token,
                                { method: "POST" },
                              );
                              if (latest.current.projectId !== projectId)
                                return;
                              setSessions((old) => [
                                session,
                                ...old.filter((s) => s.id !== session.id),
                              ]);
                              setSessionId(session.id);
                              setTab("files");
                              setShowInspector(true);
                            })
                          }
                        >
                          从执行前恢复到独立会话
                        </button>
                      )}
                      {events.some(
                        (e) =>
                          e.name === "checkpoint" && e.data.ready === false,
                      ) && <small>执行前快照不可用</small>}
                      {run.diff && (
                        <button
                          onClick={() => {
                            setTab("diff");
                            setShowInspector(true);
                          }}
                        >
                          查看修改
                        </button>
                      )}
                    </div>
                  )}
                </div>
                {pendingApprovals.map((item) => (
                  <div
                    className="approval-card"
                    key={item.id}
                    data-approval-id={item.id}
                  >
                    <div className="approval-title">
                      <ShieldCheck size={18} />
                      <strong>请检查这项操作</strong>
                      <span>需要审批</span>
                    </div>
                    <p>{item.reason}</p>
                    <pre>
                      {String(
                        item.arguments.patch ||
                          item.arguments.command ||
                          JSON.stringify(item.arguments, null, 2),
                      )}
                    </pre>
                    <div className="approval-actions">
                      <small>批准仅对本次调用有效</small>
                      <button
                        disabled={busy}
                        className="button secondary"
                        onClick={() =>
                          void perform(async () => {
                            await api(`/approvals/${item.id}`, token, {
                              method: "POST",
                              body: '{"approved":false}',
                            });
                            await refreshApprovals();
                          })
                        }
                      >
                        拒绝
                      </button>
                      <button
                        disabled={busy}
                        className="button primary"
                        onClick={() =>
                          void perform(async () => {
                            await api(`/approvals/${item.id}`, token, {
                              method: "POST",
                              body: '{"approved":true}',
                            });
                            await refreshApprovals();
                          })
                        }
                      >
                        <Check size={15} />
                        批准执行
                      </button>
                    </div>
                  </div>
                ))}
              </div>
            ) : (
              <div className="welcome">
                <div className="welcome-icon">
                  <Code2 size={34} />
                </div>
                <h2>下一步，想完成什么？</h2>
                <p>
                  把探索、修改和验证交给 Agent，
                  <br />
                  每一步执行都有记录，关键操作由你决定。
                </p>
                <div className="starter-grid">
                  {[
                    {
                      icon: BookOpen,
                      title: "读懂这个仓库",
                      text: "梳理入口、模块关系与关键调用链",
                      mode: "read",
                      prompt:
                        "请梳理这个仓库的目录结构、程序入口和核心调用链，引用具体文件路径。",
                    },
                    {
                      icon: Code2,
                      title: "实现一个改动",
                      text: "在隔离工作区中修改并运行测试",
                      mode: "code",
                      prompt:
                        "先阅读仓库和测试，提出一个小范围、可验证的改进，再完成修改与测试。",
                    },
                    {
                      icon: ShieldCheck,
                      title: "审查当前变更",
                      text: "从正确性、安全与测试三个角度检查",
                      mode: "review",
                      prompt:
                        "请审查当前会话工作区的变更，重点检查正确性、安全边界和测试覆盖。",
                    },
                  ].map((item) => (
                    <button
                      className="starter-card"
                      key={item.mode}
                      onClick={() => {
                        setMode(item.mode);
                        setPrompt(item.prompt);
                      }}
                    >
                      <item.icon size={21} />
                      <strong>{item.title}</strong>
                      <span>{item.text}</span>
                    </button>
                  ))}
                </div>
                {!project && (
                  <button
                    className="button primary connect-button"
                    onClick={() => setModal("project")}
                  >
                    <Plus size={16} />
                    接入第一个仓库
                  </button>
                )}
              </div>
            )}
            <div className="composer-container">
              <div className="composer">
                <textarea
                  aria-label="任务描述"
                  placeholder={
                    project
                      ? "描述你的任务，或提出一个关于仓库的问题…"
                      : "先接入一个 Git 仓库，开始你的第一个任务"
                  }
                  value={prompt}
                  disabled={!project || busy}
                  onChange={(event) => setPrompt(event.target.value)}
                  onKeyDown={(event) => {
                    if (
                      (event.ctrlKey || event.metaKey) &&
                      event.key === "Enter"
                    ) {
                      event.preventDefault();
                      if (!busy && !currentActive) void perform(submit);
                    }
                  }}
                />
                {mode === "adaptive" && (
                  <div className="agent-options">
                    <label>
                      <input
                        type="checkbox"
                        checked={parallel}
                        onChange={(e) => setParallel(e.target.checked)}
                      />{" "}
                      双文件并行改码
                    </label>
                    <label title="保留当前会话与事件记录，跳过跨会话事实、历史经验和已学习技能的读写">
                      <input
                        type="checkbox"
                        checked={sessionOnly}
                        onChange={(e) => setSessionOnly(e.target.checked)}
                      />{" "}
                      仅用本会话记忆
                    </label>
                    {parallel && (
                      <div>
                        {filesToEdit.map((file, i) => (
                          <input
                            key={i}
                            type="text"
                            value={file}
                            aria-label={"编辑文件 " + (i + 1)}
                            placeholder={
                              i === 0 ? "calculator.py" : "test_calculator.py"
                            }
                            onChange={(e) =>
                              setFilesToEdit((prev) =>
                                prev.map((s, n) =>
                                  n === i ? e.target.value : s,
                                ),
                              )
                            }
                          />
                        ))}
                        <small>
                          请指定两个已跟踪的相对路径，工作区须干净。任务中需写明修改和运行测试，补丁合入前需审批。
                        </small>
                      </div>
                    )}
                    {sessionOnly && (
                      <small>
                        保留当前会话与执行记录，跳过跨会话事实、经验和已学习技能的读写。
                      </small>
                    )}
                  </div>
                )}
                {mode === "adaptive" && !parallel && !prompt.trim() && (
                  <div className="intent-preview">
                    动态分配调查任务，复核失败时最多重新规划一次。会增加模型用量，Shell
                    仍需审批。
                  </div>
                )}
                {mode === "team" && !prompt.trim() && (
                  <div className="intent-preview">
                    并行调查代码和测试，单人执行后独立复核。按意图限制权限，额外消耗模型用量。
                  </div>
                )}
                {["auto", "team", "adaptive"].includes(mode) &&
                  authenticated && (
                    <IntentPreview
                      team={mode === "team" || mode === "adaptive"}
                      adaptive={mode === "adaptive"}
                      prompt={prompt.trim()}
                      goal={goal.trim()}
                      token={token}
                    />
                  )}
                <div className="composer-controls">
                  <div className="mode-select">
                    <Code2 size={15} />
                    <select
                      aria-label="任务模式"
                      value={mode}
                      onChange={(event) => setMode(event.target.value)}
                    >
                      <option value="auto">自动识别</option>
                      <option value="team">团队协作</option>
                      <option value="adaptive">自适应协作</option>
                      <option value="code">编程任务</option>
                      <option value="read">只读分析</option>
                      <option value="review">审查变更</option>
                    </select>
                    <ChevronDown size={13} />
                  </div>
                  <span className="composer-hint">Ctrl + Enter</span>
                  {currentActive ? (
                    <button
                      className="stop-button"
                      disabled={busy || currentActive.cancel_requested}
                      onClick={() =>
                        void perform(async () => {
                          await api(`/runs/${currentActive.id}/cancel`, token, {
                            method: "POST",
                          });
                          await refreshRuns();
                        })
                      }
                    >
                      <Square size={13} />
                      {currentActive.cancel_requested ? "取消中" : "停止"}
                    </button>
                  ) : (
                    <button
                      className="send-button"
                      aria-label="提交任务"
                      disabled={!prompt.trim() || !project || busy}
                      onClick={() => void perform(submit)}
                    >
                      {busy ? (
                        <LoaderCircle size={18} className="spin" />
                      ) : (
                        <ArrowUp size={19} />
                      )}
                    </button>
                  )}
                </div>
              </div>
              <details className="goal-input">
                <summary>
                  <CheckCheck size={14} />
                  设置可验证的完成条件
                </summary>
                <input
                  aria-label="完成条件"
                  placeholder="例如：pytest 退出码为 0，并报告修改文件与验证结果"
                  value={goal}
                  onChange={(event) => setGoal(event.target.value)}
                />
              </details>
              <div className="composer-footnote">
                <LockKeyhole size={12} />
                修改保留在独立工作区，由你检查后合入。
                <span>Harness v{settings?.version}</span>
              </div>
            </div>
          </main>
          {showInspector && (
            <aside className="inspector">
              <div className="inspector-tabs">
                <button
                  className={tab === "activity" ? "selected" : ""}
                  onClick={() => {
                    setTab("activity");
                    setFile(null);
                  }}
                >
                  <Activity size={15} />
                  执行记录
                </button>
                <button
                  className={tab === "files" ? "selected" : ""}
                  onClick={() => setTab("files")}
                >
                  <FileCode2 size={15} />
                  文件
                </button>
                <button
                  className={tab === "diff" ? "selected" : ""}
                  onClick={() => {
                    setTab("diff");
                    setFile(null);
                  }}
                >
                  <FileDiff size={15} />
                  变更
                  {run?.files.length ? (
                    <span className="count">{run.files.length}</span>
                  ) : null}
                </button>
              </div>
              {tab === "activity" && (
                <>
                  <div className="inspector-heading">
                    <span>执行时间线</span>
                    <span className="muted">{visibleEvents.length} 条记录</span>
                  </div>
                  <div className="timeline" ref={timeline}>
                    {visibleEvents.length ? (
                      visibleEvents.map((item) => (
                        <EventRow key={item.id} event={item} />
                      ))
                    ) : (
                      <div className="inspector-empty">
                        <Activity size={27} />
                        <strong>每一步，都有迹可循</strong>
                        <p>
                          提交任务后，工具调用、审批
                          <br />
                          和验证结果会显示在这里。
                        </p>
                      </div>
                    )}
                  </div>
                  <div className="workspace-info">
                    <div>
                      <GitBranch size={16} />
                      <strong>工作区隔离</strong>
                    </div>
                    <p>
                      {session?.branch || "首次执行时自动创建独立 Worktree"}
                    </p>
                    {session?.workspace && (
                      <button
                        className="copy-path"
                        onClick={() =>
                          void navigator.clipboard.writeText(session.workspace!)
                        }
                      >
                        <Copy size={12} />
                        复制工作区路径
                      </button>
                    )}
                  </div>
                </>
              )}
              {tab === "files" && (
                <>
                  <div className="file-search">
                    <Search size={15} />
                    <input
                      aria-label="搜索文件"
                      placeholder="搜索文件…"
                      value={fileSearch}
                      onChange={(event) => setFileSearch(event.target.value)}
                    />
                  </div>
                  {file ? (
                    <div className="file-preview">
                      <button onClick={() => setFile(null)}>
                        返回文件列表
                      </button>
                      <strong>{file.path}</strong>
                      <pre>{file.content}</pre>
                    </div>
                  ) : (
                    <div className="file-list">
                      {files
                        .filter((name) =>
                          name.toLowerCase().includes(fileSearch.toLowerCase()),
                        )
                        .map((name) => (
                          <button
                            key={name}
                            onClick={() =>
                              void perform(async () => {
                                setFile(
                                  await api(
                                    `/sessions/${sessionId}/file?path=${encodeURIComponent(name)}`,
                                    token,
                                  ),
                                );
                              })
                            }
                          >
                            <FileCode2 size={15} />
                            <span>{name}</span>
                          </button>
                        ))}
                      {!files.length && (
                        <p className="muted empty-text">
                          创建会话后可浏览仓库文件。
                        </p>
                      )}
                    </div>
                  )}
                </>
              )}
              {tab === "diff" && (
                <>
                  <div className="inspector-heading">
                    <span>{run?.files.length || 0} 个变更文件</span>
                    {run?.diff && (
                      <button
                        className="text-button"
                        onClick={() => void perform(download)}
                      >
                        <Download size={14} />
                        下载补丁
                      </button>
                    )}
                  </div>
                  {run?.diff ? (
                    <div className="diff-view">
                      {run.diff.split("\n").map((line, index) => (
                        <div
                          key={index}
                          className={
                            line.startsWith("+")
                              ? "added"
                              : line.startsWith("-")
                                ? "removed"
                                : line.startsWith("@@")
                                  ? "hunk"
                                  : ""
                          }
                        >
                          {line || " "}
                        </div>
                      ))}
                    </div>
                  ) : (
                    <div className="inspector-empty">
                      <FileDiff size={28} />
                      <strong>变更会保留在这里</strong>
                      <p>
                        执行结束后展示文件差异，
                        <br />
                        你可以检查并下载补丁。
                      </p>
                    </div>
                  )}
                  <div className="diff-note">
                    <ShieldCheck size={15} />
                    检查补丁与测试结果后，在本地完成合入。
                  </div>
                </>
              )}
            </aside>
          )}
        </div>
        <footer className="statusbar">
          <span>
            <span className={`status-dot ${health.database ? "online" : ""}`} />
            {health.database ? "服务已连接" : "连接中"}
          </span>
          <span>{stats.total_runs} 次执行</span>
          <span>{stats.tokens.toLocaleString()} tokens</span>
          <span className="statusbar-end">
            {settings?.demo
              ? "FakeModelProvider · 演示模式"
              : "DeepSeek · 官方接口"}
          </span>
        </footer>
      </div>
      {modal && (
        <div className="modal-backdrop" onClick={() => setModal(null)}>
          <section
            className="modal"
            role="dialog"
            aria-modal="true"
            aria-labelledby="modal-title"
            onClick={(event) => event.stopPropagation()}
          >
            <div className="modal-heading">
              <h2 id="modal-title">
                {modal === "settings"
                  ? "设置与服务状态"
                  : editId
                    ? "编辑仓库"
                    : "接入代码仓库"}
              </h2>
              <button
                className="icon-button"
                aria-label="关闭窗口"
                onClick={() => setModal(null)}
              >
                <X size={19} />
              </button>
            </div>
            {modal === "project" ? (
              <form
                onSubmit={(event) => {
                  event.preventDefault();
                  void perform(saveProject);
                }}
              >
                <p className="muted">
                  选择已有提交的本地 Git 仓库。工作区基于已提交的 HEAD 创建。
                </p>
                <label>
                  项目名称
                  <input
                    required
                    maxLength={100}
                    value={projectForm.name}
                    onChange={(event) =>
                      setProjectForm({
                        ...projectForm,
                        name: event.target.value,
                      })
                    }
                    placeholder="例如：我的 Python 项目"
                  />
                </label>
                <label>
                  仓库绝对路径
                  <input
                    required
                    disabled={!!editId}
                    value={projectForm.path}
                    onChange={(event) =>
                      setProjectForm({
                        ...projectForm,
                        path: event.target.value,
                      })
                    }
                    placeholder={settings?.repo_roots[0] + "/my-project"}
                  />
                </label>
                <p className="field-hint">
                  允许目录：{settings?.repo_roots.join("、")}
                </p>
                <label>
                  项目说明
                  <input
                    maxLength={1000}
                    value={projectForm.description}
                    onChange={(event) =>
                      setProjectForm({
                        ...projectForm,
                        description: event.target.value,
                      })
                    }
                    placeholder="这个项目解决什么问题？"
                  />
                </label>
                <div className="modal-actions">
                  {editId && (
                    <button
                      type="button"
                      className="text-button danger"
                      onClick={() =>
                        void perform(async () => {
                          await api(`/projects/${editId}`, token, {
                            method: "DELETE",
                          });
                          setModal(null);
                          await refreshProjects();
                        })
                      }
                    >
                      <Trash2 size={14} />
                      移除登记
                    </button>
                  )}
                  <button
                    type="button"
                    className="button secondary"
                    onClick={() => setModal(null)}
                  >
                    取消
                  </button>
                  <button className="button primary" disabled={busy}>
                    {busy ? "保存中…" : "保存仓库"}
                  </button>
                </div>
              </form>
            ) : (
              <>
                <div className="settings-grid">
                  <span>工作模型</span>
                  <strong>{settings?.model}</strong>
                  <span>运行模式</span>
                  <strong>{settings?.demo ? "离线演示" : "真实模型"}</strong>
                  <span>PostgreSQL</span>
                  <strong>
                    {health.database === "ok" ? "已连接" : "不可用"}
                  </strong>
                  <span>Redis</span>
                  <strong>
                    {health.redis === "ok" ? "已连接" : "降级运行"}
                  </strong>
                  <span>执行器</span>
                  <strong>{health.workers} 个在线</strong>
                  <span>最大并发</span>
                  <strong>{settings?.concurrency}</strong>
                  <span>单次 token 预算</span>
                  <strong>{settings?.token_budget.toLocaleString()}</strong>
                </div>
                <p className="settings-help">
                  模型、密钥与运行配置在服务端 .env 中管理。更改后重启 API 和
                  Worker。
                </p>
                <div className="modal-actions">
                  <a
                    href="/api/docs"
                    target="_blank"
                    rel="noreferrer"
                    className="text-button"
                  >
                    API 文档
                  </a>
                  <button
                    className="button secondary"
                    onClick={() => {
                      sessionStorage.removeItem("harness-token");
                      setToken("");
                      setAuthenticated(false);
                      setModal(null);
                    }}
                  >
                    <Unplug size={14} />
                    断开工作台
                  </button>
                </div>
              </>
            )}
          </section>
        </div>
      )}
    </div>
  );
}

function Login({
  token,
  error,
  onSubmit,
}: {
  token: string;
  error: string;
  onSubmit: (value: string) => void;
}) {
  const [value, setValue] = useState(token);
  return (
    <div className="login-page">
      <div className="login-decoration">
        <span className="brand">
          <span className="brand-mark">
            <Layers3 size={24} />
          </span>
          harness
        </span>
        <div className="login-message">
          <span className="eyebrow">BUILD WITH CONFIDENCE</span>
          <h1>
            从理解代码，
            <br />
            到验证每一次改动。
          </h1>
          <p>一个由你掌控的 AI 编程工作空间。</p>
          <div className="login-capabilities">
            <span>
              <FolderGit2 size={18} />
              真实仓库
            </span>
            <span>
              <ShieldCheck size={18} />
              人工审批
            </span>
            <span>
              <GitBranch size={18} />
              隔离执行
            </span>
          </div>
        </div>
        <span className="login-caption">READ · BUILD · VERIFY</span>
      </div>
      <div className="login-form">
        <div className="login-lock">
          <LockKeyhole size={25} />
        </div>
        <span className="eyebrow">PERSONAL WORKSPACE</span>
        <h2>连接你的工作台</h2>
        <p>输入本机配置中的访问口令，开始工作。</p>
        <form
          onSubmit={(event) => {
            event.preventDefault();
            onSubmit(value.trim());
          }}
        >
          <label>
            工作台访问口令
            <input
              aria-label="工作台访问口令"
              type="password"
              required
              autoComplete="current-password"
              value={value}
              onChange={(event) => setValue(event.target.value)}
              placeholder="输入 WORKBENCH_TOKEN"
            />
          </label>
          {error && (
            <div className="login-error" role="alert">
              {error}
            </div>
          )}
          <button className="button primary" type="submit">
            连接工作空间
          </button>
        </form>
        <small>
          <LockKeyhole size={13} />
          访问口令仅保留在当前浏览器会话。
        </small>
      </div>
    </div>
  );
}

function EventRow({ event }: { event: Event }) {
  const [open, setOpen] = useState(false);
  const data = event.data;
  const important = [
    "approval_requested",
    "run_finished",
    "workspace_ready",
  ].includes(event.name);
  return (
    <div className={`event-row ${important ? "important" : ""}`}>
      <span className="event-marker">
        {event.name === "approval_requested" ? (
          <ShieldCheck size={13} />
        ) : event.name === "tool_finished" ? (
          <Check size={12} />
        ) : event.name === "workspace_ready" ? (
          <GitBranch size={12} />
        ) : (
          <span />
        )}
      </span>
      <button className="event-content" onClick={() => setOpen(!open)}>
        <div>
          <strong>
            {data.member_role
              ? teamRoles[String(data.member_role)] + " · "
              : ""}
            {eventNames[event.name] || event.name}
          </strong>
          <time>{formatTime(event.created_at)}</time>
        </div>
        {["intent_routed", "intent_resolved"].includes(event.name) && (
          <span className="event-description">
            {modeNames[String(data.mode)]} ·{" "}
            {data.inherited === true
              ? "沿用原策略"
              : sources[String(data.source)] || "本地判断"}{" "}
            · {String(data.reason)}
            {Array.isArray(data.sequence) && data.sequence.length > 1 && (
              <small>{data.sequence.join(" → ")}</small>
            )}
            {Array.isArray(data.skills) && data.skills.length > 0 && (
              <small>推荐技能 · {data.skills.join(" / ")}</small>
            )}
          </span>
        )}
        {event.name === "team_phase" && (
          <span className="event-description">
            {teamRoles[String(data.role)]} · {phaseLabels[String(data.status)]}
            {Array.isArray(data.files) && (
              <small>{data.files.join(" / ")}</small>
            )}
          </span>
        )}
        {!!data.tool && <code>{String(data.tool)}</code>}
        {event.name === "workspace_ready" && (
          <span className="event-description">{String(data.branch)}</span>
        )}
        {event.name === "run_finished" && (
          <span className="event-description">
            {stateNames[String(data.status)]}
          </span>
        )}
        {!!data.arguments && (
          <span className="event-description">
            {String(
              (data.arguments as Record<string, unknown>).command ||
                (data.arguments as Record<string, unknown>).path ||
                "",
            )}
          </span>
        )}
        {open && (
          <pre>{String(data.output || JSON.stringify(data, null, 2))}</pre>
        )}
      </button>
    </div>
  );
}

createRoot(document.getElementById("root")!).render(
  <React.StrictMode>
    <App />
  </React.StrictMode>,
);
