# Name-search test harness

Measures whether search finds a document by its name: a product code that is only in a manual's title, file
name or folder, never in its text. The public retrieval benchmarks have no such identifiers, so the corpus is
generated. Nothing generated is committed; the same seed gives the same corpus.

| Script | What it does |
| --- | --- |
| `gen_corpus.py` | Writes `corpus.zip`, `cases.json` (the questions) and `manifest.json` (every document) |
| `run_retrieval.py` | Asks the questions through `POST /api/sources/<id>/search` and reports per group |
| `run_answers.py` | Asks about 40 of them through a classic and an agentic agent (`POST /api/answer`) and checks the answers by their values |
| `scale.py` | Times the name lookup on a throwaway source of 100,000 documents and 300,000 chunks |

## The corpus

- Product manuals in families of 50. The manuals of a family share one text; each product has its own
  tightening torque, reset time and six-digit service PIN, unique in the corpus. A right result is a string
  check.
- The code is in one place only, by turns: the HTML `<title>` (`library/doc-000123.html`), the file name
  (`files/X1241241.md`) or the folder (`manuals/X1241241/setup.md`). The generator asserts that no code is in
  any text.
- Near-miss triples (`X1241241`, `X12412410`, `X1241242`), hyphenated codes (`KD-4410-B`), and codes that hold
  a year or a voltage as part of a longer code (`X2019118`, `KD-1230-V`).
- One manual for three products with their codes in a table in its text, and ten general documents (warranty,
  returns, safety and so on) with no codes.

## The questions

| Group | Questions | Passes when |
| --- | --- | --- |
| `title`, `filename`, `folder` | 20 each | The right manual is in the top k |
| `variant` (`X-1241241`, `x1241241`, `KD4410B`) | 10 | Same |
| `near_miss` | 10 | The right manual is in the top k and every result marked `name_match` is its own (the automatic run needs at least one); with the explicit filter, nothing but the code's substring matches comes back |
| `absent` (a product the corpus does not have) | 10 | No result is marked `name_match`; with the explicit filter, no result and `matched_documents` 0 |
| `body_code` (the three-product manual) | 3 | The manual is in the top k. The explicit filter finds no document by that name, so it fails there by design |
| `general` | 10 | The right document is in the top k, and `compare` finds the results identical with the lookup on and off |
| `year_voltage` (a year or a voltage in the question) | 10 | Same |
| `follow_up` | 10 | Answer run only: the retrieval test takes no chat history |

