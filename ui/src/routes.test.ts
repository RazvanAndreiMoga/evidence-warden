// The CloudFront function that sends every address of the page to index.html: it lives in the
// template, and is run here as it is there.

import { readdirSync, readFileSync } from "node:fs";
import { describe, expect, it } from "vitest";

const template = readFileSync("../infra/template.yaml", "utf8");
const code = /FunctionCode: \|\r?\n((?: {8}.*\r?\n|\r?\n)+)/.exec(template)?.[1] ?? "";
const handler = new Function("event", `${code}; return handler(event);`) as (event: {
  request: { uri: string };
}) => { uri: string };

const route = (uri: string) => handler({ request: { uri } }).uri;

describe("addresses at CloudFront", () => {
  it.each(["/", "/ask", "/how", "/docs/encode/httpx/clients", "/docs/a/b.c", "/data", "/x.svg"])(
    "%s is the page",
    (uri) => expect(route(uri)).toBe("/index.html"),
  );

  it("files are themselves", () => {
    const files = ["/assets/index-1a2b.js", "/data/index.json", "/data/encode/httpx/clients.json"];
    for (const name of readdirSync("public", { withFileTypes: true })) {
      if (name.isFile()) files.push(`/${name.name}`);
    }
    expect(files).toContain("/favicon.svg");
    for (const uri of files) expect(route(uri)).toBe(uri);
  });
});
