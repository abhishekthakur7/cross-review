#!/usr/bin/env python3
"""Cross-review one change with two models, each run through Cursor's CLI.

  check    test that both models answer here
  plan     show exactly what would be reviewed; no model is started
  run      hunt, verify, and write report.md and report.json

Exit codes: 0 complete, 2 could not start, 3 finished INCOMPLETE, 130 interrupted.
"""

import argparse
import json
import os
import re
import secrets
import shutil
import signal
import sys
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.dont_write_bytecode = True

import xr_agents as agents  # noqa: E402
import xr_gate as gate  # noqa: E402
import xr_scope as scope  # noqa: E402

SKILL = HERE.parent
MODELS = "claude-opus-5-6-medium,gpt-6.3-astra-high"  # as `cursor-agent --list-models` names them, effort included
RUN_FORMAT = 4  # raise it when hunters, prompts or schemas change in a way an unfinished run cannot mix
STOPPING = (signal.SIGTERM, signal.SIGINT, signal.SIGHUP)
# With --resume, everything else comes from the run being finished.
RESUME_ARGS = {"--resume", "--hunt-minutes", "--verify-minutes", "--total-minutes"}


def say(message):
    print(message, file=sys.stderr, flush=True)


def stop(message, code=2):
    say(f"cross-review: {message}")
    raise SystemExit(code)


def load(path):
    return json.loads(Path(path).read_text("utf-8"))


def save(path, data):
    """Write whole or not at all, so an interrupted run never leaves half a stage behind."""
    path = Path(path)
    part = path.with_name(path.name + ".part")
    part.write_text(json.dumps(data, indent=1, ensure_ascii=True))
    os.replace(part, path)


def prompt(role):
    return "\n".join((SKILL / "prompts" / name).read_text("utf-8") for name in ("shared.md", f"{role}.md"))


# ---------------------------------------------------------------- plan and readiness


def prepare(args, where):
    return scope.prepare(args.repo, where, base=args.base, head=args.head, pr=args.pr, worktree=args.worktree,
                         untracked=args.include_untracked, title=args.title or "", description=args.description or "")


def printable(s):
    """Without control characters, or the invisible ones that reorder or hide the text around them."""
    return re.sub(r"[^\x20-\x7e\u00a0-\u061b\u061d-\u200a\u2010-\u2027\u202f-\u205f\u2070-\ud7ff\ue000-\ufefe\uff00-\ufffd]", "?", str(s))


def flat(s):
    """On one line, so text from elsewhere cannot pass for a line of ours."""
    return re.sub(r"\s+", " ", printable(re.sub(r"\s+", " ", str(s)))).strip()


def show_plan(s, models, mode, out=print, every_file=False):
    out(f"Repository   {printable(s['pr'] or s['repo'])}")
    out(f"Change       {s['merge_base'][:12]} .. {s['head'][:12]}" + (" + uncommitted work" if s["uncommitted_included"] else "")
        + f"  (base: {printable(s['base'])})")
    if s["title"]:
        out(f"Title        {printable(s['title'])}")
    out(f"Size         {len(s['changed_files'])} files, +{s['lines_added']} -{s['lines_removed']}")
    shown = s["changed_files"] if every_file else s["changed_files"][:40]
    for f in shown:
        out(f"  {f['status']:<9}{printable(f['path'])}" + ("  (binary, not reviewable)" if f["binary"] else "")
            + ("  (diff left out for length)" if f["patch_omitted"] else ""))
    if len(shown) < len(s["changed_files"]):
        out(f"  ... and {len(s['changed_files']) - len(shown)} more")
    for w in s["withheld_changes"]:
        out(f"WITHHELD     {printable(w['path'])}: {w['reason']}")
    for n in s["notes"]:
        out(f"NOTE         {printable(n)}")
    out(f"Reviewers    {' and '.join(models)}, through Cursor, in {mode} mode")


def parse_models(value):
    names = [part.strip() for part in value.split(",")]
    for name in names:
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]*", name):
            raise argparse.ArgumentTypeError(f"'{name}' is not a model name")
    if len(names) > 2 or len({n.lower() for n in names}) != len(names):
        raise argparse.ArgumentTypeError("name one model, or two different ones")
    return names


def crew(args):
    """(hunters as {name: (model, role)}, votes each finding needs)."""
    alone, deep = len(args.models) == 1, args.mode == "thorough"
    roles = ("hunt", "specialist") if deep or alone else ("hunt",)
    return {f"{model}-{role}": (model, role) for model in args.models for role in roles}, 2 if deep and not alone else 1


