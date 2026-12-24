import { type ReactElement, useEffect, useMemo, useRef } from "react";
import { CodeLines } from "../components/Code";
import { LABEL_ORDER, LABELS, LabelIcon } from "../components/Label";
import { Prose } from "../components/Prose";
import { type Page, type Repo, type Sentence, useData, useSiteIndex } from "../data";
import { modelName, modelNames, shortName, version } from "../format";
import { Link, navigate, useLocation, useTitle } from "../router";
import { LoadFailed, NotFound } from "./NotFound";

export function Docs({ repo: name, slug }: { repo: string; slug: string | null }): ReactElement {
  const index = useSiteIndex();
  const repo = index.state === "ok" ? index.data.repos.find((r) => r.name === name) : undefined;
  const link = repo?.pages.find((p) => slug === null || p.slug === slug);
  const page = useData<Page>(link ? `${name}/${link.slug}.json` : null);
  useTitle(link ? `${link.title}, ${shortName(name)}` : null);

  if (index.state === "error" || page.state === "error") return <LoadFailed />;
  if (index.state === "loading") return <p className="column notice">Loading…</p>;
  if (!repo) return <NotFound what={`There is no documentation for ${name}.`} />;
  if (!link) return <NotFound what={`The ${shortName(name)} documentation has no such page.`} />;
  return (
    <div className="docs">
      <Contents repo={repo} current={link.slug} />
      {page.state === "ok" ? (
        <Reader key={link.slug} repo={repo} page={page.data} />
      ) : (
        <p className="notice">Loading…</p>
      )}
    </div>
  );
}

function Contents({ repo, current }: { repo: Repo; current: string }): ReactElement {
  const href = (slug: string) => `/docs/${repo.name}/${slug}`;
  return (
    <nav className="contents" aria-label={`Pages about ${shortName(repo.name)}`}>
      <p className="repo">
        <strong>{shortName(repo.name)}</strong> {version(repo)}
      </p>
      <label className="picker">
        Page
        <select value={current} onChange={(event) => navigate(href(event.target.value))}>
          {repo.pages.map((page) => (
            <option key={page.slug} value={page.slug}>
              {page.title}
            </option>
          ))}
        </select>
      </label>
      <ul>
        {repo.pages.map((page) => (
          <li key={page.slug}>
            <Link href={href(page.slug)} aria-current={page.slug === current ? "page" : undefined}>
              {page.title}
            </Link>
          </li>
        ))}
      </ul>
      <Link className="ask" href={`/ask?repo=${repo.name}`}>
        Ask about {shortName(repo.name)}
      </Link>
    </nav>
  );
}

function Reader({ repo, page }: { repo: Repo; page: Page }): ReactElement {
  const hash = useLocation("hash").slice(1);
  const sentences = useMemo(() => page.sections.flatMap((s) => s.sentences), [page]);
  const selected = sentences.find((s) => s.id === hash);
  const article = useRef<HTMLElement>(null);
  const evidence = useRef<HTMLElement>(null);

  // A shared link opens at its sentence: the browser looked for it before the page had loaded.
  useEffect(() => {
    const id = window.location.hash.slice(1);
    if (id) document.getElementById(id)?.scrollIntoView({ block: "center" });
  }, []);

  // A click anywhere on a sentence selects it. The mark after it does the same for the keyboard.
  useEffect(() => {
    const element = article.current;
    function pick(event: MouseEvent) {
      const target = event.target instanceof Element ? event.target : null;
      const sentence = target?.closest<HTMLElement>(".sentence");
      if (!sentence || target?.closest("a") || window.getSelection()?.toString()) return;
      navigate(`#${sentence.id}`, { replace: true });
    }
    element?.addEventListener("click", pick);
    return () => element?.removeEventListener("click", pick);
  }, []);

  // On a narrow screen the evidence covers the lower half: keep the sentence above it.
  const id = selected?.id;
  useEffect(() => {
    const sentence = id ? document.getElementById(id) : null;
    const panel = evidence.current;
    if (!sentence || !panel || getComputedStyle(panel).position !== "fixed") return;
    if (sentence.getBoundingClientRect().bottom > panel.getBoundingClientRect().top) {
      sentence.scrollIntoView({ block: "start", behavior: "smooth" });
    }
  }, [id]);

  function close() {
    navigate(window.location.pathname, { replace: true });
    if (id) document.getElementById(`mark-${id}`)?.focus({ preventScroll: true });
  }

  const commit = `${repo.url}/tree/${page.commit}`;
  return (
    <>
      <article ref={article} className={selected ? "open" : undefined}>
        <h1>{page.title}</h1>
        <p className="ai">
          Written by AI ({modelName(page.writer)})
          {page.verifiers.length > 0 && (
            <>, each sentence checked by another AI model ({modelNames(page.verifiers)})</>
          )}
          . No person reviewed this page. Describes <a href={commit}>{version(repo)}</a>.
        </p>
        <details className="marks">
          <summary>What the marks mean</summary>
          <Legend />
        </details>
        {page.sections.map((section) => (
          <section key={section.heading}>
            <h2>
              <Prose text={section.heading} />
            </h2>
            <p>
              {section.sentences.map((sentence) => (
                <SentenceText
                  key={sentence.id}
                  sentence={sentence}
                  selected={sentence === selected}
                />
              ))}
            </p>
          </section>
        ))}
      </article>
      <aside
        ref={evidence}
        className={selected ? "evidence open" : "evidence"}
        aria-label="Evidence"
        onKeyDown={(event) => event.key === "Escape" && close()}
      >
        {selected ? (
          <Evidence page={page} sentences={sentences} sentence={selected} onClose={close} />
        ) : (
          <Legend />
        )}
      </aside>
    </>
  );
}

