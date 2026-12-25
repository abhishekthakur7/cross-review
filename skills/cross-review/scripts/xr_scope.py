"""Turn a branch, a dirty checkout or a GitHub PR into plain files a reviewer can read.

Everything here is deterministic. Git runs against a scratch repository that borrows the
user's objects, so their refs, index, working tree and config are only ever read. The few
commands that must run in the user's checkout have its hooks, monitors and filters turned off.
"""

import fnmatch
import functools
import json
import os
import re
import shutil
import stat
import subprocess
import unicodedata
from pathlib import Path


class ScopeError(Exception):
    """The change cannot be reviewed as asked. The message says why."""


SAFE_CONFIG = [
    "-c", "core.hooksPath=/dev/null",
    "-c", "core.fsmonitor=false",
    "-c", "core.quotePath=false",
    "-c", "protocol.allow=never",
    "-c", "protocol.https.allow=always",
]

# Never sent to a reviewer. Matched against each path component, ignoring case and endings such as `.bak`.
SECRET_NAMES = [
    ".env", ".env.*", ".env-*", ".env_*", "*.env", "*.p8", "*.ppk", "*.kdbx", ".yarnrc.yml", ".vault_pass*", ".vault-token", "*.pem", "*.key", "*.p12", "*.pfx", "*.jks", "*.keystore",
    "id_rsa*", "id_dsa*", "id_ecdsa*", "id_ed25519*", ".npmrc", ".pypirc", ".netrc",
    ".htpasswd", ".git-credentials", "credentials.json", "client_secret*.json",
    "*service-account*.json", "*service_account*.json", "*serviceaccount*.json", ".envrc", ".pgpass",
    "application_default_credentials.json", "*.tfstate", "*.tfstate.*", "*.tfvars", "*.tfvars.json",
    "kubeconfig", ".aws", ".ssh", ".gnupg",
]
SECRET_FILE_NAMES = ["credentials", "secrets.yml", "secrets.yaml", "secrets.json", "secrets.toml"]  # as a file, not a folder
SECRET_PATHS = [".kube/config", ".docker/config.json", ".cargo/credentials.toml"]
BACKUP = re.compile(r"(~|\.(bak|old|orig|save|swp))+$")
SECRET_EXCEPTIONS = ["*.example", "*.sample", "*.template", "*.pub"]

# Files a reviewing CLI or its search tool might obey. Renamed on disk, still shown in the diff.
OBEYED_NAMES = [
    "claude.md", "claude.*.md", "agents.md", "agents.*.md", "gemini.md", ".claude", ".codex",
    ".agents", ".cursor*", ".mcp.json", ".ignore", ".rgignore", ".gitignore",
]
RENAME_PREFIX = "renamed__"

MAX_BLOB = 2_000_000
MAX_DIFF = 1_500_000
LARGE_PATCH = 200_000  # only patches above this are left out to bring a diff under MAX_DIFF
MAX_LISTED = 300
MAX_TREE = 150_000_000  # bytes of file listing, room for about a million files
MAX_COPY = 6_000_000_000  # bytes written for reviewers


def base_env():
    keep = ("HOME", "USER", "LOGNAME", "PATH", "TMPDIR", "LANG", "LC_ALL", "SSL_CERT_FILE",
            "HTTPS_PROXY", "HTTP_PROXY", "NO_PROXY", "https_proxy", "http_proxy", "no_proxy")
    return {k: os.environ[k] for k in keep if k in os.environ}


def git_env(**extra):
    env = base_env()
    env.update(
        GIT_CONFIG_GLOBAL="/dev/null", GIT_CONFIG_NOSYSTEM="1", GIT_NO_LAZY_FETCH="1",
        GIT_TERMINAL_PROMPT="0", GIT_OPTIONAL_LOCKS="0", GIT_PAGER="cat", LC_ALL="C",
        GIT_CONFIG_COUNT="1", GIT_CONFIG_KEY_0="core.attributesFile", GIT_CONFIG_VALUE_0="/dev/null",  # `checkout_env` replaces these
    )
    env.update(extra)
    return env