def problems(models):
    with ThreadPoolExecutor(len(models)) as pool:
        return dict(zip(models, pool.map(agents.problem, models)))


def cmd_check(args):
    found = problems(args.models)
    for model, problem in found.items():
        print(f"{model}: {'ready' if problem is None else 'NOT READY: ' + flat(problem)}")
    return 2 if any(found.values()) else 0


def cmd_plan(args):
    where = tempfile.mkdtemp(prefix="cross-review-")
    try:
        show_plan(prepare(args, where), args.models, args.mode, every_file=True)
    finally:
        shutil.rmtree(where, ignore_errors=True)
    return 0


# ---------------------------------------------------------------- run


def hunt(args, s, run, workspace, deadline):
    hunters, _ = crew(args)
    schema = load(SKILL / "schemas" / "findings.json")
    about = {"title": s["title"], "description": s["description"], "changed_files": [f["path"] for f in s["changed_files"]], "leads": s["leads"]}
    reviewable = [f["path"] for f in s["changed_files"] if not f["binary"]]

    def one(name):
        path = run / f"hunt-{name}.json"
        if path.exists():
            say(f"  {name}: reused")
            return name, load(path)
        model, role = hunters[name]
        answer, info = agents.ask(model, prompt(role), about, schema, lambda a: gate.hunt_problem(a, schema, reviewable), deadline=deadline,
                                  workspace=workspace, log=run / "logs" / f"hunt-{name}", timeout=args.hunt_minutes * 60)
        result = {"answer": answer, "stage": {"name": f"hunt {name}", **info}}
        if answer is not None:
            save(path, result)
        say(f"  {name}: " + (f"{len(answer['findings'])} findings" if answer else "FAILED: " + flat(info["problem"])))
        return name, result

    with ThreadPoolExecutor(len(hunters)) as pool:
        return dict(pool.map(one, hunters))


def verify(args, s, run, workspace, candidates, sources, deadline):
    hunters, needed = crew(args)
    schema = load(SKILL / "schemas" / "verdicts.json")
    jobs = []
    for model in args.models:
        # With one vote each, a finding goes to whichever model did not raise it.
        mine = [c for c in candidates if len(args.models) == 1 or needed == 2 or hunters[sources[c["id"]]][0] != model]
        jobs += [(model, n, batch) for n, batch in enumerate(gate.batches(mine), 1)]

    def one(job):
        model, n, batch = job
        name, ids = f"verify-{model}-{n}", [c["id"] for c in batch]
        path = run / f"{name}.json"
        if path.exists():
            say(f"  {name}: reused")
            return load(path)
        data = {"title": s["title"], "description": s["description"], "claims": [gate.as_claim(c) for c in batch]}
        answer, info = agents.ask(model, prompt("verify"), data, schema, lambda a: gate.verify_problem(a, schema, ids), deadline=deadline,
                                  workspace=workspace, log=run / "logs" / name, timeout=args.verify_minutes * 60)
        result = {"reviewer": model, "ids": ids, "answer": answer, "stage": {"name": name, **info}}
        if answer is not None:
            save(path, result)
        say(f"  {name}: " + (f"{len(ids)} claims judged" if answer else "FAILED: " + flat(info["problem"])))
        return result

    if not jobs:
        return []
    with ThreadPoolExecutor(min(4, len(jobs))) as pool:
        return list(pool.map(one, jobs))


