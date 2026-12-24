import { type FormEvent, type ReactElement, useEffect, useRef, useState } from "react";
import {
  type Answer,
  type AskState,
  ask,
  describe,
  fetchStatus,
  type Status,
  type ToolCall,
} from "../ask";
import { AnswerText } from "../components/AnswerText";
import { CiteLink } from "../components/Code";
import { type Repo, useSiteIndex } from "../data";
import { dollars, modelName, shortName, version } from "../format";
import { navigate, useLocation, useTitle } from "../router";
import { LoadFailed } from "./NotFound";

const MAX_CHARS = 500;

const SUGGESTIONS: Record<string, string[]> = {
  "theskumar/python-dotenv": [
    "Does load_dotenv replace variables that are already set?",
    "Where does find_dotenv start looking for the file?",
    "How are quoted values parsed?",
  ],
  "encode/httpx": [
    "Which headers are dropped on a redirect to another host?",
    "What is the default timeout?",
    "How can I test my code without real requests?",
  ],
  "fastapi/fastapi": [
    "How do I hide an endpoint from the docs?",
    "Where are validation errors turned into a 422 response?",
    "How does dependency caching work within one request?",
  ],
};

export function Ask(): ReactElement {
  useTitle("Ask");
  const index = useSiteIndex();
  const wanted = new URLSearchParams(useLocation("search")).get("repo");
  if (index.state === "error") return <LoadFailed />;
  if (index.state === "loading") return <p className="column notice">Loading…</p>;
  const repos = index.data.repos;
  const repo = repos.find((r) => r.name === wanted) ?? repos[0];
  return repo ? <Conversation key={repo.name} repos={repos} repo={repo} /> : <LoadFailed />;
}

type Server = { state: "waking" } | { state: "known"; status: Status } | { state: "unreachable" };

function useServer(repo: string): Server {
  const [server, setServer] = useState<Server>({ state: "waking" });
  useEffect(() => {
    const abort = new AbortController();
    fetchStatus(repo, abort.signal).then(
      (status) => setServer({ state: "known", status }),
      () => !abort.signal.aborted && setServer({ state: "unreachable" }),
    );
    return () => abort.abort();
  }, [repo]);
  return server;
}

function Conversation({ repos, repo }: { repos: Repo[]; repo: Repo }): ReactElement {
  const server = useServer(repo.name);
  const [question, setQuestion] = useState("");
  const [asked, setAsked] = useState("");
  const [state, setState] = useState<AskState>({ phase: "idle" });
  const running = useRef<AbortController | null>(null);
  useEffect(() => () => running.current?.abort(), []);

  const closed = server.state === "known" && server.status.ask === "closed";
  const busy = state.phase === "running";

  function submit(text: string) {
    const trimmed = text.trim();
    if (!trimmed || busy || closed) return;
    running.current?.abort();
    const abort = new AbortController();
    running.current = abort;
    setAsked(trimmed);
    void ask(repo.name, trimmed, abort.signal, setState);
  }

  function stop() {
    running.current?.abort();
    setState({ phase: "idle" });
  }

  return (
    <div className="column asking">
      <h1>Ask the code a question</h1>
      <p>
        The answer comes from {shortName(repo.name)} {version(repo)}. It cites the lines it rests
        on, and says so when it can’t find enough evidence.
      </p>
      <form
        onSubmit={(event: FormEvent) => {
          event.preventDefault();
          submit(question);
        }}
      >
        <fieldset className="choice">
          <legend>Repository</legend>
          {repos.map((r) => (
            <label key={r.name}>
              <input
                type="radio"
                name="repo"
                value={r.name}
                checked={r === repo}
                onChange={() => navigate(`/ask?repo=${r.name}`, { replace: true })}
              />
              <span>{shortName(r.name)}</span>
            </label>
          ))}
        </fieldset>
        <label htmlFor="question">Your question</label>
        <textarea
          id="question"
          rows={3}
          maxLength={MAX_CHARS}
          value={question}
          disabled={closed}
          onChange={(event) => setQuestion(event.target.value)}
          onKeyDown={(event) => {
            if (event.key !== "Enter" || event.shiftKey || event.nativeEvent.isComposing) return;
            event.preventDefault();
            submit(question);
          }}
        />
        <p className="actions">
          {busy ? (
            <button type="button" className="button" onClick={stop}>
              Stop
            </button>
          ) : (
            <button type="submit" className="button" disabled={closed || !question.trim()}>
              Ask
            </button>
          )}
          <ServerNote server={server} />
        </p>
      </form>
      {state.phase === "idle" && !closed && (
        <div className="suggestions">
          <h2>For example</h2>
          <ul>
            {(SUGGESTIONS[repo.name] ?? []).map((text) => (
              <li key={text}>
                <button
                  type="button"
                  onClick={() => {
                    setQuestion(text);
                    submit(text);
                  }}
                >
                  {text}
                </button>
              </li>
            ))}
          </ul>
        </div>
      )}
      {state.phase !== "idle" && <Outcome question={asked} state={state} />}
    </div>
  );
}

