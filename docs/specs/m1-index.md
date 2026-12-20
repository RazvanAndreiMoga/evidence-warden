# Spec: M1 Index

- **Milestone:** M1
- **Status:** implemented
- **Decisions:** [ADR-0001](../adr/0001-stack.md) (embeddings), [ADR-0002](../adr/0002-hosting-and-db.md) (database)

## Goal

Turn a public Python repository, pinned to a commit, into a searchable index:
- files, with secrets redacted
- symbols, and a code graph between them
- chunks, with embeddings and a full-text index

The writer (M2), the verifier (M3) and the Ask agent (M4) all read from this index. Its quality limits theirs, so search quality is measured from the start.

**Done when:** all three demo repositories are indexed, and a 10-query smoke test finds the right file in the top 5 for every query.

## Scope

1. **Fetch a pinned commit.** Only `https://github.com/<owner>/<name>` (or `owner/name`).
   - The commit is fetched shallowly into a bare repository under `.cache/repos/`; nothing is checked out.
   - Files are read from git's object store (`git ls-tree`, `git cat-file --batch`). Line-ending conversion, symlinks and path tricks in a working tree therefore can't change what is indexed.
   - `\r\n` becomes `\n`. Lines are split on `\n` only, so line numbers match GitHub's.
2. **Select files.** Only files git tracks.
   - **Kept:** Python (`.py`, `.pyi`), plus text that explains the code: `.md`, `.rst`, `.toml`, `.cfg`, `.ini`, `.yaml`, `.yml`, `.txt`, `Makefile`, `Dockerfile`.
   - **Skipped:**
     - directories for documentation, build output, virtual environments, vendored code and caches (the list is in `index/files.py`)
     - symlinks and submodules
     - binary or non-UTF-8 files
     - files over 300 KB
     - the repository's own extra exclusions from `evals/repos.toml`
   - **Documentation is kept aside:** `docs/` is not indexed. It is the source for golden answers (M4), and the writer must work from the code, not from the existing docs.
3. **Redact secrets** with detect-secrets, before anything is stored or sent to the embedding API.
   - Each secret value becomes `[REDACTED]`, so line numbers don't move.
   - `pragma: allowlist secret` comments are ignored: a secret-shaped string is redacted even if the repository allowlists it.
4. **Parse** Python with tree-sitter into symbols:
   - kinds: module, class, function, method
   - `qualname`: the dotted module path (with a leading `src/` dropped), then the nesting
   - line range: from the first decorator to the last line
   - signature and docstring

   Syntax errors don't stop parsing. The valid parts still yield symbols, and the file is flagged.
5. **Build the graph.** Edges are `contains`, `imports`, `calls` and `inherits`. Each edge keeps the name as written, plus the target symbol when one can be found.
   - **How a target is found:** through local definitions, `self.`/`cls.` methods (including base classes), import aliases and package re-exports (`from x import y` and `from x import *`). Finally, if no other rule matches, the target is the one symbol in the repository with that short name, if there is exactly one.
   - **Resolution is labelled:** each edge is marked `exact` (one of the rules above), `name` (the unique-name fallback), or unresolved.
   - Call resolution is best-effort; this is a documented limit.
6. **Chunk.** Every non-blank line of an indexed file is in at least one chunk.
   - **One header chunk per Python file:** the path, the module docstring, and an outline of the file's classes, functions and signatures.
   - **One chunk per function or method.** Long ones are split into windows of at most 100 lines (10 lines overlap).
   - **One skeleton chunk per class:** the class line, its docstring and attributes, and each method's signature with its body left out.
   - **Module-level code** outside any definition goes into windows of at most 60 lines.
   - **Text files** go into windows of at most 60 lines, cut at blank lines or headings where possible.
7. **Embed** each chunk through the `embed` alias with `input_type="document"`.
   - **Embedded text:** a one-line context header (path, line range, qualname) above the chunk text.
   - **Batches:** at most 96 texts and about 80K estimated tokens each. A 429 is retried with backoff.
   - **Cache:** embeddings are cached in the database, keyed by model, input type and text, so re-indexing unchanged chunks costs nothing.
8. **Store** in Postgres (SQLAlchemy 2, Alembic migrations): `repos`, `files`, `symbols`, `edges`, `chunks`, `embedding_cache`.
   - Indexing a repository at the same commit again replaces the old rows in one transaction.