def git(args, *, repo=None, gitdir=None, stdin=None, env=None, ok=(0,), timeout=300):
    cmd = ["git", *SAFE_CONFIG]
    if repo is not None:
        cmd += ["-C", str(repo)]
    if gitdir is not None:
        cmd += [f"--git-dir={gitdir}"]
    cmd += args
    try:
        p = subprocess.run(
            cmd, env=env or git_env(), timeout=timeout, capture_output=True,
            **({"input": stdin} if isinstance(stdin, bytes) else {"stdin": stdin or subprocess.DEVNULL}),
        )
    except subprocess.TimeoutExpired:
        raise ScopeError(f"git {os.fsdecode(args[0])} took longer than {timeout}s")
    if p.returncode not in ok:
        detail = p.stderr.decode("utf-8", "replace").strip()[:400]
        raise ScopeError(f"git {os.fsdecode(args[0])} failed: {detail or 'exit ' + str(p.returncode)}")
    return p.stdout


def text(raw):
    return raw.decode("utf-8", "surrogateescape").strip()


def filename(raw):
    return raw.decode("utf-8", "surrogateescape")


# ---------------------------------------------------------------- choosing the change


def check_ref(ref):
    if not ref or ref.startswith("-") or any(ord(c) < 32 for c in ref):
        raise ScopeError(f"not a usable ref: {ref!r}")
    return ref


def resolve(repo, ref):
    raw = git(["rev-parse", "--verify", "--quiet", "--end-of-options", check_ref(ref) + "^{commit}"],
              repo=repo, ok=(0, 1, 128))
    return text(raw) or None


def default_base(repo):
    head = text(git(["symbolic-ref", "--quiet", "refs/remotes/origin/HEAD"], repo=repo, ok=(0, 1, 128)))
    for ref in filter(None, [head, "refs/remotes/origin/main", "refs/remotes/origin/master",
                             "refs/heads/main", "refs/heads/master"]):
        if resolve(repo, ref):
            return ref
    raise ScopeError("no default branch found; pass --base")


def open_scratch(repo, where):
    """A bare repository in `where` that can read the user's objects and nothing else of theirs. Without a checkout it starts empty."""
    if repo is None:
        git(["init", "--quiet", "--bare", "--template=", str(Path(where, "scratch.git"))])
        return Path(where, "scratch.git")
    fmt = text(git(["rev-parse", "--show-object-format"], repo=repo))
    objects = Path(repo, text(git(["rev-parse", "--git-path", "objects"], repo=repo))).resolve()
    if "\n" in str(objects):
        raise ScopeError("repository path contains a newline")
    gitdir = Path(where, "scratch.git")
    git(["init", "--quiet", "--bare", f"--object-format={fmt}", "--template=", str(gitdir)])
    info = gitdir / "objects" / "info"
    info.mkdir(parents=True, exist_ok=True)
    (info / "alternates").write_text(str(objects) + "\n")
    shallow = Path(repo, text(git(["rev-parse", "--git-path", "shallow"], repo=repo)))
    if shallow.is_file():
        shutil.copyfile(shallow, gitdir / "shallow")
    return gitdir


def merge_base(gitdir, base, head):
    found = text(git(["merge-base", base, head], gitdir=gitdir, ok=(0, 1)))
    if not found:
        raise ScopeError("the two sides share no history here (in a shallow clone, fetch more history)")
    return found


