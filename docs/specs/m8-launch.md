# Spec: M8 Launch

- **Milestone:** M8
- **Status:** in progress. What needs the live address waits for the deployment ([M7](m7-ui-deploy.md), G11 to G14).
- **Builds on:** everything before it; the numbers come only from `evals/reports/results.json` ([M5](m5-evals.md))

## Goal

A stranger understands from the top of the README what EvidenceWarden does and whether to believe it, and can run it on their own machine.

**Done when:** the top of the README is clear in 30 seconds, and a fresh clone shows checked pages within 10 minutes.

## Scope

### 1. README

- **The first screen:** what it does, one real sentence with the lines that prove it, three measured numbers, and links to the live site and the video.
- **Then, in this order:** how it works (diagram), how a sentence is checked, results, what the comparison and the attacks showed, limitations, what broke, run it locally, use it from a coding agent, decisions.
- **Numbers come from `results.json`.** The three at the top are a second generated block, written by the same command as the table. A test compares every other measured number in the text with the file.
- **The commands for developing and measuring** (calibration, evals, comparison, red team) move to `docs/development.md`. The README keeps the way to a first result.

### 2. Architecture diagram

- `docs/architecture.svg`: one picture for the README and the case study. It shows what runs offline and what a visitor's request touches, because that split is the design's main idea.
- It must read well on light and dark backgrounds, and carry a text description.

### 3. Run it locally

- The quick start needs **two keys** (Anthropic and Voyage AI) and ends with the web page showing python-dotenv, written and checked on the cheap model.
- It is followed literally in a fresh clone, with its own database and services, and timed. The README states the measured time and cost.
- **Commands that call no model don't load LiteLLM.** Its import takes most of a command's start on Windows.

### 4. Long runs on Windows

- Every streamed call makes LiteLLM open an asyncio event loop, which on Windows needs a pair of local sockets. Python's own way of making the pair waits without a time limit for a local connection, and twice in M6 that connection never came.
- `socketpairs.py` replaces it on Windows: the same steps with a time limit, and a new pair when the limit passes.

### 5. Outside this repository

Drafts of the website case study, the LinkedIn post and the CV line, for the owner to edit. They stay in `launch/`, which is git-ignored.

### 6. Windows, macOS and Linux

- The quick start, the checks and the pipeline work on all three. **Supported:** Windows on x64, macOS on Apple silicon and on Intel, Linux (glibc) on x64 and arm64. Windows on ARM works with x64 Python, which Windows emulates.
- **Installing needs no compiler:** every locked package has a ready-made build for every supported system.
- **Commands in the guides can be pasted** into zsh, bash and PowerShell. zsh, the default on macOS, takes a `#` after a command as an argument, so explanations stand next to the commands and not behind them.
- **A line of the Makefile is one plain command,** so it needs no POSIX shell. Apple ships GNU make 3.81, so the Makefile uses nothing newer.
- **Local addresses are `127.0.0.1`.** `localhost` costs about two seconds per connection on Windows.
- **CI runs the checks and the replayed pipeline on all three systems.** GitHub's Windows and macOS machines can't run Linux containers, so there Postgres runs without Docker.
- **The search for secrets reads files as UTF-8 on every system.** A file that can't be read for it stops the run.
- The deployment scripts need bash 3.2 or newer: Git Bash on Windows, and what macOS and Linux come with.

**Later, on the live site:** the demo GIF, the video, a screenshot of an MCP client, and the live address in the README.

**Out of scope:** new features, drift checks, a semantic cache.

## Edge cases

- **A number changes in `results.json` but not in the text:** the README test fails and names the number.
- **A renamed command, target or file:** the README test fails.
- **A new Voyage AI account without a card:** 3 requests and 10,000 tokens a minute, which is less than one of our batches, so indexing can't work. The README asks for a payment method.
- **The local connection is lost every time:** after the last attempt the call fails with an error that says so. It doesn't wait.

## Acceptance tests

| # | Criterion | Test |
|---|---|---|
| L1 | The README's relative links and headings exist; every `make` target and `warden` command it names exists, as in `docs/development.md` and `docs/deploy.md` | `tests/unit/test_readme.py` |
| L2 | The headline numbers are generated; the other measured numbers in the text equal `results.json` | `tests/unit/test_readme.py`, `tests/unit/test_results.py` |
| L3 | The diagram is a valid, self-contained SVG with a title and a description | `tests/unit/test_readme.py` |
| L4 | `warden --help` and the commands that call no model start without LiteLLM | `tests/unit/test_cli.py` |
| L5 | A lost local connection is retried, and after the last attempt reported; the pair works like Python's own | `tests/unit/test_socketpairs.py` |
| L8 | Every locked package has a build for every supported system | `tests/unit/test_platforms.py` |
| L9 | The guides' commands can be pasted into any shell; the Makefile needs no POSIX shell; local addresses skip `localhost` | `tests/unit/test_platforms.py` |
| L10 | The checks, the database tests and the replayed pipeline pass on Windows, macOS and Linux | CI |
| L11 | A secret is found whatever else is in the file, and whatever the system's encoding | `tests/unit/test_redact.py` |
| L6 | The quick start works in a fresh clone within 10 minutes, on two keys | manual, timed |
| L7 | Somebody who doesn't know the project can say after 30 seconds what it does and why to believe it | manual, by the owner |

## Result

The rest is written when the milestone is done.

**L6, 25 December 2026.** The README's commands, one after the other, in a fresh clone on Windows 11: a plain PowerShell without a POSIX shell on the `PATH`, empty uv and npm caches, and the Docker images already there. Because the owner's services run on the same machine, the clone had its own Compose project and ports.

| Command | Time |
|---|---|
| `git clone` | 4 s |
| `make install` | 92 s |
| `make up SERVICES=postgres` | 6 s |
| `make eval-gate` | 133 s |
| `make up` | 42 s |
| `make demo` | 271 s |
| `make ui`, until the page answers | 24 s |
| **All** | **9.5 minutes** |

The model calls cost $0.109: $0.073 for writing 13 pages and $0.035 for checking their 316 sentences.
