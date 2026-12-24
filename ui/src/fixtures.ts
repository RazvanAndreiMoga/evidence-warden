import { vi } from "vitest";
import type { Answer } from "./ask";
import type { Page, Results, SiteIndex } from "./data";

const SHA = "a565c2cc41599c48eabc6b7b7f5b826d43c5a6d7"; // pragma: allowlist secret
const BLOB = `https://github.com/theskumar/python-dotenv/blob/${SHA}`;
const MAIN = "src/dotenv/main.py";

const cite = { path: MAIN, start: 10, end: 11, url: `${BLOB}/${MAIN}#L10-L11`, omitted: 0 };
const CODE = ["def load_dotenv():", "    <b>return</b> True"];

export const INDEX: SiteIndex = {
  repos: [
    {
      name: "theskumar/python-dotenv",
      url: "https://github.com/theskumar/python-dotenv",
      commit: SHA,
      ref: "v1.2.4",
      indexed: "2026-12-20",
      labels: { confirmed: 3, plausible: 1 },
      pages: [
        { slug: "overview", title: "Overview", kind: "overview", labels: { confirmed: 3 } },
        { slug: "parser", title: "Parser", kind: "module", labels: { plausible: 1 } },
      ],
    },
    {
      name: "encode/httpx",
      url: "https://github.com/encode/httpx",
      commit: SHA,
      ref: null,
      indexed: "2026-12-20",
      labels: { confirmed: 2 },
      pages: [{ slug: "overview", title: "Overview", kind: "overview", labels: { confirmed: 2 } }],
    },
  ],
  examples: ["First `example`.", "Second `example`."].map((text, i) => ({
    repo: "theskumar/python-dotenv",
    slug: "overview",
    id: `s${i}`,
    page: "Overview",
    text,
    reason: "Lines 10–11 show it.",
    cite: { ...cite, lines: CODE },
  })),
};

export const PAGE: Page = {
  repo: "theskumar/python-dotenv",
  commit: SHA,
  slug: "overview",
  title: "Overview",
  kind: "overview",
  writer: "anthropic/claude-sonnet-5-5",
  verifiers: ["openrouter/openai/gpt-6.2-sol"],
  sections: [
    {
      heading: "Loading",
      sentences: [
        {
          id: "s0",
          text: "`load_dotenv` returns a flag.",
          label: "confirmed",
          reason: "Lines 10–11 return it.",
          cites: [1, 2],
        },
        {
          id: "s1",
          text: "<img src=x onerror=alert(1)> stays [text](https://evil.example).",
          label: "plausible",
          reason: null,
          cites: [2],
        },
      ],
    },
    {
      heading: "Parsing",
      sentences: [
        { id: "s2", text: "Not looked at.", label: "unchecked", reason: null, cites: [3] },
      ],
    },
  ],
  cites: [
    { n: 1, ...cite, lines: CODE },
    { n: 2, ...cite, start: 40, end: 40, url: `${BLOB}/${MAIN}#L40`, lines: ["x = 1"] },
    { n: 3, ...cite, url: "https://evil.example/", lines: CODE, omitted: 12 },
  ],
};

export const RESULTS: Results = {
  suites: [
    {
      name: "claims",
      title: "Claims",
      date: "2026-12-23",
      rows: [
        {
          name: "confirmed",
          label: "Sentences confirmed by the verifier",
          headline: true,
          value: "85.2%",
          interval: ["83.2%", "87.2%"],
          n: 1204,
          goal: { at_least: true, value: "70%", met: true },
          repos: {},
        },
        {
          name: "contradicted_now",
          label: "Contradicted after rewriting",
          headline: true,
          value: "3%",
          interval: null,
          n: 1204,
          goal: { at_least: false, value: "2%", met: false },
          repos: {},
        },
      ],
    },
  ],
};

export const ANSWER: Answer = {
  status: "partial",
  markdown: [
    "It returns a flag[^1]. See [the docs](https://evil.example/) <b>now</b>.",
    "",
    "![pixel](https://evil.example/p.png) Nothing cited here. _(uncited)_",
    "",
    `[^1]: [${MAIN}:10-11](${cite.url})`,
  ].join("\n"),
  citations: [{ n: 1, path: MAIN, start: 10, end: 11, url: cite.url }],
  uncited: 1,
  truncated: false,
  model: "anthropic/claude-haiku-5-5",
  cost_usd: 0.0016,
  seconds: 11.2,
};

const FILES: Record<string, unknown> = {
  "/data/index.json": INDEX,
  "/data/results.json": RESULTS,
  "/data/theskumar/python-dotenv/overview.json": PAGE,
};

export type Handler = (url: URL, init?: RequestInit) => Response | Promise<Response>;

/** The site's files, and `api` for everything under /api. Returns the API calls. */
export function serve(api?: Handler): URL[] {
  const calls: URL[] = [];
  vi.stubGlobal("fetch", async (input: string, init?: RequestInit) => {
    const url = new URL(input, "https://site.example");
    if (url.pathname.startsWith("/api/")) {
      calls.push(url);
      if (!api) throw new TypeError("no network");
      return api(url, init);
    }
    const file = FILES[url.pathname];
    return file ? Response.json(file) : new Response("missing", { status: 404 });
  });
  return calls;
}

export const OPEN = { ask: "open", model: "anthropic/claude-sonnet-5-5", reason: null };

/** A stream of raw text pieces, as the network might cut it. */
export function streamOf(...pieces: string[]): Response {
  const encoder = new TextEncoder();
  const body = new ReadableStream<Uint8Array>({
    start(controller) {
      for (const piece of pieces) controller.enqueue(encoder.encode(piece));
      controller.close();
    },
  });
  return new Response(body, { headers: { "content-type": "text/event-stream" } });
}

export function event(name: string, data: unknown): string {
  return `event: ${name}\ndata: ${JSON.stringify(data)}\n\n`;
}