def checkout_env(repo):
    """An environment for git commands that look at the user's checkout.

    `git status` would run any clean filter the repository configures, so each is switched off.
    These travel as variables because a filter's name may contain characters `-c` cannot carry.
    """
    config = [("core.safecrlf", "false")]
    raw = git(["config", "--includes", "--null", "--name-only", "--get-regexp", r"^filter\."], repo=repo, ok=(0, 1))
    for driver in sorted({k.rsplit(b".", 1)[0] for k in raw.split(b"\0") if k.count(b".") >= 2}):
        name = os.fsdecode(driver)
        config += [(name + ".clean", ""), (name + ".smudge", ""), (name + ".process", ""), (name + ".required", "false")]

    # Three personal settings decide what counts as changed or private, so they are kept.
    personal = base_env()
    if "XDG_CONFIG_HOME" in os.environ:
        personal["XDG_CONFIG_HOME"] = os.environ["XDG_CONFIG_HOME"]
    folder = Path(personal.get("XDG_CONFIG_HOME") or Path.home() / ".config") / "git"
    for key, kind, default in (("core.excludesFile", "--type=path", folder / "ignore"),
                               ("core.attributesFile", "--type=path", folder / "attributes"), ("core.autocrlf", None, None)):
        p = subprocess.run(["git", "-C", str(repo), "config", "--includes", *([kind] if kind else []), key], env=personal,
                           stdin=subprocess.DEVNULL, capture_output=True)
        value = text(p.stdout) if p.returncode == 0 else ""
        if value or default:
            config.append((key, value or str(default)))

    env = git_env(GIT_CONFIG_COUNT=str(len(config)))
    for i, (key, value) in enumerate(config):
        env[f"GIT_CONFIG_KEY_{i}"], env[f"GIT_CONFIG_VALUE_{i}"] = key, value
    return env


def dirty_paths(repo, env):
    """(changed tracked paths, untracked paths), without letting git refresh or run anything."""
    listing = git(["status", "--porcelain=v1", "-z", "--untracked-files=all", "--no-renames", "--ignore-submodules=dirty"],
                  repo=repo, env=env)
    changed, untracked = [], []
    for entry in filter(None, listing.split(b"\0")):
        (untracked if entry[:2] == b"??" else changed).append(entry[3:])
    return changed, untracked


def filtered_paths(repo, env, paths):
    """Paths git stores in another form, such as encrypted or in LFS. The checkout holds the plain one."""
    if not paths:
        return set()
    out = git(["check-attr", "-z", "--stdin", "filter"], repo=repo, env=env, stdin=b"\0".join(paths) + b"\0").split(b"\0")
    return {path for path, value in zip(out[0::3], out[2::3]) if value not in (b"unspecified", b"unset")}


def really_there(repo, raw):
    """lstat a path, or None when it is gone or is only reachable through a link."""
    here = os.fsencode(repo)
    parts = raw.split(b"/")
    for i, part in enumerate(parts):
        here = os.path.join(here, part)
        try:
            info = os.lstat(here)
        except (FileNotFoundError, NotADirectoryError):
            return None
        if i < len(parts) - 1 and not stat.S_ISDIR(info.st_mode):
            return None
    return info


def working_tree(repo, gitdir, head, include_untracked, env):
    """Write the checkout's current state as a tree in the scratch repository.

    Returns (tree, {path: reason}) with the uncommitted edits that could not be included.
    """
    changed, untracked = dirty_paths(repo, env)
    paths = changed + (untracked if include_untracked else [])
    held = {filename(p): "an uncommitted edit to a file git stores encrypted or converted" for p in filtered_paths(repo, env, paths)}
    index = {"GIT_INDEX_FILE": str(Path(gitdir, "xr-index"))}
    git(["read-tree", head], gitdir=gitdir, env=git_env(**index))
    # New objects go to the scratch repository even when git runs in the checkout to apply its line-ending rules.
    into_scratch = {**env, "GIT_OBJECT_DIRECTORY": str(Path(gitdir, "objects"))}
    lines = []
    zero = b"0" * len(head)
    for raw in paths:
        name, full = filename(raw), os.path.join(os.fsencode(repo), raw)
        if name in held:
            continue
        info = None if raw.endswith(b"/") else really_there(repo, raw)
        if raw.endswith(b"/"):
            held[name] = "a separate repository inside this one"
        elif info is None:
            lines.append(b"0 " + zero + b"\t" + raw)
        elif stat.S_ISLNK(info.st_mode):
            blob = git(["hash-object", "-w", "--no-filters", "--stdin"], gitdir=gitdir, stdin=os.readlink(full))
            lines.append(b"120000 " + blob.strip() + b"\t" + raw)
        elif stat.S_ISDIR(info.st_mode):
            pointer = git(["rev-parse", "--verify", "--quiet", "HEAD"], repo=os.fsdecode(full), ok=(0, 1, 128)).strip()
            if len(pointer) == len(head):
                lines.append(b"160000 " + pointer + b"\t" + raw)
            else:
                held[name] = "a submodule whose commit could not be read"
        elif not stat.S_ISREG(info.st_mode):
            held[name] = "not an ordinary file"
        else:
            try:
                with os.fdopen(os.open(full, os.O_RDONLY | os.O_NOFOLLOW), "rb") as fh:
                    blob = git([b"hash-object", b"-w", b"--path=" + raw, b"--stdin"], repo=repo, env=into_scratch, stdin=fh)
            except OSError:
                held[name] = "an uncommitted edit that could not be read"
                continue
            mode = b"100755" if info.st_mode & 0o111 else b"100644"
            lines.append(mode + b" " + blob.strip() + b"\t" + raw)
    if lines:
        git(["update-index", "-z", "--index-info"], gitdir=gitdir, env=git_env(**index),
            stdin=b"\0".join(lines) + b"\0")
    return text(git(["write-tree", "--missing-ok"], gitdir=gitdir, env=git_env(**index))), held


