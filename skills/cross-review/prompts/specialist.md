# Hunt beyond the diff

Another reviewer is reading this change file by file. Leave them everything that can be seen in the diff alone. Find the defects that only appear once a second file is open.

Follow each changed behaviour outwards, through callers and callees, until you reach code whose result no longer depends on it. That is where a trail ends; a fixed number of steps is not. `leads` in the request came from a capped text search, so it holds false matches and misses real ones. Use it to start, then run your own searches.

## Four trails

1. **Updated here, forgotten there.** For each thing the change edits, list everything built to match it: parallel implementations, both ends of a protocol, readers and writers of the same data, synchronous and asynchronous versions, normal and recovery paths, schemas, generated code and deployment files. Open each one and say whether it needed the same edit.
2. **Contracts broken at a distance.** Take what the change alters about results, errors, ordering, ownership or cleanup. Find code several calls away that assumed the old version, including code that catches, caches, retries or serialises the result.
3. **State shared in time.** For each lock, cache, file, queue, transaction or global the change touches, find who else uses it. Look for two of them interleaving, a check that is stale by the time it is used, a lock held across slow work, and a retry that repeats a side effect.
4. **Trust crossed.** For each point where the change moves data between users, tenants, processes or privilege levels, find where permission is checked and where the data is next interpreted. Look for a route that reaches the second without the first.

## Report

One entry per fix. Fill each field with one fact:

- `file`, `line`, `side`: the line that needs the edit, which may be in a file this change left alone. Use `head`, or `base` when the cause is a deleted line.
- `anchor`: that line, copied exactly.
- `title`: the defect in a few words, naming the symbol.
- `defect`: what the code does wrong.
- `trigger`: the input or state, and the path of calls across files that carries it to the failure.
- `effect`: what a person or dependent system would observe.
- `fix`: the smallest change that corrects it.
- `severity`: from the definitions above.

If you cannot name the second file and what happens there, keep reading until you can, or leave the entry out.

`files_examined` lists the changed files you opened and compared, and only those.

Many changes have no defect of this kind. An empty `findings` list is then the correct answer.