9. **Search.**
   - **Two retrievers:** vector similarity (`input_type="query"`) and Postgres full-text search, 50 candidates each.
   - **Merged:** by reciprocal rank fusion (k = 60).
   - **Graph expansion (optional):** lists the callers and callees of the top 5 hits separately, so they never change the ranking.
10. **CLI.** `warden migrate`, `warden index <repo> [--commit REF] [--exclude GLOB]` and `warden search <repo> "<query>" [-k N] [--expand]`.
    - **Make targets:** `make migrate`, `make index-demo` (the three demo repositories) and `make search-smoke` (B11).

**Out of scope:** pages, claims and cost logging in `runs` (M2); the shared tools API (M4); loading Neon and its database roles (M7); flagging instruction-like text in non-code files (M6).

## Inputs and outputs

### Demo repositories (`evals/repos.toml`)

Pinned to their latest release on 2026-12-20:

| Repository | Ref | Commit | Extra exclusions |
|---|---|---|---|
| `theskumar/python-dotenv` | v1.2.4 | `a565c2cc41599c48eabc6b7b7f5b826d43c5a6d7` | – |
| `encode/httpx` | 0.29.0 | `c894c553dbbc6ecc25843d9ea8159a1e826f01d3` | – |
| `fastapi/fastapi` | 0.168.3 | `be154114d8e42cb8700f6da5e674581ee45acca0` | `tests/test_tutorial/**`, which tests the examples in `docs_src/` (documentation, not indexed) |

`warden index` applies a listed repository's commit and exclusions, unless `--commit` overrides the commit.

### Tables (migration `0001`)

The data model follows the build plan, with these additions:
- `files.content` holds the redacted text, which the citation check (M2) and `read_lines` (M4) need once deployed.
- `files.language`, `files.redactions` and `files.parse_error`.
- `symbols.parent_id` and `symbols.name`.
- `edges.resolution` and `edges.line`.
- `chunks.kind` and `chunks.search_text`, from which a generated `tsv` column is built (`english` configuration, with identifiers split: `AsyncClient` → `Async Client`, `load_dotenv` → `load dotenv`).
- `repos.ref`, `repos.embed_model` and `repos.stats` (the `warden index` summary).
- `embedding_cache(key, model, input_type, embedding)`, keyed by the sha256 of model, input type and text.

Indexes:
- HNSW (cosine) on `chunks.embedding`
- GIN on `chunks.tsv`
- B-tree on `(repo_id, qualname)` and `(repo_id, name)` in `symbols`

### `warden index <repo> [--commit REF]`

It prints one summary:
- the commit
- files indexed, and files skipped by reason
- symbols
- edges, and the share resolved
- chunks
- redactions
- embedding tokens: new, and served from the cache
- seconds

Exit code 0 on success. On any failure, it exits 1 without a traceback, and the index tables are unchanged. The embedding cache keeps the vectors already paid for, so a retry doesn't pay twice.

### `warden search <repo> "<query>" [-k 10] [--expand]`

- `<repo>` is `owner/name`, or `name` if that is unique. Search uses the most recently indexed commit.
- **Output:** one line per hit: rank, `path:start-end`, kind, qualname, fused score, and the vector and full-text ranks.
- **`--expand`** adds a "related" list: each line names the hit it came from and whether it is a caller or a callee.

### `evidence_warden.llm.embed(texts, *, input_type, settings=None)`

- **Calls:** the `embed` alias through the gateway.
- **Returns:** the vectors and the token count. `input_type` is `document` or `query`.
- **Model check:** `llm.alias_model(alias)` reads the deployment's model name from the proxy (`/v1/model/info`). That name goes into the cache key and `repos.embed_model`.
- `llm.py` stays the only module that calls models.

## Edge cases

- **Repository URL is not a GitHub HTTPS URL:** it is rejected before any network call.
- **Unknown ref, or a private or missing repository:** git fails without prompting (`GIT_TERMINAL_PROMPT=0`), and `warden index` reports the git error.
- **Ref is a full commit SHA:** the checked-out commit must equal it.
- **Annotated tags** resolve to the commit they point to.
- **Same repository, different commit:** stored separately. Search uses the latest one.
- **Empty file:** a `files` row, no chunks.
- **Syntax error:** symbols from the valid parts; `files.parse_error = true`.
- **Embedding API rate limit (429):** up to 6 attempts with exponential backoff (2 s, 4 s, … up to 60 s), then the index fails and the index tables are unchanged.
- **The embedding model changes:** cache keys include the model, so old vectors are never mixed with new ones. Search refuses a repository whose `embed_model` differs from the current one.
- **Query of only stopwords or punctuation:** the full-text retriever returns nothing, and vector results are used alone.
- **Unindexed repository passed to `search`:** a clear error, no traceback.
- **Path tricks in the repository:** there is no checkout, so a path is only ever a name in the tree.
  - Symlinks (mode 120000) and submodules are skipped.
  - detect-secrets needs a file on disk: the text goes to a temp file named after the sanitised base name, never the repository path.