PR_URL = re.compile(r"https://([A-Za-z0-9.-]+)/([A-Za-z0-9_.-]+)/([A-Za-z0-9_.-]+)/pull/([1-9][0-9]*)")


def pr_link(value):
    """The plain address of a pull request, from a link to any of its pages, or None."""
    m = re.match(PR_URL.pattern + r"(?=$|[/?#])", str(value).strip())
    return m[0] if m else None


def fetch_pr(repo, gitdir, wanted):
    wanted = pr_link(wanted) or wanted
    if not (pr_link(wanted) or re.fullmatch(r"[1-9][0-9]*", str(wanted))):
        raise ScopeError("--pr takes a link to a GitHub pull request, or its number")
    env = base_env()
    for key in ("GH_TOKEN", "GITHUB_TOKEN", "GH_HOST", "GH_CONFIG_DIR", "GH_ENTERPRISE_TOKEN"):
        if key in os.environ:
            env[key] = os.environ[key]
    env["GH_PROMPT_DISABLED"] = "1"
    fields = "url,title,body,state,baseRefName,baseRefOid,headRefOid"
    try:
        p = subprocess.run(["gh", "pr", "view", str(wanted), "--json", fields], cwd=repo, env=env,
                           stdin=subprocess.DEVNULL, capture_output=True, timeout=60)
    except (FileNotFoundError, subprocess.TimeoutExpired) as e:
        raise ScopeError(f"could not read the pull request with gh: {e}")
    if p.returncode != 0:
        raise ScopeError("gh pr view failed: " + p.stderr.decode("utf-8", "replace").strip()[:300])
    pr = json.loads(p.stdout)
    m = PR_URL.fullmatch(pr["url"])
    if not m:
        raise ScopeError("gh returned an unexpected pull request URL")
    host, owner, name, num = m.groups()
    # Once merged, the branch holds the change itself, so it is compared with the branch as it was at the merge.
    base = pr["baseRefOid"] if pr["state"] == "MERGED" else f"refs/heads/{pr['baseRefName']}"
    fetch_env = git_env(**{k: v for k, v in env.items() if k.startswith(("GH_", "GITHUB_"))})
    git(["-c", "credential.helper=", "-c", "credential.helper=!gh auth git-credential",
         "fetch", "--quiet", "--no-tags", "--no-write-fetch-head", f"https://{host}/{owner}/{name}.git",
         f"+refs/pull/{num}/head:refs/xr/head", f"+{base}:refs/xr/base"],
        gitdir=gitdir, env=fetch_env, timeout=600)
    head = text(git(["rev-parse", "refs/xr/head"], gitdir=gitdir))
    if head != pr["headRefOid"]:
        raise ScopeError("the pull request changed while it was being read; run again")
    return text(git(["rev-parse", "refs/xr/base"], gitdir=gitdir)), head, pr["title"], pr["body"] or "", pr["url"]


# ---------------------------------------------------------------- filtering and writing files


@functools.lru_cache(maxsize=None)
def any_of(patterns):
    return re.compile("|".join(map(fnmatch.translate, patterns)))


