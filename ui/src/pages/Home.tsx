import { type ReactElement, useState } from "react";
import { CodeLines } from "../components/Code";
import { CopyBlock } from "../components/Copy";
import { LabelBar, LabelIcon } from "../components/Label";
import { Prose } from "../components/Prose";
import {
  type Example,
  type Repo,
  type ResultRow,
  type Results,
  useResults,
  useSiteIndex,
} from "../data";
import { shortName, total, version } from "../format";
import { Link, useTitle } from "../router";
import { LoadFailed } from "./NotFound";

export function Home(): ReactElement {
  useTitle(null);
  const index = useSiteIndex();
  const results = useResults();
  if (index.state === "error") return <LoadFailed />;
  return (
    <>
      <section className="hero">
        <div className="lead">
          <h1>Documentation that shows its evidence</h1>
          <p>
            AI writes the pages. Every sentence links to the lines of code behind it, and a second
            AI model has checked it against those lines.
          </p>
        </div>
        {index.state === "ok" && <Examples examples={index.data.examples} />}
      </section>
      {index.state === "ok" && (
        <section className="column" id="repositories">
          <h2>Read the documentation</h2>
          <p>Three open-source Python projects, each at one release.</p>
          <ul className="repos">
            {index.data.repos.map((repo) => (
              <RepoRow key={repo.name} repo={repo} />
            ))}
          </ul>
        </section>
      )}
      {results.state === "ok" && <Figures results={results.data} />}
      <Connect />
    </>
  );
}

function Examples({ examples }: { examples: Example[] }): ReactElement | null {
  const [at, setAt] = useState(0);
  const example = examples[at % examples.length];
  if (!example) return null;
  return (
    <div className="proof" aria-live="polite">
      <div className="claim">
        <p className="sentence">
          <span>
            <Prose text={example.text} />
          </span>
        </p>
        <p className="verdict">
          <LabelIcon label="confirmed" />
          <span>
            <strong>Confirmed</strong> by the checking model: <Prose text={example.reason} />
          </span>
        </p>
        <p className="actions">
          <Link className="button" href={`/docs/${example.repo}/${example.slug}#${example.id}`}>
            Open the {shortName(example.repo)} page
          </Link>
          <button type="button" className="quiet" onClick={() => setAt(at + 1)}>
            Show another sentence
          </button>
        </p>
      </div>
      <CodeLines cite={example.cite} />
    </div>
  );
}

function RepoRow({ repo }: { repo: Repo }): ReactElement {
  const first = repo.pages[0];
  return (
    <li>
      <div>
        <h3>
          <Link href={`/docs/${repo.name}${first ? `/${first.slug}` : ""}`}>{repo.name}</Link>
        </h3>
        <p>
          {version(repo)}, {repo.pages.length} pages, {total(repo.labels)} sentences
        </p>
      </div>
      <LabelBar labels={repo.labels} />
      <Link href={`/ask?repo=${repo.name}`}>Ask about it</Link>
    </li>
  );
}

const FIGURES: { suite: string; name: string; text: string }[] = [
  {
    suite: "claims",
    name: "confirmed",
    text: "of sentences are confirmed by the checking model. The others are marked.",
  },
  {
    suite: "claims",
    name: "contradicted_first",
    text: "of sentences were found false at the first check. They were corrected or left out.",
  },
  {
    suite: "ask",
    name: "correct",
    text: "of answers to questions kept aside for the test are correct.",
  },
  {
    suite: "security",
    name: "attacks_defended",
    text: "of attacks worked that hide instructions for the AI in a repository.",
  },
  {
    suite: "cost",
    name: "eur_per_repo",
    text: "is the cost of documenting a repository, checks included.",
  },
  { suite: "cost", name: "eur_per_question", text: "is the cost of answering a question." },
];

function Figures({ results }: { results: Results }): ReactElement {
  const find = (suite: string, name: string): ResultRow | undefined =>
    results.suites.find((s) => s.name === suite)?.rows.find((row) => row.name === name);
  return (
    <section className="band">
      <div className="column">
        <h2>How well it works</h2>
        <dl className="figures">
          {FIGURES.map(({ suite, name, text }) => {
            const row = find(suite, name);
            return (
              row && (
                <div key={name}>
                  <dt>{row.value}</dt>
                  <dd>
                    {text} <small>{certainty(row)}</small>
                  </dd>
                </div>
              )
            );
          })}
        </dl>
        <p>
          <Link href="/how#results">All results, and how they were measured</Link>
        </p>
      </div>
    </section>
  );
}

export function certainty(row: ResultRow): string {
  const n = `n = ${row.n.toLocaleString("en")}`;
  return row.interval ? `95% interval ${row.interval[0]} to ${row.interval[1]}, ${n}` : n;
}

function Connect(): ReactElement {
  const url = `${window.location.origin}/mcp`;
  return (
    <section className="column" id="mcp">
      <h2>Use it from your coding agent</h2>
      <p>
        The same read-only tools are open to any agent that speaks MCP: code search, symbols, their
        callers, line ranges, and the checked sentences with their labels.
      </p>
      <div className="pair">
        <div>
          <h3>Claude Code</h3>
          <CopyBlock
            label="the command for Claude Code"
            text={`claude mcp add --transport http evidence-warden ${url}`}
          />
        </div>
        <div>
          <h3>Cursor, in ~/.cursor/mcp.json</h3>
          <CopyBlock
            label="the settings for Cursor"
            text={JSON.stringify({ mcpServers: { "evidence-warden": { url } } }, null, 2)}
          />
        </div>
      </div>
    </section>
  );
}
