# Japanese Tutor

A Japanese tutor built around your textbook and your learning history. Codex plans
lessons, creates practice activities, and responds to your answers. Python handles
the parts that need to be reliable: textbook sources, curriculum boundaries,
validated learning records, and progress derived from those records.

You work with the tutor by talking to Codex in this repository. The included skills
guide textbook preparation and teaching, while Codex uses the supporting tools to
manage the data.

## What it does

- **Keeps teaching tied to the textbook.** Curriculum content carries document,
  page, and section references so explanations can be checked against their source.
- **Preserves Japanese notation.** PDF import reconstructs furigana, vocabulary
  tables, readings, and pitch accent notation, keeping lexical pitch separate from
  sentence intonation.
- **Creates practice as the lesson unfolds.** Activities can combine several
  concepts and adapt to actual answers. Textbook exercises provide examples of
  training goals; generated activities do not become a reusable question bank.
- **Records what the learner actually demonstrates.** Recognition, recall, and
  usage are tracked separately. Corrections and retractions preserve the evidence
  history, and derived state can be rebuilt.
- **Respects the learner's course scope.** Learned lessons, current focus, and
  allowed extensions are explicit settings, rather than guesses based on scores.

## Getting started

### 1. Open the repository in Codex

Start a conversation with Codex in this project. Textbook preparation and lessons
happen through that conversation; Codex runs the underlying tools for you.

### 2. Ask Codex to prepare your textbook

Place your textbook PDFs in `materials/` and tell Codex which files and lessons to
prepare. For example:

> Convert the lesson 5 textbook PDF in `materials/` into curriculum for the tutor.
> Check the extraction against the source and show me anything that needs review.

Codex imports the PDF, checks reported issues, and uses the
[`japanese-curriculum-extract` skill](.agents/skills/japanese-curriculum-extract/SKILL.md)
to organize vocabulary, teaching topics, dialogues, and exercise goals. The
[`japanese-curriculum-verify` skill](.agents/skills/japanese-curriculum-verify/SKILL.md)
checks the result against the source in an independent context. If a fresh context
is unavailable, verification stays pending until that review can happen.

Codex presents the result for your approval before building the curriculum
database, following the
[release workflow](.agents/skills/japanese-curriculum-extract/references/release.md).
You review the findings and approve the curriculum in conversation. Codex handles
the build and preserves existing learner records.

### 3. Start a lesson

Once your curriculum is ready, tell Codex what you want to study:

> Use $japanese-tutor to help me practice lesson 5. I've already studied this lesson;
> focus on vocabulary recall and using it in short conversations.

You can also ask to resume practice, review older lessons, or change your focus:

> Continue our previous lesson and include some review of vocabulary I struggled with.

### What stays local

The repository includes the application, schemas, SQL definitions, Codex skills,
reviewed source corrections, and tests. Textbook PDFs in `materials/`, generated
artifacts in `data/generated/`, and SQLite databases are ignored by Git. A fresh
clone needs your local textbooks and a reviewed curriculum before teaching can begin.

## Study with Codex

Follow the [teaching protocol](TUTOR.md) to start or resume a lesson.
Use `jt tutor open 8 --timing` to fetch the protocol, a complete lesson, source
references, learner state and visible pending work in one call. Omit the number
for review. Use `jt tutor open '{"lesson":8,"vocabulary":false}'` for core topics.
The original `lesson`, `start` and `resume` commands remain available.
Codex creates practice within the learner's configured scope. If no usable
scope is configured, Codex asks which imported lesson to study.

Routine sets contain three independent tasks, including dialogue prompts.
First instruction, targeted correction, retries and interactive role-play can
use a single task. Ordinary practice then returns to three. Answers and hidden rubrics
stay private until the learner's first attempt. Hints, retries, explanations, and
skips are handled according to what the learner actually submits.

Codex gives feedback as soon as it has assessed your answers. The `jt tutor submit`
command can save a whole set and register the next Codex-authored set in one call.
Only one pending set is kept across restarts. Its short IDs and shared settings
carry over to follow-ups. The service clears the draft when the session ends.
Routine teaching needs no temporary scripts or submission files. The older
evidence import command remains available for maintenance.

Validated services save assessed attempts and update derived state. A skipped
activity creates no ability evidence, and a text answer cannot establish listening,
pronunciation, or pitch ability.

Tell Codex when you want to change your preferences, mark lessons as already
studied, or focus on a new topic. It records those choices explicitly and uses them
to guide practice. You can ask it to explain a mistake, give a hint, skip an
activity, or summarize what your recent answers show.

## Displaying questions without a second generation

Chat normally requires an assistant response after a tool call. For a separate
local display, run `jt tutor watch` in another terminal once and tell Codex you
are using it. Continue answering in chat. The terminal immediately shows current
work and displays new sets and hints after commit. Stop with Ctrl+C and tell
Codex to resume in-chat presentation. The watcher checks SQLite's data version
every 250 ms on a read-only connection. It never writes evidence, calls a model
or starts a network service. A chat host may still generate a short confirmation.