def cmd_run(args):
    if args.resume:
        run = Path(args.resume).resolve()
        if not (run / "run.json").is_file():
            stop(f"{run} is not a cross-review run")
        saved = load(run / "run.json")
        if saved.get("format") != RUN_FORMAT:
            stop("that run was started by another version of this skill, so it cannot be finished by this one; start a new run")
        extra = sorted(args.given - RESUME_ARGS)
        if extra:
            stop(f"--resume finishes the run as it was started, so {', '.join(extra)} cannot be combined with it")
        for key, value in saved["args"].items():
            if "--" + key.replace("_", "-") not in args.given:
                setattr(args, key, value)
    else:
        run, saved = None, None

    where = tempfile.mkdtemp(prefix="cross-review-")
    try:
        s = prepare(args, where)
        broken = {model: problem for model, problem in problems(args.models).items() if problem}
        if broken:
            stop("nothing was reviewed, because a model cannot be used here\n" + "\n".join("  " + flat(p) for p in broken.values()))
        workspace = Path(where).resolve() / "workspace"
        if saved:
            if (s["base_tree"], s["head_tree"]) != (saved["base_tree"], saved["head_tree"]):
                stop("the change is different from the one this run started on; start a new run")
        else:
            label = re.sub(r"[^A-Za-z0-9_.-]", "-", "-".join(s["pr"].split("/")[-3:]) or Path(s["repo"]).name) or "repo"
            root = Path(args.out) if args.out else Path(os.environ.get("XDG_CACHE_HOME") or Path.home() / ".cache") / "cross-review"
            run = root.resolve() / f"{label}-{time.strftime('%Y%m%d-%H%M%S')}-{secrets.token_hex(2)}"
            run.mkdir(parents=True, mode=0o700)
            kept = {k: v for k, v in vars(args).items() if k not in ("func", "resume", "command", "given")}
            kept["repo"], kept["pr"] = s["repo"], s["pr"]
            save(run / "run.json", {"format": RUN_FORMAT, "args": kept, "base_tree": s["base_tree"], "head_tree": s["head_tree"]})
        (run / "logs").mkdir(exist_ok=True)
        show_plan(s, args.models, args.mode, say)
        say(f"Run folder   {run}")

        started = time.monotonic()
        deadline = started + args.total_minutes * 60
        _, needed = crew(args)

        say("Hunting")
        hunted = hunt(args, s, run, workspace, deadline)
        stages = [h["stage"] for h in hunted.values()]
        answers = {name: h["answer"] for name, h in hunted.items() if h["answer"]}
        missing = [name for name in hunted if name not in answers]

        # Candidates are fixed once every hunter has answered, so a resumed run cannot lose a late hunter.
        pool_file = run / "candidates.json"
        if pool_file.exists():
            pool = load(pool_file)
        else:
            known = {p for f in s["changed_files"] for p in (f["path"], f["old_path"]) if p}
            candidates, sources = gate.collect(answers, workspace, known)
            pool = {"candidates": candidates, "sources": sources}
            if not missing:
                save(pool_file, pool)

        votes = {}
        if pool["candidates"]:
            say(f"Verifying {len(pool['candidates'])} candidates")
            target = run if not missing else Path(tempfile.mkdtemp(prefix="partial-", dir=run))
            (target / "logs").mkdir(exist_ok=True)
            for r in verify(args, s, target, workspace, pool["candidates"], pool["sources"], deadline):
                stages.append(r["stage"])
                for v in (r["answer"] or {"verdicts": []})["verdicts"]:
                    earlier = r["ids"][:r["ids"].index(v["id"])]
                    votes.setdefault(v["id"], {})[r["reviewer"]] = gate.check_verdict(v, workspace, earlier)

        results = gate.judge(pool["candidates"], pool["sources"], votes, needed)
        reviewable = {f["path"] for f in s["changed_files"] if not f["binary"]}
        examined = {name: sorted(reviewable & gate.opened(a)) for name, a in answers.items()}
        unexamined = sorted(reviewable.difference(*examined.values()))
        complete = not missing and all(st["status"] == "ok" for st in stages)
        report = {
            "complete": complete, "mode": args.mode, "votes_needed": needed,
            "models": args.models,
            "files_opened": {name: len(paths) for name, paths in examined.items()}, "files_reviewable": len(reviewable),
            "scope": {k: v for k, v in s.items() if k != "leads"}, "stages": stages, "unexamined_files": unexamined,
            "seconds": round(time.monotonic() - started), "results": results, "run_folder": str(run),
        }
        save(run / "report.json", report)
        (run / "report.md").write_text(render(report), encoding="utf-8")
        print(run / "report.md")
        return 0 if complete else 3
    finally:
        shutil.rmtree(where, ignore_errors=True)


# ---------------------------------------------------------------- report


def one_line(s):
    """Text on one line with Markdown links, images and HTML disabled, since viewing one could fetch a URL.

    Inside a pair of single backticks nothing is active, so code is left as it is.
    """
    s = re.sub(r"``+", "'", re.sub(r"\s+", " ", printable(s)).strip())
    # A bare address would become a link by itself, so it is shown as code.
    s = re.sub(r"`[^`]+`|(?i:https?://|ftp://|www\.)[^\s`]+", lambda m: m[0] if m[0][0] == "`" else f"`{m[0]}`", s)
    parts = re.split(r"(`[^`]+`)", s)
    return "".join(p if i % 2 else re.sub(r"([\\\[<])", r"\\\1", p.replace("`", "'")) for i, p in enumerate(parts))


def code(s):
    return "`" + re.sub(r"\s+", " ", printable(s)).strip().replace("`", "'") + "`"


