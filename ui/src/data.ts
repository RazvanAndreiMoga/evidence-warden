// The static files that `warden site export` writes (src/evidence_warden/site/export.py).

import { useEffect, useState } from "react";

export type Label = "confirmed" | "plausible" | "unverifiable" | "unchecked";
export type Labels = Partial<Record<Label, number>>;

export interface PageLink {
  slug: string;
  title: string;
  kind: string;
  labels: Labels;
}

export interface Repo {
  name: string;
  url: string;
  commit: string;
  ref: string | null;
  indexed: string;
  labels: Labels;
  pages: PageLink[];
}

export interface Cite {
  path: string;
  start: number;
  end: number;
  url: string;
  lines: string[];
  omitted: number;
}

export interface Example {
  repo: string;
  slug: string;
  id: string;
  page: string;
  text: string;
  reason: string;
  cite: Cite;
}

export interface SiteIndex {
  repos: Repo[];
  examples: Example[];
}

export interface Sentence {
  id: string;
  text: string;
  label: Label;
  reason: string | null;
  cites: number[];
}

export interface Page {
  repo: string;
  commit: string;
  slug: string;
  title: string;
  kind: string;
  writer: string;
  verifiers: string[];
  sections: { heading: string; sentences: Sentence[] }[];
  cites: (Cite & { n: number })[];
}

export interface ResultRow {
  name: string;
  label: string;
  headline: boolean;
  value: string;
  interval: [string, string] | null;
  n: number;
  goal: { at_least: boolean; value: string; met: boolean } | null;
  repos: Record<string, string>;
}

export interface Results {
  suites: { name: string; title: string; date: string; rows: ResultRow[] }[];
}

export type Loaded<T> = { state: "loading" } | { state: "error" } | { state: "ok"; data: T };

const cache = new Map<string, Promise<unknown>>();

export function clearCache(): void {
  cache.clear();
}

function load(path: string): Promise<unknown> {
  let pending = cache.get(path);
  if (!pending) {
    pending = fetch(`/data/${path}`).then((response) => {
      if (!response.ok) throw new Error(`${path}: ${response.status}`);
      return response.json();
    });
    // A failure isn't kept, so that the next visit tries again.
    pending.catch(() => cache.delete(path));
    cache.set(path, pending);
  }
  return pending;
}

/** The parsed file, or null as the path when there is nothing to load yet. */
export function useData<T>(path: string | null): Loaded<T> {
  const [result, setResult] = useState<{ path: string | null; value: Loaded<T> }>({
    path: null,
    value: { state: "loading" },
  });
  useEffect(() => {
    if (path === null) return;
    let current = true;
    load(path).then(
      (data) => current && setResult({ path, value: { state: "ok", data: data as T } }),
      () => current && setResult({ path, value: { state: "error" } }),
    );
    return () => {
      current = false;
    };
  }, [path]);
  return result.path === path ? result.value : { state: "loading" };
}

export function useSiteIndex(): Loaded<SiteIndex> {
  return useData<SiteIndex>("index.json");
}

export function useResults(): Loaded<Results> {
  return useData<Results>("results.json");
}