function SentenceText(props: { sentence: Sentence; selected: boolean }): ReactElement {
  const { sentence, selected } = props;
  const name = LABELS[sentence.label].name;
  const [start, end] = lastWord(sentence.text);
  return (
    <>
      <span id={sentence.id} className={selected ? "sentence selected" : "sentence"}>
        <Prose text={start} />
        <span className="end">
          <Prose text={end} />{" "}
          <a
            id={`mark-${sentence.id}`}
            className="mark"
            href={`#${sentence.id}`}
            aria-label={`${name}: show the evidence`}
            aria-current={selected ? "true" : undefined}
            onClick={(event) => {
              event.preventDefault();
              navigate(`#${sentence.id}`, { replace: true });
            }}
          >
            <LabelIcon label={sentence.label} />
          </a>
        </span>
      </span>{" "}
    </>
  );
}

/** The mark stays on the line of the last word, unless that word is long or inside `code`. */
export function lastWord(text: string): [string, string] {
  const cut = text.lastIndexOf(" ") + 1;
  const start = text.slice(0, cut);
  const insideCode = start.split("`").length % 2 === 0;
  return insideCode || text.length - cut > 24 ? [text, ""] : [start, text.slice(cut)];
}

function Evidence(props: {
  page: Page;
  sentences: Sentence[];
  sentence: Sentence;
  onClose: () => void;
}): ReactElement {
  const { page, sentences, sentence, onClose } = props;
  const at = sentences.indexOf(sentence);
  const cites = page.cites.filter((cite) => sentence.cites.includes(cite.n));
  const step = (to: Sentence | undefined, label: string) => (
    <button
      type="button"
      disabled={!to}
      onClick={() => {
        if (!to) return;
        navigate(`#${to.id}`, { replace: true });
        document.getElementById(to.id)?.scrollIntoView({ block: "nearest" });
      }}
    >
      {label}
    </button>
  );
  return (
    <>
      <div className="tools">
        <h2>
          <LabelIcon label={sentence.label} /> {LABELS[sentence.label].name}
        </h2>
        {step(sentences[at - 1], "Previous")}
        {step(sentences[at + 1], "Next")}
        <button type="button" onClick={onClose}>
          Close
        </button>
      </div>
      <div aria-live="polite">
        <p>{LABELS[sentence.label].meaning}</p>
        {sentence.reason && (
          <p className="reason">
            The checking model’s reason: <Prose text={sentence.reason} />
          </p>
        )}
        {cites.map((cite) => (
          <CodeLines key={cite.n} cite={cite} />
        ))}
      </div>
    </>
  );
}

export function Legend(): ReactElement {
  return (
    <div className="legend">
      <h2>Select a sentence to see its evidence</h2>
      <p>The mark after each sentence is the checking model’s verdict:</p>
      <dl>
        {LABEL_ORDER.map((label) => (
          <div key={label}>
            <dt>
              <LabelIcon label={label} /> {LABELS[label].name}
            </dt>
            <dd>{LABELS[label].meaning}</dd>
          </div>
        ))}
      </dl>
      <p>Sentences that the check found false are left out.</p>
    </div>
  );
}