def entry(r, both_sides, by_id):
    where = f"{r['file']}:{r['line']}" + (" (before the change)" if r["side"] == "base" else "")
    lines = [f"### {r['severity'] or 'Unrated'}: {one_line(r['title'])}", "", code(where) + ("" if r["location_checked"] else " (line not verified)"), "",
             f"- **Defect:** {one_line(r['defect'])}", f"- **Trigger:** {one_line(r['trigger'])}",
             f"- **Effect:** {one_line(r['effect'])}", f"- **Suggested fix:** {one_line(r['fix'])}"]
    for model, v in r["votes"].items():
        if v["correction"]:
            lines.append(f"- **Correction from {model}:** {one_line(v['correction'])}")
        if not both_sides and gate.stance(v) == "likely":
            lines.append(f"- **{model} could not see this in the code:** {one_line(v['missing'] or v['reasoning'])} It expects the failure: {one_line(v['expected'] or 'no reason given')}")
    if both_sides:
        lines.append(f"- **Why disputed:** {r['reason']}")
        for model, v in r["votes"].items():
            seen = next((e for e in v["evidence"] if e["found"]), None)
            at = f" ({code(seen['file'] + ':' + str(seen['line']))})" if seen else ""
            need = f" Needs: {one_line(v['missing'])}" if v["missing"] else ""
            guess = {"likely": " Expects the failure: ", "unlikely": " Expects no failure: "}.get(gate.stance(v), "")
            guess += one_line(v["expected"] or "no reason given") if guess else ""
            lines.append(f"  - {model} says {v['verdict']}{at}: {one_line(v['reasoning'])}{need}{guess}")
    levels = ", ".join(f"{model} {v['severity']}" for model, v in r["votes"].items())
    lines.append(f"- Found by {r['found_by']}; checked by {', '.join(r['votes']) or 'nobody'}" + (f" ({levels})" if levels else "") + f"; id {r['id']}")
    if r["merged"]:
        lines.append("- The same fix covers:")
        for other in (by_id[i] for i in r["merged"]):
            rests = [one_line(v["missing"]) for v in other["votes"].values() if gate.stance(v) == "likely" and v["missing"]]
            lines.append(f"  - {one_line(other['title'])} ({other['id']})" + (f". Depends on: {' / '.join(rests)}" if rests else ""))
    if r.get("possibly_same_as"):
        lines.append(f"- Possibly the same as: {', '.join(r['possibly_same_as'])}")
    return lines + [""]


def render(report):
    s, results = report["scope"], report["results"]
    by, by_id = {}, {r["id"]: r for r in results}
    for r in results:
        by.setdefault(r["status"], []).append(r)
    out = ["# Cross-review", ""]
    if not report["complete"]:
        out += ["**INCOMPLETE: part of this review did not run. An absence of findings below means little.**", ""]
        out += [f"- {st['name']} failed: {one_line(st['problem'])}" for st in report["stages"] if st["status"] != "ok"]
        out += ["", f"Resume with `run --resume` and {code(report['run_folder'])}.", ""]
    if len(report["models"]) == 1:
        out += ["**One model only.** Its findings were checked by the same model starting fresh, not by a different one.", ""]
    changed = len(s["changed_files"])
    out += [f"{code(s['merge_base'][:12])} to {code(s['head'][:12])}" + (" plus uncommitted work" if s["uncommitted_included"] else "")
            + f": {changed} files, +{s['lines_added']} -{s['lines_removed']}. Mode: {report['mode']}. Reviewers: {', '.join(report['models'])}.", ""]
    if s["pr"]:
        out += [f"Pull request: {code(s['pr'])}", ""]
    out += [f"**{len(by.get('confirmed', []))} confirmed, {len(by.get('likely', []))} likely, {len(by.get('disputed', [])) + len(by.get('unchecked', []))} disputed or unchecked.**", ""]
    out += ["## Confirmed", ""]
    for r in by.get("confirmed", []):
        out += entry(r, False, by_id)
    if not by.get("confirmed"):
        out += ["None.", ""]
    if by.get("likely"):
        out += ["## Likely", "", "The code leads to each of these, but the last step happens outside this repository, in a library, a service or a platform. "
                "Check the expected behaviour before acting.", ""]
        for r in by["likely"]:
            out += entry(r, False, by_id)
    unsettled = by.get("disputed", []) + by.get("unchecked", [])
    if unsettled:
        out += ["## Disputed or unchecked", "", "Not settled. Read the code before acting on these.", ""]
        for r in unsettled:
            out += entry(r, True, by_id)
    for status, heading in (("pre-existing", "There before this change"), ("minor", "Nobody would observe it"),
                            ("refuted", "Refuted")):
        if by.get(status):
            out += [f"## {heading}", ""]
            out += [f"- {code(r['file'] + ':' + str(r['line']))} {one_line(r['title'])} ({r['id']})" for r in by[status]] + [""]
    out += ["## Coverage", ""]
    gaps = [f"- Withheld from reviewers: {code(w['path'])} ({w['reason']})" for w in s["withheld_changes"]]
    gaps += [f"- Binary, not reviewed: {code(f['path'])}" for f in s["changed_files"] if f["binary"]]
    gaps += [f"- No hunter reported opening: {code(p)}" for p in report["unexamined_files"]]
    gaps += [f"- {name} reported opening only {n} of {report['files_reviewable']} changed files" for name, n in report["files_opened"].items()
             if n < report["files_reviewable"]]
    if s["withheld_unchanged_count"]:
        gaps += [f"- {s['withheld_unchanged_count']} unchanged files were also withheld; `report.json` lists them"]
    gaps += [f"- {one_line(n)}" for n in s["notes"]]
    out += gaps or ["Every hunter reported opening every changed file."]
    used = {k: sum(u[k] for st in report["stages"] for u in st["usage"]) for k in ("input_tokens", "cached_tokens", "output_tokens")}
    out += ["", "## Cost", "", f"Tokens: {used['input_tokens']:,} in, {used['cached_tokens']:,} read from cache, {used['output_tokens']:,} out. "
            f"Time: {report['seconds'] // 60} min {report['seconds'] % 60} s.",
            "", "Every candidate, vote and quote is in `report.json`.", ""]
    return "\n".join(out)


