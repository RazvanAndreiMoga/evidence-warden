import type { ReactElement } from "react";
import type { Cite } from "../data";
import { isGithub, lines } from "../format";

export function CiteLink({ cite }: { cite: Omit<Cite, "lines" | "omitted"> }): ReactElement {
  const label = (
    <>
      <span className="path">{cite.path}</span> {lines(cite)}
    </>
  );
  return isGithub(cite.url) ? <a href={cite.url}>{label}</a> : <span>{label}</span>;
}

/** The cited lines with their numbers in the file at the pinned commit. */
export function CodeLines({ cite }: { cite: Cite }): ReactElement {
  return (
    <figure className="code">
      <figcaption>
        <CiteLink cite={cite} />
      </figcaption>
      {/* biome-ignore lint/a11y/noNoninteractiveTabindex: long lines scroll with the arrow keys */}
      <pre tabIndex={0}>
        <code>
          {cite.lines.map((line, i) => (
            // biome-ignore lint/suspicious/noArrayIndexKey: a line is known by its number
            <span className="line" key={i} data-n={cite.start + i}>
              {line}
              {"\n"}
            </span>
          ))}
        </code>
      </pre>
      {cite.omitted > 0 && <p className="omitted">{cite.omitted} more lines on GitHub</p>}
    </figure>
  );
}