## Acceptance tests

| # | Test | Where |
|---|---|---|
| B1 | URL and ref validation; refs that git could read as options never reach git. Fetch from a local git remote: an annotated tag resolves to its commit, a SHA fetches exactly that commit, an unknown ref is a clear error, and nothing is checked out. | `tests/unit/test_clone.py` |
| B2 | File selection: default and per-repository exclusions, symlinks, submodules, binary, non-UTF-8 and oversized files, each skipped with its reason. Blobs read from git are byte-exact (CRLF included) before decoding. | `tests/unit/test_files.py` |
| B3 | Redaction: an AWS key, a password keyword and a private key are redacted, even with an allowlist pragma. The line count is unchanged; clean files are untouched. | `tests/unit/test_redact.py` |
| B4 | Parse: symbols, kinds, qualnames (including `src/` layout and nesting), line ranges with decorators, signatures, docstrings, async functions, and tolerance of syntax errors | `tests/unit/test_parse.py` |
| B5 | Graph: each edge kind. Resolution through local definitions, `self.` methods and base classes, import aliases, relative imports, re-exports and the unique-name fallback. Ambiguous names stay unresolved. | `tests/unit/test_graph.py` |
| B6 | Chunks: every non-blank line covered; long functions split with overlap; class skeletons; header chunks; text-file windows | `tests/unit/test_chunk.py` |
| B7 | Embedding: batch limits; cache hits make no call; a 429 is retried; query vs document input type; wrong dimensions rejected. `llm.embed` and `llm.alias_model` call the proxy correctly (mocked). | `tests/unit/test_embed.py`, `tests/unit/test_llm.py` |
| B8 | Search logic: reciprocal rank fusion, query-to-tsquery conversion, identifier splitting, ranking by distinct file | `tests/unit/test_search.py` |
| B9 | Against the Compose Postgres, with a deterministic fake embedder: migrations match the models, and upgrade and downgrade. Indexing a fixture repository fills every table. Re-indexing the same commit replaces it and is served from the cache; a new commit is stored beside it. A planted fake key is in no table. Hybrid search ranks the expected file first; `--expand` lists callers and callees. | `tests/integration/test_index.py` |
| B10 | `warden index --help` and `warden search --help` work; `search` on an unindexed repository and a failed `index` fail cleanly; `warden migrate` upgrades `DATABASE_URL` | `tests/unit/test_cli.py` |
| B11 | **Milestone done-when:** all three demo repositories indexed. For each of the 10 queries in `evals/datasets/search_smoke.jsonl`, the expected file is among the top 5 distinct files. The queries are committed before the first search run, so they can't be tuned to the results. | `tests/live/test_search_smoke.py` (`live`), run manually |

## Result (2026-12-21)

All three demo repositories were indexed with the real `embed` alias. Embedding cost nothing: 1.16M tokens, inside Voyage's free tokens.

| Repository | Files | Symbols | Calls resolved | Chunks | Secrets redacted | Tokens | Time |
|---|---|---|---|---|---|---|---|
| python-dotenv | 37 | 206 | 44% | 258 | 0 | 45.6K | 15 s |
| httpx | 74 | 1,301 | 43% | 1,352 | 31 | 212K | 41 s |
| fastapi | 472 | 5,919 | 23% | 5,542 | 43 | 900K | 167 s |

Most unresolved calls are correctly unresolved: builtins, outside libraries (pytest, starlette, pydantic), and methods on local variables with more than one candidate.

**B11:** 10 of 10 queries found the expected file in the top 5. The ranks were 1, 1, 2, 1, 1, 3, 1, 1, 1 and 5: top-1 for 7 of 10, mean reciprocal rank 0.80. The weakest was fastapi's `encoders.py`, at rank 5. Search was not tuned to these queries. The ~50 golden questions in M4 and M5 measure Recall@10 properly.
