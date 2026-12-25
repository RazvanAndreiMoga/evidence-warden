import { describe, expect, it } from "vitest";
import { type AskState, ask, describe as describeCall, readEvents } from "./ask";
import { ANSWER, event, serve, streamOf } from "./fixtures";
import { dollars, modelName } from "./format";

const STEP = { step: 1, tools: [{ name: "search_code", args: { query: "é <b>" } }] };

async function states(api: () => Response): Promise<AskState[]> {
  serve(api);
  const seen: AskState[] = [];
  await ask("acme/demo", "Why?", new AbortController().signal, (state) => seen.push(state));
  return seen;
}

describe("the event stream", () => {
  it("is read the same however the network cuts it", async () => {
    const text = `: ping\n\n${event("step", STEP)}${event("token", { text: "é" })}`;
    const bytes = new TextEncoder().encode(text);
    for (const size of [1, 7, bytes.length]) {
      const body = new ReadableStream<Uint8Array>({
        start(controller) {
          for (let i = 0; i < bytes.length; i += size) controller.enqueue(bytes.slice(i, i + size));
          controller.close();
        },
      });
      const events = [];
      for await (const one of readEvents(body)) events.push(one);
      expect(events).toEqual([
        { name: "step", data: STEP },
        { name: "token", data: { text: "é" } },
      ]);
    }
  });

  it("goes from steps to the checked answer, and drops text written before a step", async () => {
    const seen = await states(() =>
      streamOf(
        event("token", { text: "Let me look." }),
        event("step", STEP),
        event("token", { text: "It " }),
        event("answer", ANSWER),
      ),
    );
    expect(seen.map((s) => (s.phase === "running" ? s.draft : s.phase))).toEqual([
      "",
      "Let me look.",
      "",
      "It ",
      "answered",
    ]);
    expect(seen.at(-1)).toEqual({ phase: "answered", steps: STEP.tools, answer: ANSWER });
  });

  it("ends with a message on an error, a limit, a cut connection and an error page", async () => {
    const last = async (response: () => Response) => {
      const state = (await states(response)).at(-1);
      return state?.phase === "stopped" ? state.message : state;
    };
    expect(await last(() => streamOf(event("error", { message: "Try later." })))).toBe(
      "Try later.",
    );
    const limit = { detail: "Come back tomorrow.", reason: "day" };
    expect(await last(() => Response.json(limit, { status: 429 }))).toBe("Come back tomorrow.");
    expect(await last(() => streamOf(event("step", STEP)))).toMatch(/connection .* lost/);
    expect(await last(() => new Response("<html>", { status: 502 }))).toMatch(/can’t be reached/);
    const invalid = { detail: [{ type: "missing" }] };
    expect(await last(() => Response.json(invalid, { status: 422 }))).toMatch(/can’t be reached/);
  });
});

describe("wording", () => {
  it("names what a tool call did", () => {
    const read = { name: "read_lines", args: { path: "a.py", start: 3, end: 9 } };
    expect(describeCall(read)).toBe("Read a.py, lines 3–9");
    expect(describeCall({ name: "new_tool", args: {} })).toBe("Used new_tool");
  });

  it("names models and small costs", () => {
    expect(modelName("anthropic/claude-sonnet-5-5")).toBe("Claude Sonnet 5.5");
    expect(modelName("openrouter/openai/gpt-6.2-sol")).toBe("GPT-6.2 Sol");
    expect(dollars(0.0189)).toBe("$0.019");
    expect(dollars(0.00163)).toBe("$0.0016");
  });
});
