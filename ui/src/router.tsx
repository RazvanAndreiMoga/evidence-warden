// Four kinds of pages need no routing library: the path decides, and links use the history API.

import {
  type AnchorHTMLAttributes,
  type MouseEvent,
  type ReactElement,
  useEffect,
  useSyncExternalStore,
} from "react";

const CHANGED = "warden:navigate";

function subscribe(onChange: () => void): () => void {
  window.addEventListener("popstate", onChange);
  window.addEventListener(CHANGED, onChange);
  return () => {
    window.removeEventListener("popstate", onChange);
    window.removeEventListener(CHANGED, onChange);
  };
}

export function navigate(to: string, { replace = false } = {}): void {
  const before = window.location.pathname;
  window.history[replace ? "replaceState" : "pushState"](null, "", to);
  window.dispatchEvent(new Event(CHANGED));
  if (window.location.pathname !== before) window.scrollTo(0, 0);
}

const read = {
  path: () => window.location.pathname,
  search: () => window.location.search,
  hash: () => window.location.hash,
};

export function useLocation(part: keyof typeof read): string {
  return useSyncExternalStore(subscribe, read[part]);
}

type LinkProps = AnchorHTMLAttributes<HTMLAnchorElement> & { href: string };

/** A link inside the site. Other clicks than a plain one (a new tab, a download) stay native. */
export function Link({ href, onClick, ...rest }: LinkProps): ReactElement {
  function follow(event: MouseEvent<HTMLAnchorElement>) {
    onClick?.(event);
    const plain =
      event.button === 0 && !event.metaKey && !event.ctrlKey && !event.shiftKey && !event.altKey;
    if (event.defaultPrevented || !plain) return;
    event.preventDefault();
    navigate(href);
  }
  return <a href={href} onClick={follow} {...rest} />;
}

export function useTitle(title: string | null): void {
  useEffect(() => {
    if (title) document.title = `${title} · EvidenceWarden`;
    else document.title = "EvidenceWarden";
  }, [title]);
}