@functools.lru_cache(maxsize=100_000)
def folded(name):
    # Folded the way a disk that ignores case would, so that `AGENTſ.md` is seen for what it opens as.
    return unicodedata.normalize("NFKC", name).casefold()


def matches(name, patterns):
    return any_of(tuple(patterns)).match(folded(name)) is not None


def names_a_secret(parts):
    """Whether a path looks like credentials. Helm templates called `secrets.yaml` hold placeholders, so they are let through."""
    parts = [BACKUP.sub("", p) or p for p in parts]
    if matches("/".join(parts[-2:]), SECRET_PATHS) or (matches(parts[-1], SECRET_FILE_NAMES) and "templates" not in parts[:-1]):
        return True
    return any(matches(p, SECRET_NAMES) and not matches(p, SECRET_EXCEPTIONS) for p in parts)


def withheld_reason(mode, path):
    parts = path.split("/")
    if mode == "120000":
        return "symbolic link"
    if mode == "160000":
        return "submodule"
    if any(0xDC80 <= ord(c) <= 0xDCFF or ord(c) < 32 for c in path):
        return "unusual characters in the name"
    if path.startswith("/") or any(p in ("", ".", "..") or p.lower() == ".git" for p in parts):
        return "unsafe path"
    if names_a_secret(parts):
        return "looks like a secret"
    return None


def disk_path(path):
    """Where a repository path lives in the workspace."""
    return "/".join(RENAME_PREFIX + p if matches(p, OBEYED_NAMES) else p for p in path.split("/"))


def repo_path(path):
    """The repository path of a file in the workspace, given its path there. The reverse of `disk_path`."""
    parts = path.split("/")
    if parts[0] in ("head", "base"):
        parts = parts[1:]
    return "/".join(p[len(RENAME_PREFIX):] if p.startswith(RENAME_PREFIX) and matches(p[len(RENAME_PREFIX):], OBEYED_NAMES) else p
                    for p in parts)


def list_tree(gitdir, tree):
    # A few small objects can describe billions of files, so the listing is read with a limit.
    cmd = ["git", *SAFE_CONFIG, f"--git-dir={gitdir}", "ls-tree", "-r", "-z", "--full-tree", tree]
    with subprocess.Popen(cmd, env=git_env(), stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL) as p:
        listing = p.stdout.read(MAX_TREE + 1)
        if len(listing) > MAX_TREE:
            p.kill()
            raise ScopeError("the repository lists too many files to copy for reviewers")
    if p.returncode:
        raise ScopeError(f"git ls-tree failed: exit {p.returncode}")
    out = []
    for entry in filter(None, listing.split(b"\0")):
        meta, raw = entry.split(b"\t", 1)
        mode, _, sha = meta.decode().split(" ")
        out.append((mode, sha, raw.decode("utf-8", "surrogateescape")))
    return out


def filter_tree(gitdir, tree, label):
    """Return (tree without withheld files, kept {path: sha}, withheld {path: (reason, sha)})."""
    kept, withheld, lines = {}, {}, []
    for mode, sha, path in list_tree(gitdir, tree):
        reason = withheld_reason(mode, path)
        if reason:
            withheld[path] = (reason, sha)
        else:
            kept[path] = sha
            lines.append(f"{mode} {sha}\t{path}".encode())
    env = git_env(GIT_INDEX_FILE=str(Path(gitdir, f"xr-{label}-index")))
    git(["read-tree", "--empty"], gitdir=gitdir, env=env)
    if lines:
        git(["update-index", "-z", "--index-info"], gitdir=gitdir, env=env, stdin=b"\0".join(lines) + b"\0")
    return text(git(["write-tree", "--missing-ok"], gitdir=gitdir, env=env)), kept, withheld