Questions that name a product go in pairs. One has the bare code ("How do I set up X1241241?"): it says
nothing about the family, so a plain search lands on any manual. The other also names the kind of device ("How
do I set up the circulation pump X1241241?"): a plain search lands in the family, on a sibling manual. The
report counts both kinds of wrong top hit.

Compare a value from `cases.json` with no digit or point before it and no digit after it (`manifest.json` has
the pattern): `12.5` is not `112.55`.

## Commands

Run them from the repository root with the backend's virtual environment. Keep `--out` outside the repository.

```bash
# 1. Generate (500 manuals to try the setup, the default 2,000 for the numbers).
python scripts/qa/name_search/gen_corpus.py --manuals 500 --out ~/name-search/500
python scripts/qa/name_search/gen_corpus.py --out ~/name-search/2000

# 2. Upload as one source, to a stack that is not your dev database, with a worker running and graph
#    building off. The answer holds the source id and the task id.
curl -F user=local -F name=name-search-2000 -F file=@$HOME/name-search/2000/corpus.zip \
  http://127.0.0.1:7094/api/upload
curl "http://127.0.0.1:7094/api/task_status?task_id=<task_id>"

# 3. Check the catalog before trusting a number: one row per file, and the code where its placement puts it.
#    select count(*) from source_documents where source_id = '<id>';
#    select path, filename, title from source_documents where source_id = '<id>' and path like 'library/%' limit 3;

# 4. Baseline: the server runs with RETRIEVAL_NAME_LOOKUP_ENABLED=false.
python scripts/qa/name_search/run_retrieval.py baseline --api http://127.0.0.1:7094 \
  --source <id> --corpus ~/name-search/2000 --out ~/name-search/results/baseline.json

# 5. Explicit filter: filter.name_contains is the code.
python scripts/qa/name_search/run_retrieval.py explicit --api http://127.0.0.1:7094 \
  --source <id> --corpus ~/name-search/2000 --out ~/name-search/results/explicit.json

# 6. Automatic: restart the server with RETRIEVAL_NAME_LOOKUP_ENABLED=true, then
python scripts/qa/name_search/run_retrieval.py automatic --api http://127.0.0.1:7094 \
  --source <id> --corpus ~/name-search/2000 --out ~/name-search/results/automatic.json

# 7. The lookup must not change a question that names nothing.
python scripts/qa/name_search/run_retrieval.py compare \
  ~/name-search/results/baseline.json ~/name-search/results/automatic.json
```

Under its table a run prints the two rules about name matches with their counts: for `near_miss`, how many
results are marked `name_match` and how many of those are not the asked product's manual; for `absent`, how
many results are marked and, with the explicit filter, for how many questions `matched_documents` is 0. A name
that matches more than 200 documents is refused with 400; the run counts it as that outcome, not as an error.

`run_retrieval.py` uses the source's saved retrieval config. `--k 10` and `--retriever hybrid` test another
number of chunks or another retriever without saving it; `--only title,near_miss-03` runs some groups or
questions; `--token` (or `DOCSGPT_TOKEN`) is the bearer token of an instance with authentication on.

Each run prints a Markdown table and writes a JSON file with every question's hits. The latency columns are
the server's own `latency_ms` (retrieval only); the JSON also has the time each request took from the client.
`compare` exits 1 when a question of the compared groups differs.

## Answers

```bash
python scripts/qa/name_search/run_answers.py --api http://127.0.0.1:7094 \
  --source <id> --corpus ~/name-search/2000 --out ~/name-search/results/answers.json
```

It creates a `classic` and an `agentic` agent on the source, asks each about 40 questions (6 per placement, 3
variants, 3 near misses, 2 absent products, 2 general, 2 with a year or a voltage, and the 10 follow-ups) and
deletes the agents again (`--keep-agents` leaves them). It needs a real model: the instance's default answers
unless `--model <id>` names another. That is about 80 model turns, more for the agentic agent's tool calls.

An answer passes by strings: it holds the asked product's value and no other product's (an absent product: no
product's value at all; a general question: its fact and no product's value). The table also counts the right
value beside another product's, only another product's values, and no value. A follow-up is sent with a first
turn as chat history that names the product and gives none of its values, so the answer has to come from the
right manual. For the agentic agent the last column counts the answers where the model passed `name_contains`
to the search tool; the JSON has every search call and every answer's text.

`--only folder,follow_up-03` asks some groups or questions, `--all` asks every question, `--agents classic`
asks one agent. The run stops when five requests in a row fail, and says what the last one answered.

## Scale

```bash
# The test database, named explicitly. The script refuses a database called docsgpt.
export NAME_SEARCH_DSN=postgresql://<user>:<password>@localhost:5432/docsgpt_namesearch

python scripts/qa/name_search/scale.py --build      # about a minute, 1.4 GB
python scripts/qa/name_search/scale.py --api http://127.0.0.1:7094 --label lookup-on \
  --out ~/name-search/results/scale-lookup-on.json
python scripts/qa/name_search/scale.py --trigram    # the same conditions over a temporary trigram index
python scripts/qa/name_search/scale.py --clean
```

`--build` writes the source by SQL (id `02820a19-4585-552a-816c-28e82c3a9bad`, owner `local`): random vectors,
the catalog marked as covering every chunk, the code by turns only in the title, the file name or a folder,
five documents that share one code, and "Installation Manual" in a third of the titles, so `manual` matches
more than 200 documents.

Without `--build` or `--clean` it times, 50 runs each, the product's own functions on that source: the
filter's catalog query for a unique code, the shared code, `manual` and an absent code, and the automatic
lookup's catalog query for a question with one code-like term and with five. Run it with the same settings as
the stack (`DOCSGPT_ENV_FILE`), since it imports `docsgpt`; the database it reads is always `--dsn`. The limit
is 50 ms at p95 for one term, and the exit code is 1 when a one-term query is over it.

With `--api` it also times whole retrieval-test calls. Whether the automatic lookup runs is the server's
setting, so time once with `RETRIEVAL_NAME_LOOKUP_ENABLED` on and once off and compare the row "question
naming the unique code". The source has no vector index and its vectors are random, so a search with no
filter reads all 300,000 chunks: read the difference between the two runs, not the totals.

`--trigram` creates a `pg_trgm` GIN index on the catalog's normalized names in the test database, times the
conditions written as `LIKE` over it, and drops it. The product's condition (`strpos`, the separators as a
bind parameter) cannot use such an index as written, so these rows show what an index and a changed
condition would buy together.
