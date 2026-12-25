# cross-review

An agent skill that has two AI models review the same change, and reports a finding only after a fresh check of the code backs it up.

One model reviewing alone tends to report things that turn out not to be bugs. Here, finding and checking are separate jobs:

1. **Hunt.** Each model looks for defects on its own.
2. **Check.** Fresh reviewers, who aren't told who found what, go back to the code for each finding. They must quote the lines that prove it or rule it out, and the script confirms that those quotes really are in the files.
3. **Report.** You get one report, with the findings sorted by severity and by how well they held up.

Both models run through the [Cursor CLI](https://cursor.com/cli), by default **Claude Opus 5.6 (medium)** and **GPT-6.3 Astra (high)**.

## Install

You need Python 3.9 or later, git, and:

- the Cursor CLI, logged in with `cursor-agent login`, on an account that can use both models
- the [GitHub CLI](https://cli.github.com), logged in with `gh auth login`, to review pull requests

Clone the repository, then link the skill into the folders your agents read:

```bash
git clone https://github.com/abhishekthakur7/cross-review.git && cd cross-review
```

```bash
mkdir -p ~/.agents/skills && ln -s "$PWD/skills/cross-review" ~/.agents/skills/cross-review
```

```bash
mkdir -p ~/.claude/skills && ln -s "$PWD/skills/cross-review" ~/.claude/skills/cross-review
```

Check that both models answer:

```bash
python3 -I ~/.agents/skills/cross-review/scripts/cross_review.py check
```

## Use

Ask your agent:

- `/cross-review review PR https://github.com/owner/repo/pull/123`
- `/cross-review review this branch against main`
- `/cross-review review my uncommitted changes`

A pull request link works from any folder. The agent shows you what will be reviewed, runs the review, and goes through the report with you. Your agent may ask you to approve the command first.

You can also run the script yourself:

```bash
python3 -I ~/.agents/skills/cross-review/scripts/cross_review.py run --pr https://github.com/owner/repo/pull/123
```

It prints the path of the report when it finishes. Use `plan` in place of `run` to see what would be reviewed without starting a review.

| Option | What it does |
|---|---|
| `--pr <link>` | Review a GitHub pull request |
| `--base <ref>` | Compare the current branch with this, instead of the default branch |
| `--worktree` | Include uncommitted changes. Add `--include-untracked` for new files |
| `--mode quick` | Each model hunts once and checks the other's findings. By default each hunts twice, and both check everything |
| `--models <a>,<b>` | Use other models, by their names in `cursor-agent --list-models` |
| `--resume <run folder>` | Finish a review that was cut short, keeping the parts that worked |

A review can run for up to two hours on a large change. There is no spending limit: it uses your Cursor plan, and the report ends with the tokens used.

## Reading the report

- **Confirmed:** the checkers proved it with code from the repository.
- **Likely:** the code leads there, but the last step happens in a library, service or platform outside the repository. The report says what behaviour it depends on, so you can check that.
- **Disputed:** the checkers disagree, or the code doesn't settle it. Both sides are shown.

Findings that were refuted, that existed before the change, or that nobody would notice are listed by title only.

## Good to know

- **It never edits your code or posts anything.** Reviewers work on a temporary copy that is deleted afterwards, in Cursor's read-only ask mode.
- **That mode isn't a sandbox.** Reviewers can read other files on your computer, and your own Cursor rules, hooks and MCP servers still load. Text hidden in a change could try to take advantage of that, so think twice before reviewing code from people you don't trust.
- **Your code goes to Cursor and the makers of the models you choose.**
- **Files that look like secrets are withheld** by name (`.env`, private keys, cloud credentials and similar) and listed in the report. A secret inside an ordinary file is not detected.
- **Reports and logs stay in `~/.cache/cross-review`** until you delete them. Cursor also keeps its own chat history.

## Credits

The design draws on [dennisimoo/cross-review](https://github.com/dennisimoo/cross-review) (MIT). The prompts and code here were written from scratch.