def write_files(gitdir, files, root):
    """Write {path: sha} under root. Returns {path: reason} for files that were left out."""
    skipped = {}
    root.mkdir(parents=True)
    if not files:
        return skipped
    order = sorted(files)
    sizes = {}
    listing = git(["cat-file", "--batch-check"], gitdir=gitdir, stdin="\n".join(files[p] for p in order).encode() + b"\n")
    for path, line in zip(order, listing.decode().splitlines()):
        parts = line.split(" ")
        if len(parts) != 3 or parts[1] != "blob":
            raise ScopeError(f"the content of {path} is not in this clone (partial clone?)")
        sizes[path] = int(parts[2])
    wanted = [p for p in order if sizes[p] <= MAX_BLOB]
    skipped.update({p: "larger than 2 MB" for p in order if sizes[p] > MAX_BLOB})
    if sum(sizes[p] for p in wanted) > MAX_COPY:
        raise ScopeError(f"the repository is over {MAX_COPY // 1_000_000_000} GB, too large to copy for reviewers")
    for start in range(0, len(wanted), 500):
        chunk = wanted[start:start + 500]
        raw = git(["cat-file", "--batch"], gitdir=gitdir, stdin="\n".join(files[p] for p in chunk).encode() + b"\n")
        pos = 0
        for path in chunk:
            end = raw.index(b"\n", pos)
            size = int(raw[pos:end].split(b" ")[2])
            data = raw[end + 1:end + 1 + size]
            pos = end + 1 + size + 1
            target = root / disk_path(path)
            try:
                target.parent.mkdir(parents=True, exist_ok=True)
                fd = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
            except OSError:
                skipped[path] = "name clashes with another file on this disk"
                continue
            with os.fdopen(fd, "wb") as fh:
                fh.write(data)
    return skipped


# ---------------------------------------------------------------- the diff and its leads


DIFF = ["diff", "--no-ext-diff", "--no-textconv", "--no-color", "--find-renames"]


def changed_files(gitdir, base_tree, head_tree):
    raw = git([*DIFF, "--name-status", "-z", base_tree, head_tree], gitdir=gitdir).split(b"\0")
    files, i = [], 0
    while i < len(raw) and raw[i]:
        status = raw[i].decode()[0]
        if status in "RC":
            files.append({"path": filename(raw[i + 2]), "old_path": filename(raw[i + 1]), "status": "renamed"})
            i += 3
        else:
            name = {"A": "added", "D": "deleted"}.get(status, "modified")
            files.append({"path": filename(raw[i + 1]), "old_path": None, "status": name})
            i += 2
    return files


def build_diff(gitdir, base_tree, head_tree, files):
    """One patch per file, so each can be located exactly rather than parsed back out.

    When the whole is too long to read, the longest patches give way to a line that says so. These are usually
    generated. The file itself stays in the workspace unless it is above MAX_BLOB, and the user is told.
    Returns (diff, lines added, lines removed), counted before anything was left out.
    """
    patches = []
    for f in files:
        paths = [p for p in (f["old_path"], f["path"]) if p]
        patch = git([*DIFF, "-U5", base_tree, head_tree, "--", *(":(top,literal)" + p for p in paths)], gitdir=gitdir)
        body = patch.decode("utf-8", "replace")
        if not body.endswith("\n"):
            body += "\n"
        f["binary"] = "\nBinary files " in body
        f["patch_omitted"] = False
        patches.append(body)
    lines = [l for body in patches for l in body.split("\n")]
    added = sum(l.startswith("+") and not l.startswith("+++") for l in lines)
    removed = sum(l.startswith("-") and not l.startswith("---") for l in lines)
    total = sum(map(len, patches))
    for i in sorted(range(len(files)), key=lambda i: -len(patches[i])):
        if total <= MAX_DIFF or len(patches[i]) <= LARGE_PATCH:
            break
        size, header = len(patches[i]), patches[i].split("\n@@ ", 1)[0]
        patches[i] = f"{header}\n(The rest of this patch, {size // 1000} KB, was left out for length. Compare the file in base/ and head/ if it is there.)\n"
        files[i]["patch_omitted"] = True
        total += len(patches[i]) - size
    line = 1
    for f, body in zip(files, patches):
        f["diff_starts_at_line"] = line
        line += body.count("\n")
    return "".join(patches), added, removed


