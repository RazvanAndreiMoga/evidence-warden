import type { ReactElement } from "react";

/** A model-written sentence: plain text, with its `code spans` set as code. Never HTML. */
export function Prose({ text }: { text: string }): ReactElement {
  const pieces = text.split(/`([^`]+)`/);
  return (
    <>
      {pieces.map((piece, i) =>
        // Every second piece stood between backticks. The text is fixed, so its order is a key.
        // biome-ignore lint/suspicious/noArrayIndexKey: see above
        i % 2 ? <code key={i}>{piece}</code> : piece,
      )}
    </>
  );
}
