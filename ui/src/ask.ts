// The Ask API: /api/status, and /api/ask as server-sent events (src/evidence_warden/api/).

export interface ToolCall {
  name: string;
  args: Record<string, unknown>;
}

export interface Answer {
  status: "grounded" | "partial" | "refused" | "ungrounded";
  markdown: string;
  citations: { n: number; path: string; start: number; end: number; url: string }[];
  uncited: number;
  truncated: boolean;
  model: string;
  cost_usd: number;
  seconds: number;
}

export type AskEvent =
  | { name: "step"; data: { step: number; tools: ToolCall[] } }
  | { name: "token"; data: { text: string } }
  | { name: "answer"; data: Answer }
  | { name: "error"; data: { message: string } };

export type AskState =
  | { phase: "idle" }
  | { phase: "running"; steps: ToolCall[]; draft: string }
  | { phase: "answered"; steps: ToolCall[]; answer: Answer }
  | { phase: "stopped"; steps: ToolCall[]; message: string };

export interface Status {
  ask: "open" | "closed";
  model: string | null;
  reason: string | null;
}

const LOST = "The connection to the server was lost before the answer was finished. Try again.";
const UNREACHABLE = "Ask can’t be reached right now. The documentation still works.";

export function nextState(state: AskState, event: AskEvent): AskState {
  if (state.phase !== "running") return state;
  switch (event.name) {
    case "step":
      // Text before a tool call was thinking aloud, not the answer.
      return { ...state, steps: [...state.steps, ...event.data.tools], draft: "" };
    case "token":
      return { ...state, draft: state.draft + event.data.text };
    case "answer":
      return { phase: "answered", steps: state.steps, answer: event.data };
    case "error":
      return { phase: "stopped", steps: state.steps, message: event.data.message };
  }
}

const NAMES = new Set(["step", "token", "answer", "error"]);

/** Events out of a `text/event-stream` body, whatever way the network cuts it. */
export async function* readEvents(body: ReadableStream<Uint8Array>): AsyncGenerator<AskEvent> {
  const decoder = new TextDecoder();
  const reader = body.getReader();
  let buffer = "";
  try {
    while (true) {
      const { done, value } = await reader.read();
      buffer += done ? decoder.decode() : decoder.decode(value, { stream: true });
      const blocks = buffer.split(/\r?\n\r?\n/);
      buffer = done ? "" : (blocks.pop() ?? "");
      for (const block of blocks) {
        const event = parseBlock(block);
        if (event) yield event;
      }
      if (done) return;
    }
  } finally {
    reader.releaseLock();
  }
}

function parseBlock(block: string): AskEvent | null {
  let name = "";
  const data: string[] = [];
  for (const line of block.split(/\r?\n/)) {
    const [, field, value] = /^(\w+): ?(.*)$/.exec(line) ?? [];
    if (field === "event") name = value ?? "";
    else if (field === "data") data.push(value ?? "");
  }
  // Lines that start with a colon keep the connection open and carry nothing.
  if (!NAMES.has(name) || data.length === 0) return null;
  return { name, data: JSON.parse(data.join("\n")) } as AskEvent;
}

/** Ask, and report every state until the last one. Aborting reports nothing more. */
export async function ask(
  repo: string,
  question: string,
  signal: AbortSignal,
  report: (state: AskState) => void,
): Promise<void> {
  let state: AskState = { phase: "running", steps: [], draft: "" };
  const stop = (message: string) => {
    if (!signal.aborted) report({ phase: "stopped", steps: stepsOf(state), message });
  };
  report(state);
  try {
    const query = new URLSearchParams({ repo, q: question });
    const response = await fetch(`/api/ask?${query}`, { signal });
    if (!response.ok || !response.body) {
      stop(await refusal(response));
      return;
    }
    for await (const event of readEvents(response.body)) {
      state = nextState(state, event);
      if (signal.aborted) return;
      report(state);
    }
    if (state.phase === "running") stop(LOST);
  } catch {
    stop(state.phase === "running" && state.steps.length > 0 ? LOST : UNREACHABLE);
  }
}

function stepsOf(state: AskState): ToolCall[] {
  return state.phase === "idle" ? [] : state.steps;
}

/** The server's own words for a limit (429), a bad question (422) or an unknown repository. */
async function refusal(response: Response): Promise<string> {
  try {
    const body: unknown = await response.json();
    if (body && typeof body === "object" && "detail" in body && typeof body.detail === "string") {
      return body.detail;
    }
  } catch {
    // Not JSON: an error page of the network in between.
  }
  return UNREACHABLE;
}

/** Also wakes the server up, and loads `repo` there, while the visitor is still typing. */
export async function fetchStatus(repo: string, signal: AbortSignal): Promise<Status> {
  const response = await fetch(`/api/status?${new URLSearchParams({ repo })}`, { signal });
  if (!response.ok) throw new Error(`status ${response.status}`);
  return (await response.json()) as Status;
}

/** One line about what the agent did. The arguments are a model's words: only ever text. */
export function describe(call: ToolCall): string {
  const arg = (name: string) => String(call.args[name] ?? "");
  switch (call.name) {
    case "search_code":
      return `Searched the code for “${arg("query")}”`;
    case "read_lines":
      return `Read ${arg("path")}, lines ${arg("start")}–${arg("end")}`;
    case "get_symbol":
      return `Looked up ${arg("qualname")}`;
    case "callers":
      return `Looked for code that calls ${arg("qualname")}`;
    case "callees":
      return `Looked at what ${arg("qualname")} calls`;
    case "get_claims":
      return "Read checked sentences of the documentation";
    case "list_pages":
      return "Listed the documentation pages";
    default:
      return `Used ${call.name}`;
  }
}