function ServerNote({ server }: { server: Server }): ReactElement {
  const text = {
    waking: () => "Waking the server up. After a quiet period that takes up to half a minute.",
    unreachable: () => "Ask can’t be reached right now. The documentation still works.",
    known: (status: Status) =>
      status.ask === "closed"
        ? (status.reason ?? "Ask is closed right now.")
        : `${status.model ? modelName(status.model) : "An AI model"} answers. Questions aren’t stored.`,
  };
  return (
    <span className="note" role="status">
      {server.state === "known" ? text.known(server.status) : text[server.state]()}
    </span>
  );
}

function Outcome(props: { question: string; state: Exclude<AskState, { phase: "idle" }> }) {
  const { question, state } = props;
  return (
    <section className="outcome" aria-label="Answer">
      <h2>{question}</h2>
      <Steps steps={state.steps} running={state.phase === "running"} />
      {state.phase === "running" && state.draft && (
        <div className="draft">
          <p>Draft. The citations are checked when it’s finished.</p>
          <pre>{state.draft}</pre>
        </div>
      )}
      {state.phase === "stopped" && (
        <p className="stopped" role="alert">
          {state.message}
        </p>
      )}
      {state.phase === "answered" && <Answered answer={state.answer} />}
    </section>
  );
}

function Steps(props: { steps: ToolCall[]; running: boolean }): ReactElement | null {
  const { steps, running } = props;
  const list = (
    <ol>
      {steps.map((call, i) => (
        // biome-ignore lint/suspicious/noArrayIndexKey: steps are only ever added at the end
        <li key={i}>{describe(call)}</li>
      ))}
    </ol>
  );
  if (running) {
    return (
      <div className="steps" role="status">
        {list}
        <Waiting first={steps.length === 0} />
      </div>
    );
  }
  if (steps.length === 0) return null;
  return (
    <details className="steps">
      <summary>Where it looked ({steps.length})</summary>
      {list}
    </details>
  );
}

function Waiting({ first }: { first: boolean }): ReactElement {
  const [seconds, setSeconds] = useState(0);
  useEffect(() => {
    const started = Date.now();
    const timer = window.setInterval(
      () => setSeconds(Math.round((Date.now() - started) / 1000)),
      1000,
    );
    return () => window.clearInterval(timer);
  }, []);
  return (
    <p className="waiting">
      {first ? "Deciding where to look" : "Reading and thinking"}
      {/* The seconds would make a screen reader speak every second. */}
      <span aria-hidden="true"> {seconds} s</span>
      <span className="hint"> Most answers take 10 to 20 seconds.</span>
    </p>
  );
}

const VERDICTS: Record<Answer["status"], { title: string; text: string }> = {
  grounded: {
    title: "Every paragraph cites code",
    text: "The model read each cited line before it answered.",
  },
  partial: {
    title: "Partly backed by code",
    text: "Some parts cite no lines, or a citation failed its check and was removed.",
  },
  refused: {
    title: "No answer",
    text: "The model says that it didn’t find enough evidence in this repository.",
  },
  ungrounded: {
    title: "No answer",
    text: "The model’s answer cited nothing that it had read, so it isn’t shown.",
  },
};

function Answered({ answer }: { answer: Answer }): ReactElement {
  const verdict = VERDICTS[answer.status];
  return (
    <div className={`answer ${answer.status}`}>
      <p className="grounding">
        <strong>{verdict.title}.</strong> {verdict.text}
      </p>
      <AnswerText answer={answer} />
      {answer.truncated && <p className="stopped">The answer was cut off at its maximum length.</p>}
      {answer.citations.length > 0 && (
        <>
          <h3>Cited code</h3>
          <ol className="sources">
            {answer.citations.map((cite) => (
              <li key={cite.n} value={cite.n}>
                <CiteLink cite={cite} />
              </li>
            ))}
          </ol>
        </>
      )}
      <p className="ai">
        Written by AI ({modelName(answer.model)}) in {Math.round(answer.seconds)} seconds for{" "}
        {dollars(answer.cost_usd)}. No person reviewed it.
      </p>
    </div>
  );
}
