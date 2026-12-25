import type { ReactElement, ReactNode } from "react";
import Markdown, { type Components } from "react-markdown";
import remarkGfm from "remark-gfm";
import type { Answer } from "../ask";
import { isGithub, lines } from "../format";

const FOOTNOTE = /^#user-content-fn-(\d+)$/;

/** An answer's Markdown. HTML in it stays text, images are dropped, and only the citations and
 * other links to GitHub can be clicked. The footnotes become the links themselves. */
export function AnswerText({ answer }: { answer: Answer }): ReactElement {
  const components: Components = {
    a({ href, children }) {
      const n = Number(FOOTNOTE.exec(href ?? "")?.[1]);
      const cite = answer.citations.find((c) => c.n === n);
      if (cite && isGithub(cite.url)) {
        const label = `${cite.path}, ${lines(cite)}`;
        return (
          <a className="cite" href={cite.url} title={label} aria-label={`Source ${n}: ${label}`}>
            {n}
          </a>
        );
      }
      return isGithub(href) ? <a href={href}>{children}</a> : children;
    },
    // The list of footnotes: the page shows the citations itself.
    section: ({ children, className }) =>
      className === "footnotes" ? null : <section>{children}</section>,
    sup: ({ children }) => children,
    em: ({ children }) =>
      isUncited(children) ? <span className="uncited">no source</span> : <em>{children}</em>,
  };
  return (
    <div className="prose">
      <Markdown
        remarkPlugins={[remarkGfm]}
        components={components}
        disallowedElements={["img"]}
        unwrapDisallowed
      >
        {answer.markdown}
      </Markdown>
    </div>
  );
}

/** guard/answers.py puts `_(uncited)_` after a paragraph that cites nothing. */
function isUncited(children: ReactNode): boolean {
  return children === "(uncited)";
}
