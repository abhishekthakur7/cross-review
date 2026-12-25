"""Decide what the verdicts add up to. No model is involved, and nothing is dropped unrecorded."""

import random
import re
import secrets
from pathlib import Path

from xr_scope import disk_path

LEVELS = ("P0", "P1", "P2", "P3")


def squash(s):
    return re.sub(r"\s+", " ", s).strip()


def find_line(workspace, side, path, quote, near):
    """Line number of `quote` in a workspace file, closest to `near`; None when it is not there."""
    wanted = squash(quote)
    if len(wanted.replace(" ", "")) < 3 or not path or path.startswith("/") or ".." in path.split("/"):
        return None
    lines = None
    # `base/` holds changed files only; any other file is the same on both sides.
    for folder in ((side, "head") if side == "base" else ("head",)):
        try:
            lines = Path(workspace, folder, disk_path(path)).read_bytes().decode("utf-8", "replace").split("\n")
            break
        except (OSError, ValueError):
            continue
    if lines is None:
        return None
    hits = [i for i, l in enumerate(lines, 1) if squash(l) == wanted]
    # Long lines may be quoted in part; short fragments prove nothing.
    if not hits and len(wanted) >= 20:
        hits = [i for i, l in enumerate(lines, 1) if wanted in squash(l)]
    return min(hits, key=lambda i: abs(i - near)) if hits else None


def strip_prefix(path):
    path = path.strip()
    for prefix in ("./head/", "./base/", "head/", "base/", "./"):
        if path.startswith(prefix):
            return path[len(prefix):]
    return path


def collect(found_by, workspace, known_paths):
    """Merge hunters' findings into anonymous candidates. Returns (candidates, {id: hunter})."""
    candidates, sources = [], {}
    for hunter, answer in found_by.items():
        for f in answer["findings"]:
            f = dict(f)
            if f["file"] not in known_paths:
                f["file"] = strip_prefix(f["file"])
            line = find_line(workspace, f["side"], f["file"], f["anchor"], f["line"])
            f["location_checked"] = line is not None
            if line:
                f["line"] = line
            f["id"] = "c-" + secrets.token_hex(4)
            sources[f["id"]] = hunter
            candidates.append(f)
    random.shuffle(candidates)
    return candidates, sources


def batches(candidates, size=12):
    """Group by file so likely duplicates are judged together, in an order that hides who found what."""
    by_file = {}
    for c in candidates:
        by_file.setdefault(c["file"], []).append(c)
    out, current = [], []
    for path in sorted(by_file):
        group = by_file[path]
        if current and len(current) + len(group) > size:
            out.append(current)
            current = []
        current = current + group
        while len(current) > size:
            out.append(current[:size])
            current = current[size:]
    return out + ([current] if current else [])


def as_claim(c):
    """What a verifier sees: the claim itself, without its origin or its claimed severity."""
    return {k: c[k] for k in ("id", "file", "line", "side", "title", "defect", "trigger", "effect", "fix")}


KINDS = {"object": dict, "array": list, "string": str, "integer": int, "boolean": bool, "null": type(None)}


def shape_problem(value, schema, at="the answer"):
    """Check an answer against the parts of JSON Schema our two schemas use. Returns a problem or None."""
    kinds = schema["type"] if isinstance(schema["type"], list) else [schema["type"]]
    if not any(isinstance(value, KINDS[k]) and (k == "boolean" or not isinstance(value, bool)) for k in kinds):
        return f"{at} is not {' or '.join(kinds)}"
    if "enum" in schema and value not in schema["enum"]:
        return f"{at} has an unknown value"
    if isinstance(value, dict):
        for key in schema.get("required", ()):
            if key not in value:
                return f"{at} has no {key}"
        for key, part in schema.get("properties", {}).items():
            problem = shape_problem(value[key], part, key) if key in value else None
            if problem:
                return problem
    if isinstance(value, list):
        for item in value:
            problem = shape_problem(item, schema["items"], f"an entry of {at}")
            if problem:
                return problem
    return None


def opened(answer):
    return {strip_prefix(p) for p in answer["files_examined"]} | set(answer["files_examined"])


def hunt_problem(answer, schema, reviewable):
    """A hunter that opened nothing has not reviewed anything, however clean its answer looks."""
    problem = shape_problem(answer, schema)
    if problem:
        return problem
    if reviewable and not opened(answer) & set(reviewable):
        return "it did not report opening any changed file"
    return None


def verify_problem(answer, schema, ids):
    return shape_problem(answer, schema) or coverage_problem(answer, ids)


def coverage_problem(answer, ids):
    got = [v["id"] for v in answer["verdicts"]]
    if sorted(got) != sorted(ids):
        return "it did not return exactly one verdict per claim"
    return None


