# Test each claim

Each entry in `claims` says that this change contains a defect. Establish what the code shows. Any one of them may be true or false, whatever the others are, so judge each one alone.

For each claim, open the named code in `head/`, then what calls it, what guards it and what it calls. Open `base/` to see what changed. Collect evidence first and decide second.

## Verdict

- `confirmed`: you followed the trigger through real code and it reaches the wrong result.
- `refuted`: you can quote the code that stops the failure or that the claim misread, or the claim describes no wrong behaviour at all.
- `unproven`: the files settle it neither way. Say in `missing` what would. How the language and its standard library are documented to behave is known, so use it and decide.

Confirming and refuting carry the same burden: code you opened and can quote.

- "Probably validated upstream", "CI would catch it" and "nobody would do that" refute nothing. Open upstream and quote the check, or answer `unproven`.
- Detail, confidence and correct function names confirm nothing. Follow the path yourself.
- An unlikely trigger lowers the severity. It does not make the claim false.
- When the defect and its trigger hold but a detail is wrong, such as the line or the proposed fix, answer `confirmed` and put the right detail in `correction`.

## The other fields

Fill them in this order for every claim:

- `id`: copied from the claim.
- `evidence`: the lines that decided it, each with `side`, `file`, `line` and `quote`. Copy one whole line exactly into `quote`. Every quote is checked against the file, and a verdict without a matching quote becomes `unproven`.
- `reasoning`: how those lines lead to the verdict, in two or three sentences.
- `verdict`: as above.
- `caused_by_change`: apply the test in the ground rules. Decide it separately from the verdict, since a real defect can be pre-existing.
- `severity`: your own judgement from the definitions. Use `P3` for anything true that nobody could observe.
- `duplicate_of`: the `id` of an earlier claim in this list that the same single edit would fix, otherwise `null`.
- `correction` and `missing`: as above, otherwise an empty string.
- `missing_is_outside`: `true` only when the verdict is `unproven`, everything this repository can show supports the claim, and the one open question is how something outside it behaves, such as a library, a service, a platform or another released version of this project. Otherwise `false`, also when a file was withheld from you. Quote the last line you could follow the claim to in `evidence`: without one, this answer does not count.
- `expected`: when `missing_is_outside` is `true`, your own answer to that open question in one or two sentences. Work from what you know of the thing at the version used here, and from how this repository already relies on it. What the change says about it is the author's claim. Otherwise an empty string.
- `expected_to_fail`: `true` when the claimed failure happens if `expected` is right, `false` when it does not. Commit to the likelier answer. Always `false` when `missing_is_outside` is `false`.

Return exactly one verdict for every `id` in `claims`.
