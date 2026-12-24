import { cleanup } from "@testing-library/react";
import { afterEach, vi } from "vitest";
import { clearCache } from "./data";

window.scrollTo = vi.fn() as typeof window.scrollTo;
Element.prototype.scrollIntoView = vi.fn();

afterEach(() => {
  cleanup();
  clearCache();
  vi.unstubAllGlobals();
  window.history.replaceState(null, "", "/");
});