NAME = r"[A-Za-z_$][A-Za-z0-9_$]{2,}"
DECLARATIONS = [
    re.compile(r"\b(?:def|class|function|func|fn|interface|type|struct|enum|trait|const|let|var|val|"
               r"module|namespace|protocol|record|object|macro_rules!|#define)\s+(?:\([^)]*\)\s*)?\*?(" + NAME + ")"),
    re.compile(r"^\s*(?:[A-Za-z_][\w<>\[\],.?*&:]*\s+)+\*?(" + NAME + r")\s*\([^;]*$"),
    re.compile(r"^\s*(?:async\s+|static\s+|get\s+|set\s+)*(" + NAME + r")\s*\([^;]*\)\s*(?::[^{]+)?\{\s*$"),
]
SETTING = re.compile(r"^\s*[\"']?([A-Za-z_][A-Za-z0-9_.-]{3,})[\"']?\s*[:=](?!=)")
COMMON = set("""the and for not new get set has let var val def del run key end map use add out all any one two
return if else elif while switch catch case break continue import from export default public private protected
static final const async await yield throw throws raise try with this self super true false null none nil void
string number boolean object array list dict name type value data item items index result error message config
options params args kwargs init main test tests setup version description title path file files id""".split())


def touched_names(diff):
    """Names the change declares, removes or edits inside, most telling first."""
    score = {}

    def add(name, points):
        if name.lower() not in COMMON and len(name) >= 4:
            score[name] = score.get(name, 0) + points

    for line in diff.splitlines():
        if line.startswith(("+++", "---", "diff ", "index ")):
            continue
        hunk = re.match(r"@@ [^@]*@@ ?(.*)", line)
        body, points = (hunk.group(1), 2) if hunk else (line[1:], {"-": 5, "+": 3}.get(line[:1], 0))
        if not points:
            continue
        body = body[:500]  # the patterns slow down sharply on very long lines
        for pattern in DECLARATIONS:
            m = pattern.search(body)
            if m:
                add(m.group(1), points)
                break
        else:
            m = SETTING.match(body)
            if m and not hunk:
                add(m.group(1), 1)
    return [n for n, _ in sorted(score.items(), key=lambda kv: (-kv[1], kv[0]))]


def find_leads(gitdir, head_tree, diff, files, max_names=24, max_places=8):
    names = touched_names(diff)
    changed = {f["path"] for f in files}
    leads, failed = [], []
    for name in names[:max_names]:
        try:
            raw = git(["grep", "-z", "-n", "-w", "-I", "-F", "-e", name, head_tree], gitdir=gitdir, ok=(0, 1), timeout=20)
        except ScopeError:
            failed.append(name)
            continue
        places = []
        for row in raw.split(b"\n"):
            parts = row.split(b"\0")
            if len(parts) != 3:
                continue
            path = parts[0].decode("utf-8", "replace").split(":", 1)[-1]
            places.append({"file": path, "line": int(parts[1]), "text": parts[2].decode("utf-8", "replace").strip()[:160],
                           "changed_file": path in changed})
        outside = [p for p in places if not p["changed_file"]]
        shown = (outside + [p for p in places if p["changed_file"]])[:max_places]
        if shown:
            leads.append({"name": name, "matches": len(places), "shown": shown})
    return {"names_found": len(names), "names_searched": min(len(names), max_names), "searches_failed": failed, "leads": leads}


# ---------------------------------------------------------------- putting it together


