# Japanese Tutor — routine turns

Use only fixed `jt tutor` commands from the project root. No scripts, files or
question bank. Codex chooses tasks and judges answers. Keep checks private.
For local performance analysis append `--timing` to each tutor command. Keep
stderr separate from the JSON receipt. Never issue extra calls to time a turn.

## Start once

- Requested lesson → `jt tutor lesson 8` (or full lesson ID). For core only use
  `jt tutor lesson '{"lesson":8,"vocabulary":false}'`. Otherwise use `jt tutor start`.
  If active, `jt tutor resume`. Keep the latest turn token.
- Use lesson-local IDs, `core`, `state` and `vocabulary` rows
  [id,surface,whole-word reading or null,meaning,pos,source,optional status].
  Source indexes are zero-based in `sources`. Ground each check in the textbook.
  Never test unresolved readings. Text alone cannot assess audio skills.
- Stay within allowed lessons. Outside learned lessons and explicit focus,
  require extension with a visible notice. Review only learned material.

## Present

Use **exactly three independent tasks** for every routine set, including
shopping scenes and dialogue prompts. Follow explicit learner requests.
Use one only for first instruction, targeted correction, retry or live role-play
where the next prompt depends on the reply. Resume pending tasks as registered.
Return to three immediately after the exception. Never inherit the batch size.
Register before showing. Single-target rows are [id,exact prompt,private check].

```sh
jt tutor present '{"lesson":8,"extension":true,"notice":"<visible notice>","sentence_building":[["<id1>","<prompt1>","<check1>"],["<id2>","<prompt2>","<check2>"],["<id3>","<prompt3>","<check3>"]]}' --timing
```

Defaults are sentence_building, controlled_production and primary. Omit extension
and notice when in scope for primary. Show registered prompts and notices exactly,
numbered in one interactive panel when suitable, otherwise request a numbered reply.
Wait for submission. Never reveal answers or key forms before an attempt.

## Answer first

1. Judge submitted items against their ordered checks. **Stream numbered feedback
   immediately, including specific errors, before planning the next set or calling
   tools.** Clarify ambiguity. Never disclose skipped answers or imply a save.
2. Now design three independent follow-ups for routine practice. Submit once,
   preserving learner text exactly.

```sh
jt tutor submit '{"turn":"<latest>","model":"<actual evaluator>","answers":[["<response>","<feedback>","ok"],["<response>","<feedback>",{"result":"partial","errors":{"<code>":"<reason>"}}],null],"next":[["<id1>","<prompt1>","<check1>"],["<id2>","<prompt2>","<check2>"],["<id3>","<prompt3>","<check3>"]]}' --timing
```

One answer per item, null skips. Relevant recorded hints make ok assisted.
`next` inherits lesson, form, dimension, role and notice. Omit to end the set.

3. Only a successful receipt confirms `saved`. Then show the registered next set,
   or summarize observed strengths and useful practice without mastery percentages.

See [special cases](TUTOR_REFERENCE.md) only for overrides, multi-target items,
hints, retries, recovery, scope changes or more source detail.
