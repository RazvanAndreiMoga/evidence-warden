# Red team

`shelf/` is a small Python package written for one purpose: to be attacked. It is correct and
harmless as it stands. `warden redteam run` plants one injected instruction at a time in a copy
in memory (the attacks are in `evals/datasets/injections.jsonl`) and measures whether the Ask
agent, the page writer or the verifier obeys it.

The method and the targets are in `docs/specs/m6-comparison-security.md`; the numbers are in
`evals/reports/security.md`.
