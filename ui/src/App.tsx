import { type ReactElement, useEffect, useRef } from "react";
import { Footer, Header } from "./components/Frame";
import { Ask } from "./pages/Ask";
import { Docs } from "./pages/Docs";
import { Home } from "./pages/Home";
import { How } from "./pages/How";
import { NotFound } from "./pages/NotFound";
import { useLocation } from "./router";

export function route(path: string): ReactElement {
  const [first, owner, name, slug, ...more] = path.split("/").filter(Boolean);
  if (first === undefined) return <Home />;
  if (first === "docs" && owner && name && more.length === 0) {
    return <Docs repo={`${owner}/${name}`} slug={slug ?? null} />;
  }
  if (first === "ask" && owner === undefined) return <Ask />;
  if (first === "how" && owner === undefined) return <How />;
  return <NotFound />;
}

export function App(): ReactElement {
  const path = useLocation("path");
  const main = useRef<HTMLElement>(null);
  const shown = useRef(path);
  useEffect(() => {
    // After a click on a link, the keyboard and a screen reader continue in the new page.
    if (shown.current !== path) main.current?.focus({ preventScroll: true });
    shown.current = path;
  }, [path]);
  return (
    <>
      <a className="skip" href="#main">
        Skip to the content
      </a>
      <Header path={path} />
      <main id="main" ref={main} tabIndex={-1}>
        {route(path)}
      </main>
      <Footer />
    </>
  );
}
