import type { ReactElement } from "react";
import type { Label, Labels } from "../data";
import { total } from "../format";

export const LABELS: Record<Label, { name: string; meaning: string }> = {
  confirmed: { name: "Confirmed", meaning: "The cited lines show everything the sentence says." },
  plausible: { name: "Plausible", meaning: "The cited lines show part of what the sentence says." },
  unverifiable: { name: "Unverifiable", meaning: "The cited lines don’t settle it either way." },
  unchecked: { name: "Not checked", meaning: "The second model hasn’t checked this sentence yet." },
};

export const LABEL_ORDER: Label[] = ["confirmed", "plausible", "unverifiable", "unchecked"];

const SHAPES: Record<Label, ReactElement> = {
  confirmed: <path d="M4 8.5 7 11.5 12.5 5" />,
  plausible: <path d="M4 9.5c1.3-2 2.6-2 4 0s2.7 2 4 0M4 6c1.3-2 2.6-2 4 0s2.7 2 4 0" />,
  unverifiable: <path d="M5.8 6.2a2.2 2.2 0 1 1 3.2 2c-.7.4-1 .8-1 1.5M8 12.2v.1" />,
  unchecked: <path d="M5 8h6" />,
};

/** Each label has its own shape, so that it never depends on its colour. */
export function LabelIcon({ label }: { label: Label }): ReactElement {
  return (
    <svg className={`icon ${label}`} viewBox="0 0 16 16" aria-hidden="true">
      <circle cx="8" cy="8" r="7.25" />
      {SHAPES[label]}
    </svg>
  );
}

export function LabelBar({ labels }: { labels: Labels }): ReactElement {
  const all = total(labels);
  const present = LABEL_ORDER.filter((label) => labels[label]);
  return (
    <div className="labels">
      <div className="bar" aria-hidden="true">
        {present.map((label) => (
          <span
            key={label}
            className={label}
            style={{ width: `${(100 * (labels[label] ?? 0)) / all}%` }}
          />
        ))}
      </div>
      <ul>
        {present.map((label) => (
          <li key={label}>
            <LabelIcon label={label} /> {labels[label]} {LABELS[label].name.toLowerCase()}
          </li>
        ))}
      </ul>
    </div>
  );
}