def check_verdict(v, workspace, earlier):
    """Hold a verdict to its own evidence and discard links that point nowhere."""
    v = dict(v)
    v["evidence"] = [dict(e) for e in v["evidence"]]
    for e in v["evidence"]:
        e["file"] = strip_prefix(e["file"])
        line = find_line(workspace, e["side"], e["file"], e["quote"], e["line"])
        e["found"] = line is not None
        if line:
            e["line"] = line
    if v["verdict"] != "unproven" and not any(e["found"] for e in v["evidence"]):
        v["downgraded_from"] = v["verdict"]
        v["verdict"] = "unproven"
        v["missing"] = "none of the code it quoted exists in the files"
    if v["duplicate_of"] not in earlier:
        v["duplicate_of"] = None
    return v


def stance(v):
    """The verdict, or `likely` or `unlikely` from a verifier that followed the claim to the edge of the repository.

    Past that edge there is no code to quote, so it says how it expects the outside to behave. It still has to quote
    real code to show it got there. Without that, not knowing is only not knowing.
    """
    if v["verdict"] == "unproven" and v["missing_is_outside"] and any(e["found"] for e in v["evidence"]):
        return "likely" if v["expected_to_fail"] else "unlikely"
    return v["verdict"]


def outcome(votes, needed):
    """(status, severity, reason) for one candidate, from {reviewer: checked verdict}.

    A settled finding takes the mildest severity given. An unsettled one takes the gravest, so it is not overlooked.
    One confirmation beside a `likely` is confirmed. A finding that nobody could confirm from code is at most `likely`.
    """
    if not votes:
        return "unchecked", None, "no verifier finished"
    stances = {stance(v) for v in votes.values()}
    levels = sorted((v["severity"] for v in votes.values()), key=LEVELS.index)
    gravest, severity = levels[0], levels[-1]
    if len(votes) < needed:
        return "disputed", gravest, "only one of two verifiers finished"
    if stances == {"refuted"}:
        return "refuted", None, ""
    if stances <= {"refuted", "unlikely"}:
        return "disputed", gravest, "it depends on something outside this repository, which is not expected to behave that way"
    if stances == {"likely", "unlikely"}:
        return "disputed", gravest, "the verifiers expect different behaviour from something outside this repository"
    if not stances <= {"confirmed", "likely"}:
        return "disputed", gravest, "the verifiers disagree" if len({v["verdict"] for v in votes.values()}) > 1 else "the code does not settle it"
    caused = {v["caused_by_change"] for v in votes.values()}
    if caused == {False}:
        return "pre-existing", severity, ""
    if len(caused) > 1:
        return "disputed", gravest, "the verifiers disagree on whether this change caused it"
    if gravest == "P3":
        return "minor", severity, ""
    if severity == "P3":
        # Both expect it to fail, and because of this change. P2 beside P3 is a matter of degree; anything graver is not.
        if gravest != "P2":
            return "disputed", gravest, "the verifiers disagree on whether anyone would observe it"
        severity = gravest
    return "confirmed" if "confirmed" in stances else "likely", severity, ""


def judge(candidates, sources, votes_by_id, needed):
    results = {}
    for c in candidates:
        votes = votes_by_id.get(c["id"], {})
        status, severity, reason = outcome(votes, needed)
        results[c["id"]] = {**c, "status": status, "severity": severity, "reason": reason, "claimed_severity": c["severity"],
                            "found_by": sources[c["id"]], "votes": votes, "merged": []}

    # Merge only reported findings of equal standing that every verifier of both called the same single fix.
    parent, linked = {i: i for i in results}, {i: set() for i in results}

    def root(i):
        while parent[i] != i:
            i = parent[i]
        return i

    for c in candidates:
        votes = votes_by_id.get(c["id"], {})
        links = {v["duplicate_of"] for v in votes.values()}
        other = links.pop() if len(links) == 1 else None
        if other in results and results[c["id"]]["status"] == results[other]["status"] in ("confirmed", "likely"):
            a, b = root(c["id"]), root(other)
            if a != b:
                parent[a] = b
        elif other in results:
            linked[c["id"]].add(other)
            linked[other].add(c["id"])
    groups = {}
    for i in results:
        groups.setdefault(root(i), []).append(i)
    for members in groups.values():
        lead = min(members, key=lambda i: (LEVELS.index(results[i]["severity"] or "P3"), i))
        for i in members:
            if i != lead:
                results[i]["status"], results[i]["merged_into"] = "merged", lead
                results[lead]["merged"].append(i)

    # Point out near neighbours without merging them; separate verifiers cannot compare notes.
    listed = [r for r in results.values() if r["status"] != "merged"]
    for r in listed:
        if r["status"] in ("confirmed", "likely", "disputed"):
            r["possibly_same_as"] = sorted(o["id"] for o in listed if o is not r and (o["id"] in linked[r["id"]] or (
                o["file"] == r["file"] and o["side"] == r["side"] and abs(o["line"] - r["line"]) <= 3)))
    return sorted(results.values(), key=lambda r: (LEVELS.index(r["severity"] or "P3"), r["file"], r["line"]))
