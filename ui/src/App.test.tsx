import { act, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { describe, expect, it, vi } from "vitest";
import { App } from "./App";
import { ANSWER, event, OPEN, serve } from "./fixtures";
import { lastWord } from "./pages/Docs";
import { navigate } from "./router";

function open(path: string) {
  window.history.replaceState(null, "", path);
  return render(<App />);
}

function evidence() {
  return within(screen.getByRole("complementary", { name: "Evidence" }));
}

/** Nothing a model or a repository wrote may become a link elsewhere, an image or markup. */
function expectNothingForeign() {
  const links = [...document.querySelectorAll("a")].map((a) => a.getAttribute("href") ?? "");
  expect(links.filter((href) => !/^(\/|#|https:\/\/github\.com\/)/.test(href))).toEqual([]);
  expect(document.querySelector("img, b, script, iframe")).toBeNull();
}

describe("home", () => {
  it("shows a sentence with its proof, the repositories and the measured numbers", async () => {
    serve();
    open("/");
    expect(await screen.findByText("return", { exact: false, selector: ".line" })).toBeTruthy();
    expect(screen.getByText("example")).toBeTruthy();
    const link = screen.getByRole("link", { name: "theskumar/python-dotenv" });
    expect(link.getAttribute("href")).toBe("/docs/theskumar/python-dotenv/overview");
    expect(screen.getByText("v1.2.4, 2 pages, 4 sentences")).toBeTruthy();
    expect(await screen.findByText("85.2%")).toBeTruthy();
    expect(screen.getByText("95% interval 83.2% to 87.2%, n = 1,204")).toBeTruthy();
    expect(screen.getByText(/claude mcp add .*\/mcp$/)).toBeTruthy();
    await userEvent.click(screen.getByRole("button", { name: "Show another sentence" }));
    expect(screen.getByText(/^Second/)).toBeTruthy();
    expectNothingForeign();
  });
});

describe("documentation", () => {
  it("says that AI wrote it, and which models", async () => {
    serve();
    open("/docs/theskumar/python-dotenv");
    const note = await screen.findByText(/Written by AI/);
    expect(note.textContent).toContain("Claude Sonnet 5.5");
    expect(note.textContent).toContain("GPT-6.2 Sol");
    expect(note.textContent).toContain("No person reviewed this page");
    await waitFor(() => expect(document.title).toBe("Overview, python-dotenv · EvidenceWarden"));
  });

  it("opens the evidence of a sentence from its mark, its text, and with the keyboard", async () => {
    serve();
    const user = userEvent.setup();
    open("/docs/theskumar/python-dotenv/overview");
    await user.click(await screen.findByRole("link", { name: "Confirmed: show the evidence" }));
    expect(window.location.hash).toBe("#s0");
    expect(evidence().getByRole("heading", { name: "Confirmed" })).toBeTruthy();
    expect(evidence().getByText(/Lines 10–11 return it/)).toBeTruthy();
    const sources = evidence().getAllByRole("link");
    expect(sources.map((a) => a.textContent)).toEqual([
      "src/dotenv/main.py lines 10–11",
      "src/dotenv/main.py line 40",
    ]);
    expect(evidence().getByText("def load_dotenv():").dataset.n).toBe("10");

    await user.click(evidence().getByRole("button", { name: "Next" }));
    expect(evidence().getByRole("heading", { name: "Plausible" })).toBeTruthy();
    await user.keyboard("{Escape}");
    expect(window.location.hash).toBe("");
    expect(document.activeElement?.id).toBe("mark-s1");
    expect(evidence().getByText("Select a sentence to see its evidence")).toBeTruthy();

    await user.click(screen.getByText("Not looked", { exact: false }));
    expect(evidence().getByRole("heading", { name: "Not checked" })).toBeTruthy();
    expect(evidence().getByText("12 more lines on GitHub")).toBeTruthy();
    expect(evidence().getByRole("button", { name: "Next" }).hasAttribute("disabled")).toBe(true);
    expectNothingForeign();
  });

  it("opens a shared link at its sentence", async () => {
    serve();
    open("/docs/theskumar/python-dotenv/overview#s1");
    await waitFor(() => evidence().getByRole("heading", { name: "Plausible" }));
    const sentence = document.getElementById("s1");
    expect(sentence?.className).toContain("selected");
    expect(sentence?.scrollIntoView).toHaveBeenCalled();
    // HTML and links in a sentence are only characters.
    expect(sentence?.textContent).toContain("<img src=x onerror=alert(1)>");
    expectNothingForeign();
  });

  it("keeps the mark next to the last word, but doesn't cut code apart", () => {
    expect(lastWord("It returns `a b`.")).toEqual(["It returns `a b`.", ""]);
    expect(lastWord("It returns `True`.")).toEqual(["It returns ", "`True`."]);
    expect(lastWord("Word")).toEqual(["", "Word"]);
    const long = `See \`${"x".repeat(40)}\`.`;
    expect(lastWord(long)).toEqual([long, ""]);
  });

  it.each([
    ["/docs/no/such", "There is no documentation for no/such."],
    ["/docs/theskumar/python-dotenv/gone", "The python-dotenv documentation has no such page."],
    ["/docs/theskumar", "This page doesn’t exist."],
    ["/nothing", "This page doesn’t exist."],
  ])("says so when %s doesn’t exist", async (path, message) => {
    serve();
    open(path);
    expect(await screen.findByText(message)).toBeTruthy();
  });

  it("says so when the page's file doesn't load", async () => {
    serve();
    open("/docs/theskumar/python-dotenv/parser");
    expect(await screen.findByRole("alert")).toBeTruthy();
  });
});

describe("ask", () => {
  it("shows each step, then the checked answer with its sources", async () => {
    let finish = () => {};
    const steps = event("step", {
      step: 1,
      tools: [{ name: "search_code", args: { query: "x" } }],
    });
    const calls = serve((url) => {
      if (url.pathname === "/api/status") return Response.json(OPEN);
      const encoder = new TextEncoder();
      return new Response(
        new ReadableStream<Uint8Array>({
          start(controller) {
            controller.enqueue(encoder.encode(steps + event("token", { text: "Dra" })));
            finish = () => {
              controller.enqueue(encoder.encode(event("answer", ANSWER)));
              controller.close();
            };
          },
        }),
      );
    });
    const user = userEvent.setup();
    open("/ask?repo=theskumar/python-dotenv");
    expect(await screen.findByText(/Claude Sonnet 5.5 answers/)).toBeTruthy();
    await user.type(screen.getByLabelText("Your question"), "What does it return?{Enter}");
    expect(await screen.findByText("Searched the code for “x”")).toBeTruthy();
    expect(screen.getByText("Dra")).toBeTruthy();
    expect(screen.getByRole("button", { name: "Stop" })).toBeTruthy();
    await act(async () => finish());

    expect(await screen.findByText("Partly backed by code.")).toBeTruthy();
    expect(screen.queryByText("Dra")).toBeNull();
    const source = screen.getByRole("link", { name: "Source 1: src/dotenv/main.py, lines 10–11" });
    expect(source.getAttribute("href")).toMatch(/^https:\/\/github\.com\/.*#L10-L11$/);
    expect(screen.getByText("no source")).toBeTruthy();
    const note = screen.getByText(/Written by AI \(/).textContent;
    expect(note).toContain("(Claude Haiku 5.5) in 11 seconds for $0.0016. No person reviewed it.");
    expectNothingForeign();

    expect(calls.map((url) => url.pathname)).toEqual(["/api/status", "/api/ask"]);
    expect(Object.fromEntries(calls[1]?.searchParams ?? [])).toEqual({
      repo: "theskumar/python-dotenv",
      q: "What does it return?",
    });
    // The question isn't put into the address, which the browser would remember.
    expect(window.location.search).toBe("?repo=theskumar/python-dotenv");
  });

  it("is closed when the budget is spent, and says why", async () => {
    const reason = "Today's budget is spent. Ask opens again at 00:00 UTC.";
    serve(() => Response.json({ ask: "closed", model: null, reason }));
    open("/ask");
    expect(await screen.findByText(reason)).toBeTruthy();
    expect(screen.getByLabelText("Your question").hasAttribute("disabled")).toBe(true);
    expect(screen.getByRole("button", { name: "Ask" }).hasAttribute("disabled")).toBe(true);
    expect(screen.queryByText("For example")).toBeNull();
  });

  it("shows a limit that is reached between opening and asking", async () => {
    const detail = "You have asked 5 questions in a minute.";
    serve((url) =>
      url.pathname === "/api/status"
        ? Response.json(OPEN)
        : Response.json({ detail, reason: "rate" }, { status: 429 }),
    );
    open("/ask");
    await userEvent.click(await screen.findByRole("button", { name: /find_dotenv/ }));
    expect((await screen.findByRole("alert")).textContent).toBe(detail);
  });

  it("says that the documentation still works when the server can't be reached", async () => {
    serve();
    open("/ask");
    expect(await screen.findByText(/The documentation still works/)).toBeTruthy();
  });

  it("stops asking when the visitor stops it or leaves", async () => {
    const signals: AbortSignal[] = [];
    serve((url, init) => {
      if (url.pathname === "/api/status") return Response.json(OPEN);
      if (init?.signal) signals.push(init.signal);
      return new Promise(() => {});
    });
    const user = userEvent.setup();
    open("/ask");
    const question = /find_dotenv/;
    await user.click(await screen.findByRole("button", { name: question }));
    await user.click(screen.getByRole("button", { name: "Stop" }));
    expect(signals[0]?.aborted).toBe(true);
    await user.click(screen.getByRole("button", { name: question }));
    act(() => navigate("/how"));
    expect(signals[1]?.aborted).toBe(true);
  });

  it("changes the repository from the choice", async () => {
    const calls = serve(() => Response.json(OPEN));
    open("/ask");
    await userEvent.click(await screen.findByRole("radio", { name: "httpx" }));
    expect(window.location.search).toBe("?repo=encode/httpx");
    await waitFor(() => expect(calls.at(-1)?.searchParams.get("repo")).toBe("encode/httpx"));
  });
});

describe("how it's checked", () => {
  it("shows targets that were met and missed, and what is kept about a visitor", async () => {
    serve();
    open("/how");
    const missed = await screen.findByText("at most 2%: missed");
    expect(missed).toBeTruthy();
    expect(screen.getByText("at least 70%: met")).toBeTruthy();
    expect(screen.getByRole("heading", { name: "Privacy" })).toBeTruthy();
    expect(screen.getByRole("heading", { name: "Written by AI" })).toBeTruthy();
    expectNothingForeign();
  });
});

describe("links", () => {
  it("move inside the page and put the focus on the new content", async () => {
    serve();
    open("/");
    const leave = vi.fn();
    window.addEventListener("beforeunload", leave);
    await userEvent.click(screen.getByRole("link", { name: "How it’s checked" }));
    expect(window.location.pathname).toBe("/how");
    expect(document.activeElement?.id).toBe("main");
    expect(leave).not.toHaveBeenCalled();
  });
});
