import type { Cite, Labels, Repo } from "./data";

export function total(labels: Labels): number {
  return Object.values(labels).reduce((sum, count) => sum + count, 0);
}

export function lines(cite: Pick<Cite, "start" | "end">): string {
  return cite.start === cite.end ? `line ${cite.start}` : `lines ${cite.start}–${cite.end}`;
}

export function shortName(repo: string): string {
  return repo.split("/").at(-1) ?? repo;
}

/** The release if there is one, otherwise the short commit. */
export function version(repo: Repo): string {
  return repo.ref ?? repo.commit.slice(0, 7);
}

/** `anthropic/claude-sonnet-5-5` → `Claude Sonnet 5.5`. */
export function modelName(id: string): string {
  const name = id.split("/").at(-1) ?? id;
  return name
    .replace(/-(\d+)-(\d+)$/, "-$1.$2")
    .replace(/^gpt-/, "GPT ")
    .split("-")
    .map((word) => word.charAt(0).toUpperCase() + word.slice(1))
    .join(" ")
    .replace(/^GPT /, "GPT-");
}

export function modelNames(ids: string[]): string {
  return ids.map(modelName).join(" and ");
}

/** Small amounts keep two significant digits, so that a cheap answer doesn't read as free. */
export function dollars(amount: number): string {
  return amount >= 0.01 ? `$${amount.toFixed(3)}` : `$${amount.toPrecision(2)}`;
}

/** The only links the page gives to anything a model wrote or a file names. */
export function isGithub(url: string | undefined): url is string {
  return url?.startsWith("https://github.com/") ?? false;
}
