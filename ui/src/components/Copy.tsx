import { type ReactElement, useState } from "react";

export function CopyBlock({ text, label }: { text: string; label: string }): ReactElement {
  const [said, setSaid] = useState("Copy");
  async function copy() {
    try {
      await navigator.clipboard.writeText(text);
      setSaid("Copied");
    } catch {
      setSaid("Select the text to copy it");
    }
    window.setTimeout(() => setSaid("Copy"), 2500);
  }
  return (
    <div className="copy">
      {/* biome-ignore lint/a11y/noNoninteractiveTabindex: long lines scroll with the arrow keys */}
      <pre tabIndex={0}>
        <code>{text}</code>
      </pre>
      <button type="button" onClick={copy} aria-label={said === "Copy" ? `Copy ${label}` : said}>
        {said}
      </button>
    </div>
  );
}
