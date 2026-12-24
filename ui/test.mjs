// `npm test`. A Windows terminal may start in `c:\\`, and Vitest then loads its own modules twice,
// as `c:` and as `C:`. Started from the real path, there is one spelling.

import { spawnSync } from "node:child_process";
import { realpathSync } from "node:fs";

const cwd = realpathSync.native(import.meta.dirname);
const vitest = `${cwd}/node_modules/vitest/vitest.mjs`;
const args = process.argv.slice(2);
const { status } = spawnSync(process.execPath, [vitest, "run", ...args], { cwd, stdio: "inherit" });
process.exit(status ?? 1);
