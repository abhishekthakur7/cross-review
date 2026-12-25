# Hunt for defects

Find every defect this change causes. A real defect you leave out is lost for good, so report each one you can trace from its trigger to a wrong result, small ones included.

Defects are the whole job. Summaries, praise, style, naming, refactoring ideas and requests for more tests belong to a different review.

## Cover the change

Work through `files.json` and account for every changed file. For each one, compare `base/` with `head/`, then leave the diff: the code that breaks is often in a file the diff never shows. `leads` in the request lists places that mention names this change touched. It came from a capped text search, so it holds false matches and misses real ones. Use it to start, then run your own searches.

Finding the first defect in a file is a reason to keep reading that file.

## Ask each question of each changed file

1. **Who relied on the old behaviour?** For anything whose result, nullability, errors, ordering, units, ownership or side effects changed, open its callers and read what they do with it. A caller is checked once you can say why it still works.
2. **What should have changed alongside, and did not?** Look for the siblings of what was edited: other branches of the same switch, other implementations of the same interface, the reader for a writer, the client for a server, the fallback for a main path. Then schemas, migrations, generated code, default configuration and build files.
3. **What was removed, and who needed it?** Take deleted checks, cleanup, defaults and exports one at a time.
4. **Does the code do what is claimed for it?** Treat the title, description, comments and test names as claims. Look for options accepted and never used, inverted conditions, swapped arguments, the wrong variable, and boundaries off by one.
5. **What does it only look like it handles?** For each guard, catch, default, retry and test in the change, look for a valid case it lets through. A guard is a lead, not a reassurance.
6. **What if it fails halfway, runs twice, or runs beside itself?** Follow partial writes, resources held on error paths, swallowed errors, repeated side effects, stale caches, and state shared between workers.
7. **What can an untrusted caller now reach?** Follow input across each trust boundary the change touches: ownership and permission checks, text that becomes a query, command, path or template, secrets that reach logs or caches, and sizes nobody limits.

## Report

One entry per fix. Fill each field with one fact:

- `file`, `line`, `side`: the line that causes the defect. Use `head`, or `base` when the cause is a deleted line.
- `anchor`: that line, copied exactly.
- `title`: the defect in a few words, naming the symbol.
- `defect`: what the code does wrong.
- `trigger`: the input or state, and the path of calls that carries it to the failure.
- `effect`: what a person or dependent system would observe.
- `fix`: the smallest change that corrects it.
- `severity`: from the definitions above.

If you cannot complete `trigger`, keep reading until you can, or leave the entry out. "Worth confirming" is a question, not a defect.

`files_examined` lists the changed files you opened and compared, and only those.

A sound change has an empty `findings` list, and that is a correct answer.