def prepare(repo, where, *, base=None, head=None, pr=None, worktree=False, untracked=False, title="", description=""):
    """Build `where`/workspace and return the scope record."""
    try:
        repo = Path(text(git(["rev-parse", "--show-toplevel"], repo=repo)))
    except ScopeError:
        if not pr_link(pr):  # a link says which repository to fetch, so no checkout is needed
            raise ScopeError(f"{repo} is not inside a git checkout")
        repo = None
    if worktree and (head or pr):
        raise ScopeError("--worktree reviews the checkout as it is, so it cannot be combined with --head or --pr")
    if untracked and not worktree:
        raise ScopeError("--include-untracked needs --worktree")
    if pr and (base or head):
        raise ScopeError("--pr sets both sides, so it cannot be combined with --base or --head")

    gitdir = open_scratch(repo, where)
    notes, pr_url = [], ""
    if pr:
        base_sha, head_sha, pr_title, pr_body, pr_url = fetch_pr(repo, gitdir, pr)
        title, description = title or pr_title, description or pr_body
        base_name = "pull request base"
    else:
        base_name = base or default_base(repo)
        base_sha, head_sha = resolve(repo, base_name), resolve(repo, head or "HEAD")
        if not base_sha:
            raise ScopeError(f"no such commit: {base_name}")
        if not head_sha:
            raise ScopeError(f"no such commit: {head or 'HEAD'}")
        checkout = None if head else checkout_env(repo)
        if checkout:
            changed, extra = dirty_paths(repo, checkout)
            if changed and not worktree:
                notes.append(f"{len(changed)} uncommitted file(s) are NOT included (use --worktree)")
            if extra and not untracked:
                notes.append(f"{len(extra)} untracked file(s) are NOT included (use --worktree --include-untracked)")

    fork = merge_base(gitdir, base_sha, head_sha)
    full_head, left_out = working_tree(repo, gitdir, head_sha, untracked, checkout) if worktree else (head_sha, {})
    base_tree, base_files, base_held = filter_tree(gitdir, fork, "base")
    head_tree, head_files, head_held = filter_tree(gitdir, full_head, "head")
    held_changed = sorted(p for p in set(base_held) | set(head_held)
                          if base_held.get(p, (0, base_files.get(p)))[1] != head_held.get(p, (0, head_files.get(p)))[1])

    files = changed_files(gitdir, base_tree, head_tree)
    if not files:
        count = len(held_changed) + len(left_out)
        extra = f" ({count} withheld file(s) did change)" if count else ""
        raise ScopeError("nothing to review: no reviewable file differs from the merge base" + extra)
    diff, added, removed = build_diff(gitdir, base_tree, head_tree, files)
    if len(diff) > MAX_DIFF:
        raise ScopeError(f"the diff is {len(diff) // 1000} KB; above {MAX_DIFF // 1000} KB a review is unreliable, so split the change")

    workspace = Path(where, "workspace")
    workspace.mkdir()
    skipped = write_files(gitdir, head_files, workspace / "head")
    old = {f["old_path"] or f["path"] for f in files if f["status"] != "added"}
    skipped_base = write_files(gitdir, {p: base_files[p] for p in old}, workspace / "base")
    reasons = {**{p: r for p, (r, _) in base_held.items()}, **{p: r for p, (r, _) in head_held.items()}}
    changed_set = {f["path"] for f in files} | old
    withheld = [{"path": p, "reason": r} for p, r in sorted({**left_out, **{p: reasons[p] for p in held_changed}}.items())]
    withheld += [{"path": p, "reason": r} for p, r in sorted({**skipped_base, **skipped}.items()) if p in changed_set]
    renamed = {p: disk_path(p) for p in sorted(set(head_files) | old) if disk_path(p) != p}
    absent = {**{p: r for p, (r, _) in head_held.items()}, **skipped}
    unchanged = sorted(set(absent) - {w["path"] for w in withheld})
    record = {
        "changed_files": files,
        "withheld_changes": withheld,
        "renamed_on_disk": renamed,
        "withheld_unchanged_count": len(unchanged),
        "withheld_unchanged": [{"path": p, "reason": absent[p]} for p in unchanged[:MAX_LISTED]],
    }
    (workspace / "files.json").write_text(json.dumps(record, indent=1, ensure_ascii=True))
    (workspace / "change.diff").write_text(diff, encoding="utf-8")

    left = {w["path"] for w in withheld}
    notes += [f"The diff of {json.dumps(f['path'])} was too long to show, so reviewers could only compare its two versions. "
              "Unless it is a generated file, review it separately" for f in files if f["patch_omitted"] and f["path"] not in left]
    leads = find_leads(gitdir, head_tree, diff, files)
    shutil.rmtree(gitdir, ignore_errors=True)
    return {
        "repo": str(repo or ""), "pr": pr_url, "base": base_name, "merge_base": fork, "head": head_sha,
        "uncommitted_included": worktree, "head_tree": head_tree, "base_tree": base_tree,
        "title": title[:1000], "description": description[:12000],
        "lines_added": added, "lines_removed": removed, "notes": notes,
        "leads": leads, **record,
    }