For an integrated client, pass `--display` to `present` or `submit`. On success,
render the receipt's optional `display` as plain text, once per `turn`. Only
that field is for direct learner display. A client can end the turn there,
without sending the receipt back to a model for rewriting. A streaming
`--feedback-first` event is provisional. Always wait for the receipt before
displaying the new set. On an uncertain write, replay the identical request.
The display option does not change request identity or create a question archive.

## Local performance analysis

```sh
jt tutor open 8 --timing
jt timing --summary
jt timing --date 2026-12-27
jt timing --trace path/to/rollout.jsonl
```

### Measuring tutor commands

The teaching protocol opts into `--timing`. Standalone CLI calls are untimed by
default. Set `JT_TIMING=1` to enable it for a shell. Each timed command emits one
`jt_timing` JSON line on stderr after its normal stdout response. No extra tool
call, learner record or timing file is required. The local timestamp has a UTC
offset. Phase durations use a monotonic clock and are in milliseconds.

| Metric | Interval |
| --- | --- |
| `total_ms` | Tutor handler entry through flushing the response, excluding process startup, Typer dispatch and the timing line itself |
| `setup_ms`, `parse_ms` | Service setup and request parsing, including stdin if used |
| `query_ms` | Context retrieval or current-turn source verification |
| `transaction_open_ms` | Request digest, write lock acquisition and current draft load |
| `assessment_ms` | Converting the supplied judgments into validated evidence |
| `feedback_ms`, `feedback_at_ms` | With `submit --feedback-first`, the callback duration and elapsed time to its flush. The latter is a milestone, not an additional phase |
| `prepare_next_ms` | Compiling and validating the supplied tasks or preparing retries |
| `commit_ms` | Evidence writes, projection, draft replacement and transaction exit including SQLite commit |
| `output_ms` | Encoding and flushing the final response |

Unexecuted phases are omitted. Only the receipt confirms a save. Failed commands
and replays have separate diagnostics. Do not mix stderr into a JSON reader.

### Analyzing host time

`jt timing` reads completed turns in this project's Codex session files under
`$CODEX_HOME/sessions/YYYY/MM/DD` (default `~/.codex/sessions`). Choose the local
session start date, today by default. A resumed conversation may be in an earlier
folder. Use `--trace` to select one session. The report goes to stdout and contains
timings, counts and model identifiers. It omits prompts, answers, checks and tool
arguments. The original host logs can contain private text. Keep them local.

- `total_ms` and `first_token_ms` come from host task completion. Other offsets
  use the logged turn start. `user_to_commentary_ms` measures from the user event
  to the first commentary start. On a routine answer this approximates time to
  feedback. Commentary on an opening turn can be a progress update. These events
  cannot establish when a client rendered the text.
- `model_calls` gives the estimated interval from turn start or previous tool
  return to the next tool request or final message completion. It includes host
  scheduling, transport and model generation. The estimate requires serial
  paired tools and matching response usage records. Missing or ambiguous data
  yields null. Token counts are per response.
- `tool_ms` covers tool requests through their returns. Nested `commands` include
  shell execution, with `cli` phases when the host captured the timing line.
  Avoid adding these nested times to tool time. Older sessions lack CLI phases.
- `--summary` groups medians by operation sequence, model, number of saved
  responses and registered next items. Failed commands and detected replays are
  excluded. Compare groups with matching counts, e.g. three saved and three next.
  A skipped response reduces the saved count. Missing measurements are omitted.

## How the pieces fit together

```text
Local textbook PDF
  → Japanese-aware document + source review
  → Semantic extraction + independent verification + human approval
  → curriculum.db → textbook retrieval
                           ↓
                       Codex tutor
                           ↓
                    Learner attempts
                           ↓
              learner.db → derived state + review candidates
                           ↓
                    Further practice
```

Curriculum is rebuildable. Learner evidence is independently portable. The program
returns context and review candidates; Codex decides how to teach next.

| Path | Purpose |
| --- | --- |
| [`.agents/skills/`](.agents/skills/) | Teaching, extraction, and verification workflows |
| [`src/japanese_tutor/`](src/japanese_tutor/) | CLI, import pipeline, schemas, repositories, and tutor contracts |
| [`sql/`](sql/) | Separate curriculum and learner database schemas |
| [`data/corrections/`](data/corrections/) | Source-bound repairs and reviewed textbook conventions |
| [`fixtures/golden/lesson_05/`](fixtures/golden/lesson_05/) | Focused lesson 5 regression fixture |
| [`tests/`](tests/) | Import, curriculum, learner evidence, CLI, and tutor contract tests |
| [`AGENTS.md`](AGENTS.md) | Architecture invariants for work in this repository |

## Development

The package requires Python 3.12 (`>=3.12,<3.13`). With the development dependencies
available, run checks from the repository root:

```sh
python -m pytest
python -m ruff check .
```

The tests include synthetic PDFs. Some lesson 5 regression checks require local
textbook or generated artifacts and skip when those inputs are absent.

## License

[MIT](LICENSE).