# ---------------------------------------------------------------- command line


def positive(value):
    number = float(value)
    if not 0 < number < 10000:
        raise argparse.ArgumentTypeError("must be above zero")
    return number


def parser():
    p = argparse.ArgumentParser(description=__doc__, allow_abbrev=False, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = p.add_subparsers(dest="command", required=True)

    who = argparse.ArgumentParser(add_help=False)
    who.add_argument("--models", type=parse_models, default=MODELS, metavar="A[,B]",
                     help="one or two models, as `cursor-agent --list-models` names them (default: %(default)s)")

    change = argparse.ArgumentParser(add_help=False)
    change.add_argument("--repo", default=".", help="path inside the checkout (default: here)")
    change.add_argument("--base", help="branch or commit to compare with (default: the remote's default branch)")
    change.add_argument("--head", help="branch or commit to review (default: HEAD)")
    change.add_argument("--pr", metavar="LINK", help="review this GitHub pull request instead, given as a link, or as a number inside its checkout")
    change.add_argument("--worktree", action="store_true", help="include uncommitted changes to tracked files")
    change.add_argument("--include-untracked", action="store_true", help="with --worktree, also include new files")
    change.add_argument("--title", help="what the change is for, in a line")
    change.add_argument("--description", help="more about the intent")
    change.add_argument("--mode", choices=("thorough", "quick"), default="thorough",
                        help="thorough (default): each model hunts twice, and both check everything. quick: each hunts once and checks the other")

    sub.add_parser("check", parents=[who], allow_abbrev=False).set_defaults(func=cmd_check)
    sub.add_parser("plan", parents=[change, who], allow_abbrev=False).set_defaults(func=cmd_plan)
    r = sub.add_parser("run", parents=[change, who], allow_abbrev=False)
    r.set_defaults(func=cmd_run)
    r.add_argument("--hunt-minutes", type=positive, default=45)
    r.add_argument("--verify-minutes", type=positive, default=30)
    r.add_argument("--total-minutes", type=positive, default=120)
    r.add_argument("--out", help="folder for run folders (default: ~/.cache/cross-review)")
    r.add_argument("--resume", metavar="RUN_FOLDER", help="finish an incomplete run, reusing the stages that worked")
    return p


def main(argv=None):
    os.umask(0o077)
    argv = sys.argv[1:] if argv is None else argv
    args = parser().parse_args(argv)
    args.given = {a.split("=", 1)[0] for a in argv if a.startswith("--")}

    def interrupted(signum, frame):
        # Stop the reviewers first: leaving the thread pool waits for them.
        for s in STOPPING:
            signal.signal(s, signal.SIG_IGN)
        agents.stop_all()
        raise KeyboardInterrupt

    for s in STOPPING:
        if signal.getsignal(s) != signal.SIG_IGN:  # nohup asks for hang-ups to be ignored
            signal.signal(s, interrupted)
    try:
        return args.func(args)
    except scope.ScopeError as e:
        stop(flat(e))
    except KeyboardInterrupt:
        stop("interrupted; finished stages were kept and can be resumed", 130)


if __name__ == "__main__":
    sys.exit(main())
