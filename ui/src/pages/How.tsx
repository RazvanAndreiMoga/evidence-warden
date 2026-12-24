import { type ReactElement, useEffect } from "react";
import { SOURCE } from "../components/Frame";
import { LABEL_ORDER, LABELS, LabelIcon } from "../components/Label";
import { type ResultRow, type Results, useResults } from "../data";
import { useTitle } from "../router";
import { certainty } from "./Home";

export function How(): ReactElement {
  useTitle("How it’s checked");
  const results = useResults();
  const ready = results.state !== "loading";
  useEffect(() => {
    const id = window.location.hash.slice(1);
    if (ready && id) document.getElementById(id)?.scrollIntoView();
  }, [ready]);
  return (
    <div className="column how">
      <h1>How the documentation is checked</h1>
      <ol className="method">
        <li>
          <h2>Fix the code</h2>
          <p>
            Each repository is read at one commit, so line numbers never move. Text that looks like
            a password or a key is blanked out first.
          </p>
        </li>
        <li>
          <h2>Write in single sentences</h2>
          <p>
            A model writes the pages from the code. Every sentence has to name the lines it rests
            on.
          </p>
        </li>
        <li>
          <h2>Check the citations</h2>
          <p>
            A program checks that the files and lines exist and that they fit the names in the
            sentence. A sentence that keeps failing isn’t published.
          </p>
        </li>
        <li>
          <h2>Check the meaning</h2>
          <p>
            A model from another company reads each sentence next to its lines, and gives it one of
            the marks below.
          </p>
        </li>
        <li>
          <h2>Correct or leave out</h2>
          <p>
            A sentence found false goes back to the writer with the reason, and is checked again. If
            it’s still false, it’s left out.
          </p>
        </li>
      </ol>

      <section id="marks">
        <h2>What the marks mean</h2>
        <dl className="meanings">
          {LABEL_ORDER.map((label) => (
            <div key={label}>
              <dt>
                <LabelIcon label={label} /> {LABELS[label].name}
              </dt>
              <dd>{LABELS[label].meaning}</dd>
            </div>
          ))}
        </dl>
      </section>

      <section id="limits">
        <h2>What this doesn’t show</h2>
        <ul>
          <li>
            “Confirmed” is a model’s verdict, not a proof. On sentences that the project’s owner
            also judged, the two mostly agreed. The results say how far.
          </li>
          <li>
            The checking model is strict. Most of the real sentences it rejected were true in the
            owner’s judgement, so some true sentences were rewritten or left out.
          </li>
          <li>
            Three well-known Python projects were measured. Code with fewer comments and tests may
            do worse.
          </li>
          <li>
            The test questions are few, so their intervals are wide. The planted attacks were fixed
            texts that the models resisted even without the defences, so they say little about what
            the defences add.
          </li>
          <li>The pages describe one release and don’t follow later changes.</li>
        </ul>
      </section>

      <section id="results">
        <h2>Results</h2>
        <p>
          Targets were set before the first run and are shown even when missed.{" "}
          <a href={`${SOURCE}/blob/main/evals/reports/results.md`}>The full report</a> has the
          numbers for each repository. The verifier is the model that checks sentences, the judge is
          a model that grades answers in the tests, and the owner is the person who made this site.
        </p>
        {results.state === "ok" && <Tables results={results.data} />}
        {results.state === "error" && <p role="alert">The results didn’t load.</p>}
      </section>

      <section id="ai">
        <h2>Written by AI</h2>
        <p>
          The documentation and the answers are written by AI models. No person reviews them before
          they appear, so check the cited lines before you rely on a sentence. Every page and every
          answer names the model that wrote it.
        </p>
      </section>

      <section id="privacy">
        <h2>Privacy</h2>
        <ul>
          <li>This site sets no cookies and has no analytics.</li>
          <li>
            Your question is sent to Anthropic, whose model answers it. The words used to search the
            code are sent to Voyage AI. Don’t put personal data into a question.
          </li>
          <li>
            This site doesn’t store questions, answers or addresses. It keeps the time, repository,
            model, cost, duration and outcome of each question, to stay within its budget.
          </li>
          <li>
            To limit how often one visitor asks, it keeps a scrambled code made from your network
            address. The code changes every day, and is deleted once it is a day old and somebody
            asks again.
          </li>
          <li>
            The site runs on Amazon Web Services, with its database at Neon, both in Frankfurt.
          </li>
        </ul>
      </section>
    </div>
  );
}

function Tables({ results }: { results: Results }): ReactElement {
  return (
    <>
      {results.suites.map((suite) => (
        <table key={suite.name}>
          <caption>
            {suite.title} <small>measured {suite.date}</small>
          </caption>
          <thead>
            <tr>
              <th scope="col">Measure</th>
              <th scope="col">Result</th>
              <th scope="col">Target</th>
            </tr>
          </thead>
          <tbody>
            {suite.rows.map((row) => (
              <tr key={row.name}>
                <th scope="row">{row.label}</th>
                <td>
                  <strong>{row.value}</strong> <small>{certainty(row)}</small>
                </td>
                <td>{target(row)}</td>
              </tr>
            ))}
          </tbody>
        </table>
      ))}
    </>
  );
}

function target({ goal }: ResultRow): string {
  if (!goal) return "";
  const bound = `${goal.at_least ? "at least" : "at most"} ${goal.value}`;
  return `${bound}: ${goal.met ? "met" : "missed"}`;
}
