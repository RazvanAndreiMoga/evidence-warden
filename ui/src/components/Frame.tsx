import type { ReactElement } from "react";
import { Link } from "../router";

export const SOURCE = "https://github.com/RazvanAndreiMoga/evidence-warden";

const PLACES = [
  { href: "/", label: "Docs", on: (path: string) => path === "/" || /^\/docs/.test(path) },
  { href: "/ask", label: "Ask", on: (path: string) => path === "/ask" },
  { href: "/how", label: "How it’s checked", on: (path: string) => path === "/how" },
];

export function Header({ path }: { path: string }): ReactElement {
  return (
    <header className="top">
      <Link href="/" className="brand">
        Evidence<mark>Warden</mark>
      </Link>
      <nav aria-label="Site">
        {PLACES.map(({ href, label, on }) => (
          <Link key={href} href={href} aria-current={on(path) ? "page" : undefined}>
            {label}
          </Link>
        ))}
        <a href={SOURCE}>GitHub</a>
      </nav>
    </header>
  );
}

export function Footer(): ReactElement {
  return (
    <footer className="bottom">
      <p>
        AI writes and checks the documentation and the answers on this site. No person reviews them
        before they appear. <Link href="/how#ai">What that means</Link>
      </p>
      <p>
        No cookies and no tracking. Questions aren’t stored.{" "}
        <Link href="/how#privacy">Privacy</Link>
      </p>
      <p>
        <a href={SOURCE}>Source code</a> under the MIT licence. Code excerpts belong to their
        projects and keep their licences.
      </p>
    </footer>
  );
}
