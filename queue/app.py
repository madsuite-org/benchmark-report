"""The run queue of the MadSuite benchmarks.

People with write access to the benchmarked repository queue runs, on the web page or by commenting
`@<bot> benchmark` on a pull request, and every push to master queues one. A runner on the benchmark
machine takes one job at a time by holding a request open to this app, so nothing listens on that
machine and nothing here polls. Standard library only; the GitHub App's tokens are signed with the
`openssl` command.

    python3 queue/app.py            # configured by the environment, see `Config`
"""

import base64, email.utils, glob, hashlib, hmac, html, http.server, json, mimetypes, os, re, secrets, shlex, shutil, subprocess, tarfile, tempfile, threading, time
import urllib.error, urllib.parse, urllib.request
import exa
import solver as solverpages

# who may use the app: write access to the repository, or membership of its organization (Sungho)
WRITE = ("admin", "maintain", "write", "member")


def read(path):
    return open(path).read().strip() if path else ""


class Config:
    def __init__(self, env=os.environ):
        self.repo = env.get("QUEUE_REPO", "madsuite-org/MadNLP.jl")
        self.state = env.get("QUEUE_STATE", "queue.json")
        self.app_id = env.get("GITHUB_APP_ID", "")
        self.app_key = env.get("GITHUB_APP_KEY_FILE", "")
        self.client_id = env.get("GITHUB_CLIENT_ID", "")
        self.client_secret = read(env.get("GITHUB_CLIENT_SECRET_FILE"))
        self.hook_secret = read(env.get("WEBHOOK_SECRET_FILE")).encode()
        # the runner's token is kept as its SHA-256, so this file cannot be used as one
        self.runner_hash = read(env.get("RUNNER_TOKEN_HASH_FILE"))
        self.session_key = (read(env.get("SESSION_KEY_FILE")) or secrets.token_hex(32)).encode()
        self.base = env.get("QUEUE_BASE", "https://benchmark.madsuite.org/queue")
        self.reports = env.get("QUEUE_REPORTS", "https://benchmark.madsuite.org/madnlp")
        self.bots = [b.strip() for b in env.get("QUEUE_BOTS", "madsuite-benchmark,MadSuiteBenchmarkBot").split(",") if b.strip()]
        self.port = int(env.get("QUEUE_PORT", "8091"))
        self.hold = float(env.get("QUEUE_HOLD", "50"))   # seconds a runner request is held open
        # Where jobs run. Unset: a runner on the machine asks this app for them (`/queue/runner/`).
        # Set: this app starts them itself, over SSH on that host (`local` for this machine), with
        # the commands below, so it can run anywhere with any machine as its remote.
        self.remote = env.get("QUEUE_REMOTE", "")
        self.remote_start = shlex.split(env.get("QUEUE_REMOTE_START", "sudo -n /usr/local/sbin/benchjob-run"))
        self.remote_stop = shlex.split(env.get("QUEUE_REMOTE_STOP", "sudo -n /usr/local/sbin/benchjob-stop"))
        # With a wait command, the start command only starts the job on the machine and returns, and
        # the wait command blocks until it ends, giving its exit status. A job then lives on the
        # machine on its own, and this app can restart while it runs: it waits on it again after.
        self.remote_wait = shlex.split(env.get("QUEUE_REMOTE_WAIT", ""))
        # whether a push to master queues a run of it; off: master runs only when someone queues it
        self.auto_master = env.get("QUEUE_AUTO_MASTER", "") == "1"
        self.live = env.get("QUEUE_LIVE", "/mnt/benchmark-live")
        # while this file exists, no machine takes a new job: a restart can wait for the running ones
        self.drain = env.get("QUEUE_DRAIN", "")
        # touched when master moves, so that the host fetches the clones the reports read master from
        self.master_pushed = env.get("QUEUE_MASTER_PUSHED", "/srv/benchmark-queue/master-pushed")
        # The machines that run jobs, each with its own lane: a JSON list of {"name", "remote", "live"}.
        # Without it, the one machine of QUEUE_REMOTE, named QUEUE_NODE_NAME.
        nodes = json.loads(env.get("QUEUE_NODES", "") or "[]")
        if not nodes and self.remote:
            nodes = [{"name": env.get("QUEUE_NODE_NAME", "005"), "remote": self.remote, "live": self.live}]
        self.nodes = [{"name": str(n["name"]), "remote": str(n["remote"]), "live": str(n.get("live", self.live))} for n in nodes]
        # the harness's list of configurations and options (configs.toml), to check a job's before it runs
        self.harness_configs = env.get("QUEUE_HARNESS_CONFIGS", "")
        # where the app's copy of it is refreshed from: jobs run the harness's main
        self.harness_url = env.get("QUEUE_HARNESS_URL", "https://raw.githubusercontent.com/madsuite-org/MadNLPBenchmark.jl/main/configs.toml") if self.harness_configs else ""
        # where uploaded results become reports: a directory whose run-up-* folders the builder sees
        self.uploads = env.get("QUEUE_UPLOADS", "")
        self.upload_limit = int(env.get("QUEUE_UPLOAD_LIMIT", str(512 << 20)))   # the live folder on the remote
        # The reports: the site the builder writes, served by this app with the rest, and the
        # command that runs the builder (bin/serve.jl), which this app starts and restarts.
        self.site = env.get("QUEUE_SITE", "")
        self.builder = shlex.split(env.get("QUEUE_BUILDER", ""))
        # The live folders as this machine sees them, and how long a running one may go without new
        # data before it is called stalled.
        self.live_local = env.get("QUEUE_LIVE_LOCAL", "")
        self.stall = float(env.get("QUEUE_STALL", "900"))


class GitHub:
    """GitHub's API as the App: its tokens last an hour and are minted from the App's key."""

    def __init__(self, cfg):
        self.cfg, self.token, self.expires = cfg, None, 0

    def call(self, method, path, body=None, token=None, url=None, form=False):
        data = None if body is None else (urllib.parse.urlencode(body) if form else json.dumps(body)).encode()
        req = urllib.request.Request(url or "https://api.github.com" + path, method=method, data=data,
                                     headers={"Accept": "application/vnd.github+json" if not url else "application/json",
                                              "User-Agent": "madsuite-benchmark-queue"})
        if data is not None:
            # without it, GitHub's sign-in endpoint reads a JSON body as a form and answers Not Found
            req.add_header("Content-Type", "application/x-www-form-urlencoded" if form else "application/json")
        if token:
            req.add_header("Authorization", ("Bearer " if not token.startswith("Basic ") else "") + token)
        with urllib.request.urlopen(req, timeout=20) as r:
            text = r.read()
            return json.loads(text) if text else {}

    def jwt(self):
        now = int(time.time())
        b64 = lambda b: base64.urlsafe_b64encode(b).rstrip(b"=")
        msg = b64(b'{"alg":"RS256","typ":"JWT"}') + b"." + b64(json.dumps({"iat": now - 60, "exp": now + 540, "iss": self.cfg.app_id}).encode())
        sig = subprocess.run(["openssl", "dgst", "-sha256", "-sign", self.cfg.app_key], input=msg, capture_output=True, check=True).stdout
        return (msg + b"." + b64(sig)).decode()

    def api(self, method, path, body=None):
        if time.time() > self.expires:
            inst = self.call("GET", f"/repos/{self.cfg.repo}/installation", token=self.jwt())
            tok = self.call("POST", f"/app/installations/{inst['id']}/access_tokens", {}, token=self.jwt())
            self.token, self.expires = tok["token"], time.time() + 3000
        return self.call(method, path, body, token=self.token)

    def login_of(self, token):
        """The login of a person's own GitHub token, for the API."""
        return self.call("GET", "/user", token=token).get("login")

    def user(self, code):
        """The login of the person who signed in with `code`."""
        answer = self.call("POST", "", {"client_id": self.cfg.client_id, "client_secret": self.cfg.client_secret, "code": code},
                           url="https://github.com/login/oauth/access_token")
        tok = answer.get("access_token")
        if not tok:
            print("sign-in refused by GitHub:", answer.get("error"), answer.get("error_description"), flush=True)
        return tok and self.call("GET", "/user", token=tok).get("login")


def _code_commit():
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    try:
        return subprocess.run(["git", "-c", f"safe.directory={root}", "-C", root, "rev-parse", "HEAD"], capture_output=True, text=True, timeout=10).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        return ""


CODE_COMMIT = _code_commit()

DEFAULTS = {"config": "default", "options": "", "harness": "", "devices": "cpu,cuda"}
DEVICES = ("cpu", "cuda", "amdgpu")        # what a node runs on; MadNLP's jobs, the first two


def settings_of(job):
    return {k: job.get(k) or v for k, v in DEFAULTS.items()}


NAME_OF_CONFIG = re.compile(r"[a-z0-9_]{1,40}")

# The packages benchmarked here: MadNLP (cfg.repo, its reports at cfg.reports, built by the builder),
# and the others the app renders itself, each at /<key> on the same site: ExaModels (exa.py, callback
# times), MadIPM and MadFuse (solver.py, solver results). A job is MadNLP's unless it says otherwise; a new
# package is an entry here (Sungho: "later we will add others").
class Side:
    """`devices`: what its jobs run on, the first by default. `private`: its repository is, so that the
    landing page, which anyone may read, and the help page give its name alone; its harness, in the repository's
    benchmark/, is run by that repository's runner/publish.sh and not by madbench up. `apart`: groups of
    configurations never compared with each other, `kinds` a word for each. `renamed`: the former names of configurations, with
    which the results of older jobs are the same configuration as those of newer ones. A private
    package's configurations have variants (`solver.variant_of`), each in the group of its own, that are not listed here.
    `former`: the repository of its jobs that do not name theirs, from before it moved. `systems`: for a
    package whose jobs take solver options, the values of its option `system` with the configuration each is
    compared as, the first for options without one. `remark`: a sentence under its summaries. `total`: whether they end in a row over all sets.
    `refs`: configurations of MadNLP's jobs that can be a column of a report (`guest_jobs`); `large`: the nonzeros above which instances have a profile of their own.
    `host`: the name of a site of its own, an introduction at /, the documentation at /docs/ and the coverage at /coverage/; `open`: which of
    them (`site`, `docs`, `coverage`) anyone may read, the rest being for those who may read the package."""

    def __init__(self, key, name, repo, harness, default, sets, known, prefix, pages, configs, about="", devices=("cpu", "cuda"), private=False, apart=(), renamed={}, former="", default_config="default", systems=None, remark="", refs=(), large=0, host="", open=(), total=False, kinds=(), together=False):
        self.total, self.kinds, self.refs, self.large, self.together = total, kinds, refs, large, together
        self.host, self.open = host, open
        self.devices, self.private, self.apart, self.renamed = devices, private, apart, renamed
        self.former, self.default_config, self.systems, self.remark = former, default_config, systems, remark
        self.key, self.name, self.repo, self.harness, self.default = key, name, repo, harness, default
        self.sets, self.known, self.prefix, self.pages, self.configs, self.about = sets, known, prefix, pages, configs, about

    def takes(self, config):
        return config in self.configs or self.private and NAME_OF_CONFIG.fullmatch(config) and any(solverpages.variant_of(config, c) for c in self.configs)


SIDES = {
    "examodels": Side("examodels", "ExaModels", exa.REPO, exa.HARNESS, exa.DEFAULT_BRANCH, exa.DEFAULT_SETS, exa.KNOWN_SETS, "exa", exa,
                      {"default"}, "algebraic modeling: model construction and callback times"),
    "madipm": Side("madipm", "MadIPM", "madsuite-org/MadIPM.jl", "https://github.com/madsuite-org/MadIPMBenchmark.jl", "main",
                   "netlib,mm,miplib", {"netlib", "mm", "miplib", "smoke"}, "ipm", solverpages, {"default", "highs"},
                   "LP and QP interior point solver: solve times, iterations and failures, with HiGHS as the reference"),
    "madfuse": Side("madfuse", "MadFuse", "madsuite-org/madfuse", "https://github.com/madsuite-org/madfuse", "main",
                    "acopf,cops,mittelmann,cutest", {"acopf", "cops", "mittelmann", "cutest", "smoke", "quick", "acopf_api", "acopf_sad", "luksan", "batch"}, "fuse", solverpages,
                    {"madfuse_condensed", "madfuse_shifted"},           # MadNLP is a column of a report, from the jobs that ran it
                    devices=("cuda", "amdgpu", "cpu"), private=True,
                    apart=(("madfuse_condensed", "tuned", "madnlp_condensed"), ("madfuse_shifted", "madnlp_shifted")),
                    renamed={"default": "madfuse_condensed", "shifted": "madfuse_shifted", "condensed": "madnlp_condensed", "madnlp": "madnlp_shifted",
                             "madnlp_condensed_preset": "madnlp_condensed"},
                    former="madsuite-org/MadFuse.jl", default_config="madfuse_condensed",
                    systems={"condensed": "madfuse_condensed", "augmented": "madfuse_shifted"},
                    host="madfuse.madsuite.org", total=True, kinds=("condensed", "shifted"), refs=("ipopt",), large=1 << 18, together=True,
                    remark="In the condensed columns, both solvers use the augmented system for a model with long constraint rows."),
}


# what the folder of a job run elsewhere starts with, for every package
JOB_FOLDERS = ("run-x", *(f"{s.prefix}-x" for s in SIDES.values()))


def side_of(j):
    return SIDES.get((j or {}).get("project", ""))


def is_side(j):
    """A job of a package the app renders itself, not MadNLP's."""
    return side_of(j) is not None


def repo_of(cfg, j):
    return j.get("repo") or side_of(j).former or side_of(j).repo if is_side(j) else cfg.repo


def options_config(options):
    """The configuration a harness runs options as, which its result files are named by: a hash of them in one order."""
    pairs = ",".join(sorted(p.strip() for p in split_options(options)))
    return "custom-" + hashlib.sha1(pairs.encode()).hexdigest()[:8]


def renamed_of(side, jobs):
    """`side.renamed`, with each of `jobs` that has solver options as a variant of the configuration of their system."""
    out = dict(side.renamed)
    for j in jobs:
        if side.systems and j.get("options"):
            system = dict(p.split("=", 1) for p in split_options(j["options"]) or []).get("system", next(iter(side.systems)))
            out[options_config(j["options"])] = side.systems.get(system, next(iter(side.systems.values()))) + "_" + options_config(j["options"])[7:]
    return out


def side_base(cfg, side):
    u, key = urllib.parse.urlsplit(cfg.reports), (side.key if isinstance(side, Side) else side)
    return f"{u.scheme}://{u.netloc}/{key}" if u.netloc else f"/{key}"


def reports_of(cfg, j):
    return side_base(cfg, side_of(j)) if is_side(j) else cfg.reports


HARNESS_ASKED = {}       # when each copy of configs.toml was last refreshed, or tried


def harness_configs(cfg):
    """The names of the configurations in the harness's configs.toml, or None without it. The app's copy
    is refreshed from the harness's main when it is needed, at most every ten minutes; the last good
    copy stays if that fails."""
    import tomllib
    path = cfg.harness_configs
    if not path:
        return None
    names = lambda known: set().union(*(set(c.get("names", [])) for c in known.get("configurations", {}).values()))
    if getattr(cfg, "harness_url", "") and time.time() - HARNESS_ASKED.get(path, 0) > 600:
        HARNESS_ASKED[path] = time.time()
        try:
            with urllib.request.urlopen(cfg.harness_url, timeout=5) as answer:
                text = answer.read(1 << 20)
            if names(tomllib.loads(text.decode())):
                tmp = f"{path}.{threading.get_ident()}.new"
                with open(tmp, "wb") as f:
                    f.write(text)
                os.replace(tmp, path)
        except (OSError, ValueError, AttributeError, TypeError) as err:
            print("configs.toml not refreshed:", err, flush=True)
    try:
        with open(path, "rb") as f:
            return names(tomllib.load(f)) or None
    except (OSError, ValueError, AttributeError, TypeError):
        return None


def known_configs(cfg):
    """MadNLP's configurations, from the harness's configs.toml where the server has it."""
    return harness_configs(cfg) or {"default"}


def settings_problem(cfg, settings):
    """Why the settings of a job cannot run, or None. Checked as the machine's wrapper and run.jl
    check them; with a harness branch, its own run.jl checks option names it may add."""
    if not re.fullmatch(r"[a-z0-9_]{1,40}", settings["config"]):
        return "The configuration is not a name."
    if settings["devices"] not in ("cpu", "cuda", "cpu,cuda"):
        return "The devices are cpu, cuda or both."
    h = settings["harness"]
    if h and (not re.fullmatch(r"[A-Za-z0-9._/-]{1,100}", h) or ".." in h or h.startswith("-")):
        return "The harness is not a branch name."
    problem = options_problem(settings["options"])
    if problem:
        return problem
    configs = None if h else harness_configs(cfg)
    if configs and settings["config"] not in configs:
        return f"There is no configuration {settings['config']}."
    # option names are checked by the harness when a node starts, against the MadNLP it runs: a
    # list kept here would lag behind every new option
    return None


def options_problem(o):
    """What is wrong with the text of a job's solver options, or None."""
    if o:
        # a value can construct a type of MadNLP, RuizScaler() or QualityFunctionUpdate{Float64}(sigma_max=2):
        # its commas, inside the parentheses, do not separate options
        if len(o) > 1000 or not re.fullmatch(r"[A-Za-z0-9_.,=+(){}-]+", o):
            return "Options are name=value pairs separated by commas, with letters, digits, _ . + - and ( ) { } only."
        pairs = split_options(o)
        if pairs is None:
            return "Options have unbalanced parentheses."
        names = [pair.split("=", 1)[0] for pair in pairs]
        if any("=" not in pair or not pair.split("=", 1)[1] for pair in pairs) or len(set(names)) != len(names):
            return "Options are name=value pairs, each name once."
    return None


def split_options(text):
    """The name=value pairs of an options text, split at the commas outside parentheses and braces;
    None if they are unbalanced."""
    parts, depth, cur = [], 0, ""
    for c in text:
        depth += c in "({"
        depth -= c in ")}"
        if depth < 0:
            return None
        if c == "," and depth == 0:
            parts.append(cur)
            cur = ""
        else:
            cur += c
    if depth:
        return None
    parts.append(cur)
    return [p for p in parts if p]


def variant(job):
    """For a job with other settings than the standard ones, a short name of them: its results then
    have a folder of their own, and never mix with the standard runs. Empty for the standard ones."""
    # the devices alone do not make another benchmark: a CPU-only or GPU-only run of a pull request
    # adds to its report, since every device has a result directory of its own
    st = {**settings_of(job), "devices": DEFAULTS["devices"]}
    if st == DEFAULTS:
        return ""
    digest = hashlib.sha1(json.dumps(st, sort_keys=True).encode()).hexdigest()[:6]
    head = re.sub(r"[^a-z0-9]+", "-", st["harness"].lower()).strip("-")[:16].strip("-") if st["harness"] else "custom"
    return f"{head}-{digest}"


class Queue:
    """Jobs in one JSON file: waiting ones in order, at most one running, and the latest finished."""

    def __init__(self, cfg, gh):
        self.cfg, self.gh = cfg, gh
        self.changed = threading.Condition()
        self.data = json.load(open(cfg.state)) if os.path.exists(cfg.state) else {"next": 1, "jobs": []}
        self.perms = {}

    def save(self):
        done = [j for j in self.data["jobs"] if j["state"] not in ("waiting", "running")]
        keep = {id(j) for j in done[-50:]}
        self.data["jobs"] = [j for j in self.data["jobs"] if j["state"] in ("waiting", "running") or id(j) in keep]
        tmp = self.cfg.state + ".tmp"
        with open(tmp, "w") as f:
            json.dump(self.data, f)
        os.replace(tmp, self.cfg.state)
        self.version = getattr(self, "version", 0) + 1
        self.changed.notify_all()

    def add_external(self, login, what, settings, project="madnlp"):
        """A job run outside the app's machines by `login`, who publishes its results through the API
        with the token returned here. `what` is {"master": true}, {"pr": N}, {"branch": name} or
        {"commit": sha}. Returns (job, token) or (None, problem)."""
        repo = SIDES[project].repo if project in SIDES else self.cfg.repo
        default = SIDES[project].default if project in SIDES else "master"
        title, fork = "", repo
        if what.get("local"):
            # local code: not on GitHub, so not looked up; marked as such everywhere it shows
            loc = what["local"]
            kind, pr, ref, sha = "local", None, str(loc.get("name") or ""), loc["commit"]
            changes = str(loc.get("changes") or "")
            title = f"Local: {ref + ' ' if ref else ''}{sha[:8]}{' + uncommitted changes' if changes else ''}"
        elif what.get("pr"):
            p, problem = self.pull(int(what["pr"]), forks=True, repo=repo)
            if problem:
                return None, problem
            kind, pr, ref, sha, title = "pr", int(what["pr"]), None, p["head"]["sha"], p.get("title", "")
            fork = ((p.get("head") or {}).get("repo") or {}).get("full_name") or "a deleted fork"
            if fork != repo:
                title = f"Fork: {fork}, #{pr} {title}"
        else:
            kind, pr = ("branch" if what.get("branch") else "commit"), None
            ref = what.get("branch") or what.get("commit") or default
            if not re.fullmatch(r"[A-Za-z0-9._/-]{1,100}", ref) or ".." in ref:
                return None, "That is not a branch or a commit."
            try:
                sha = self.gh.api("GET", f"/repos/{repo}/commits/{urllib.parse.quote(ref, safe='')}")["sha"]
            except urllib.error.HTTPError:
                return None, f"{ref} is not a branch or commit of {repo}."
            title = (f"{default} " + sha[:8]) if what.get("master") else ref if kind == "branch" else sha[:8]
            if what.get("master"):
                kind, ref = "commit", sha
        token = secrets.token_urlsafe(32)
        with self.changed:
            job = {"id": self.data["next"], "kind": kind, "pr": pr, "ref": ref, "sha": sha, "title": title, "by": login,
                   **({"local": True, "changes": changes} if kind == "local" else {}),
                   **({"fork": fork} if kind == "pr" and fork != repo else {}),
                   **({"project": project} if project != "madnlp" else {}), **({"repo": repo} if project in SIDES and SIDES[project].former else {}),
                   "state": "running", "queued": int(time.time()), "started": int(time.time()), "keep": True,
                   "external": True, "node": "external", "nodes": {}, "token_hash": hashlib.sha256(token.encode()).hexdigest(), **settings}
            self.data["jobs"].append(job)
            self.data["next"] += 1
            self.save()
        # its report exists from the start, empty until a node sends results
        write_run_json(self.cfg, job)
        return job, token

    def external_job(self, job_id, token):
        j = next((j for j in self.data["jobs"] if j["id"] == job_id and j.get("external")), None)
        if j is None or not hmac.compare_digest(j.get("token_hash", ""), hashlib.sha256(token.encode()).hexdigest()):
            return None
        return j

    # A node silent this long has gone (preempted, killed): its claims go to whoever asks next.
    NODE_GONE = 600

    def seen(self, j, node, host=""):
        """Record that `node` of external job `j` is alive; the first time, on the job too."""
        beats = self.__dict__.setdefault("beats", {})
        beats[(j["id"], node)] = time.time()
        if node in j["nodes"]:
            j["nodes"][node]["seen"] = int(time.time())   # served from memory; saved with the next change
        if node not in j["nodes"] or (host and j["nodes"][node].get("host") != host[:80]):
            with self.changed:
                n = j["nodes"].setdefault(node, {"host": "", "state": "running", "joined": int(time.time()), "seen": int(time.time())})
                n["host"] = host[:80] or n["host"]
                self.save()

    def alive(self, j, node):
        return time.time() - self.__dict__.setdefault("beats", {}).get((j["id"], node), 0) < self.NODE_GONE

    def claim(self, j, node, key, again=False):
        """Whether `node` may solve the instance `key` (device/set/case) of `j`: no other node that is
        still alive holds it. A node that comes back (requeued after preemption) keeps its own claims."""
        claims = self.__dict__.setdefault("claims", {}).setdefault(j["id"], {})
        if again:
            # a retry of an instance whose first holder is done with it: only another retry holds it
            claims = self.__dict__.setdefault("retrying", {}).setdefault(j["id"], {})
        with self.changed:
            holder = claims.get(key)
            if holder and holder != node and self.alive(j, holder):
                return False
            if again:
                # a node asks for a retry when done with the last one, and its row for it reaches the
                # site only with its next upload: until then (at most RETRY_LEASE), the instance it
                # was given is not given again, to it or another node (job 412: one node solved the
                # same instances hundreds of times in four minutes)
                given = self.__dict__.setdefault("retry_given", {})
                if time.time() - given.get((j["id"], key), 0) < self.RETRY_LEASE:
                    return False
                given[(j["id"], key)] = time.time()
            claims[key] = node
            if not again and j.get("external") and j.setdefault("claimed", {}).get(key) != node:
                # kept with the job, so that an instance its node never finished is known after a
                # restart too: handed out again, or recorded as such when the job ends (see `settle`)
                j["claimed"][key] = node
                self.save()
            return True

    STARTED = time.time()
    RETRY_LEASE = 900

    def quiet(self, j, node):
        """Seconds since `node` of `j` was last heard from, by this process or as saved."""
        n = j["nodes"].get(node, {})
        heard = max(self.__dict__.setdefault("beats", {}).get((j["id"], node), 0), n.get("seen", n.get("joined", 0)) or 0)
        return time.time() - heard

    def settle(self, cfg, j):
        """End an external job whose work is done though no node said so last (Papaya, job 230): a node
        has finished and every other one is done or gone. Then its nodes still marked as working are
        marked gone, and an instance a gone node took and never sent a row for is recorded as such
        (`record_unfinished`). Also tidies the nodes of a job already ended (cancelled). Not in the
        first NODE_GONE seconds of this process, while nodes have not been heard from yet."""
        final = {"finished", "failed", "cancelled", "quarantined", "gone"}
        if not j.get("external"):
            return
        with self.changed:
            nodes = j.get("nodes", {})
            if j["state"] == "running":
                if time.time() - self.STARTED < self.NODE_GONE:
                    return
                working = [k for k, v in nodes.items() if v.get("state") not in final and self.quiet(j, k) < self.NODE_GONE]
                if working or not any(v.get("state") == "finished" for v in nodes.values()):
                    return
                j["state"], j["ended"] = "finished", int(time.time())
                record_unfinished(cfg, j)
            stale = [k for k, v in nodes.items() if v.get("state") not in final]
            for k in stale:
                nodes[k]["state"] = "gone"
            if j["state"] == "finished" or stale:
                self.save()

    def settle_all(self, cfg):
        for j in self.jobs("running", "cancelled", "finished", "failed"):
            if j.get("external") and (j["state"] == "running" or any(v.get("state") in ("running", "setup", "interrupted") for v in j.get("nodes", {}).values())):
                self.settle(cfg, j)

    def node_state(self, j, node, state):
        """A node's own state; the job ends when every node still alive has finished."""
        final = {"finished", "failed", "cancelled"}
        with self.changed:
            n = j["nodes"].setdefault(node, {"host": "", "joined": int(time.time())})
            if n.get("state") == "quarantined":
                state = "quarantined"        # put aside for good, whatever it says
            changed = n.get("state") != state
            n["state"] = state
            # the job ends when a node has finished it and every node still there is done too; a node
            # that failed (a broken setup on its machine) does not end it, as others may still join
            if state == "finished" and j["state"] == "running":
                live = [k for k, v in j["nodes"].items() if v.get("state") not in final and self.alive(j, k)]
                if not live:
                    j["state"] = "finished"
                    j["ended"] = int(time.time())
                    record_unfinished(self.cfg, j)
                    changed = True
            if changed:
                self.save()
        self.settle(self.cfg, j)

    def down(self, node=None):
        """The machines the app could not reach, `name => {since, reason}`, or the entry of one."""
        d = self.data.get("down", {})
        return d if node is None else d.get(node)

    def mark_down(self, node, reason):
        with self.changed:
            self.data.setdefault("down", {})[node] = {"since": int(time.time()), "reason": reason[-300:]}
            self.save()

    def mark_up(self, node):
        with self.changed:
            if self.data.get("down", {}).pop(node, None) is not None:
                self.save()

    def jobs(self, *states):
        return [j for j in self.data["jobs"] if j["state"] in states]

    def permission(self, login):
        """The access of `login` to the repository, asked of GitHub at most every five minutes."""
        cached = self.perms.get(login.lower())
        if cached and cached[1] > time.time():
            return cached[0]
        try:
            p = self.gh.api("GET", f"/repos/{self.cfg.repo}/collaborators/{login}/permission").get("permission", "none")
        except urllib.error.HTTPError:
            p = "none"
        if p not in WRITE:
            # a member of the repository's organization may use the app too (Sungho): GitHub answers
            # 204 for a member, 404 for anyone else. Private memberships need the App's organization
            # permission Members: read; without it (403) only public members are seen
            org = self.cfg.repo.split("/")[0]
            for path in (f"/orgs/{org}/members/{login}", f"/orgs/{org}/public_members/{login}"):
                try:
                    self.gh.api("GET", path)
                    p = "member"
                    break
                except urllib.error.HTTPError as err:
                    if err.code not in (302, 403, 404):
                        print(f"membership of {login} not read: {err.code}", flush=True)
        self.perms[login.lower()] = (p, time.time() + 300)
        return p

    def reads(self, login, project):
        """Whether `login`, who may use the app, may see this package at all: a private repository's runs,
        reports and documentation are for members of its organization, and write access to MadNLP's is
        not enough. Whoever GitHub does not confirm is no member. Asked at most every five minutes."""
        side = SIDES.get(project)
        if side is None or not side.private:
            return True
        org = side.repo.split("/")[0]
        cached = self.perms.get((org, login.lower()))
        if cached and cached[1] > time.time():
            return cached[0]
        try:
            self.gh.api("GET", f"/orgs/{org}/members/{login}")
            yes = True
        except (urllib.error.HTTPError, urllib.error.URLError) as err:
            yes = False
            if getattr(err, "code", 0) != 404:
                print(f"membership of {login} not read: {getattr(err, 'code', err)}", flush=True)
        self.perms[(org, login.lower())] = (yes, time.time() + 300)
        return yes

    def pull(self, pr, forks=False, repo=None):
        """The head of open pull request `pr` from a branch of the repository, else a reason not to run it."""
        repo = repo or self.cfg.repo
        try:
            p = self.gh.api("GET", f"/repos/{repo}/pulls/{pr}")
        except urllib.error.HTTPError:
            return None, "There is no such pull request."
        if p.get("state") != "open":
            return None, "That pull request is not open."
        if not forks and ((p.get("head") or {}).get("repo") or {}).get("full_name") != repo:
            return None, "Only pull requests from branches of the repository can be benchmarked."
        # a job run elsewhere may take a fork's pull request (Sungho): its nodes fetch it from this
        # repository, as refs/pull/<N>/head, which GitHub keeps there even if the fork changes or goes
        return p, None

    def add_pr(self, pr, by, keep=True, settings=None):
        settings = {**DEFAULTS, **(settings or {})}
        problem = settings_problem(self.cfg, settings)
        if problem:
            return problem
        p, problem = self.pull(pr)
        if problem:
            return problem
        with self.changed:
            if any(j.get("pr") == pr and settings_of(j) == settings for j in self.jobs("waiting", "running")):
                return "That pull request is already in the queue."
            self.data["jobs"].append({"id": self.data["next"], "kind": "pr", "pr": pr, "title": p.get("title", ""), "by": by,
                                      "state": "waiting", "queued": int(time.time()), "keep": keep, "branch": p["head"].get("ref"), **settings})
            self.data["next"] += 1
            self.save()
        return None

    def open_pulls(self):
        """Open pull requests from branches of the repository, newest first, asked at most every minute."""
        if getattr(self, "_pulls", None) and self._pulls[1] > time.time():
            return self._pulls[0]
        try:
            pulls = self.gh.api("GET", f"/repos/{self.cfg.repo}/pulls?state=open&per_page=100")
        except urllib.error.HTTPError:
            pulls = []
        mine = [{"number": p["number"], "title": p.get("title", ""), "branch": p["head"]["ref"]} for p in pulls
                if ((p.get("head") or {}).get("repo") or {}).get("full_name") == self.cfg.repo]
        self._pulls = (mine, time.time() + 60)
        return mine

    def add_ref(self, ref, by, keep=True, settings=None):
        """A run of a branch of the repository, at its head when the run starts, or of a commit on
        master. Never anything from a fork: a commit must be in master's history."""
        settings = {**DEFAULTS, **(settings or {})}
        problem = settings_problem(self.cfg, settings)
        if problem:
            return None, problem
        ref = ref.strip()
        if not re.fullmatch(r"[A-Za-z0-9._/-]{1,100}", ref) or ".." in ref:
            return None, "Give the name of a branch, or a commit."
        try:
            self.gh.api("GET", f"/repos/{self.cfg.repo}/branches/{urllib.parse.quote(ref, safe='')}")
            kind, sha, title = "branch", None, ref
        except urllib.error.HTTPError:
            if not re.fullmatch(r"[0-9a-f]{7,40}", ref):
                return None, f"There is no branch {ref} in the repository."
            try:
                found = self.gh.api("GET", f"/repos/{self.cfg.repo}/compare/{ref}...master")
            except urllib.error.HTTPError:
                return None, f"There is no commit {ref} in the repository."
            if found.get("status") not in ("behind", "identical"):
                return None, "Only commits in master's history can be benchmarked; for others, give their branch."
            kind, sha, title = "commit", found["base_commit"]["sha"], ref[:12]
        with self.changed:
            if any(j["kind"] == kind and j.get("ref") == ref and settings_of(j) == settings for j in self.jobs("waiting", "running")):
                return None, "That is already in the queue."
            job = {"id": self.data["next"], "kind": kind, "pr": None, "ref": ref, "sha": sha, "title": title, "by": by,
                   "state": "waiting", "queued": int(time.time()), "keep": keep, **settings}
            self.data["jobs"].append(job)
            self.data["next"] += 1
            self.save()
        return job, None

    def add_master_now(self, by, settings=None, keep=True):
        """A run of master at its latest commit, asked for by someone. With other settings than the
        standard ones it is a run of that commit, so that it is never taken for master's results.
        With `keep` false it starts over, throwing away the results an earlier run of the commit left."""
        sha = self.gh.api("GET", f"/repos/{self.cfg.repo}/commits/master")["sha"]
        if settings and variant({**DEFAULTS, **settings}):
            settings = {**DEFAULTS, **settings}
            problem = settings_problem(self.cfg, settings)
            if problem:
                raise ValueError(problem)
            with self.changed:
                job = {"id": self.data["next"], "kind": "commit", "pr": None, "ref": sha, "sha": sha, "title": "master " + sha[:8], "by": by,
                       "state": "waiting", "queued": int(time.time()), "keep": keep, **settings}
                self.data["jobs"].append(job)
                self.data["next"] += 1
                self.save()
            return job
        self.add_master(sha, by)
        job = next(j for j in self.jobs("waiting") if j["kind"] == "master")
        with self.changed:
            if settings and settings.get("devices") in ("cpu", "cuda"):
                job["devices"] = settings["devices"]
            job["keep"] = keep
            self.save()
        return job

    def add_master(self, sha, by="push"):
        with self.changed:
            waiting = [j for j in self.jobs("waiting") if j["kind"] == "master"]
            if waiting:
                waiting[0]["sha"] = sha     # one master run at a time is enough: the newest
            else:
                self.data["jobs"].append({"id": self.data["next"], "kind": "master", "pr": None, "sha": sha, "title": "master",
                                          "by": by, "state": "waiting", "queued": int(time.time())})
                self.data["next"] += 1
            self.save()

    def place(self, job, node):
        """Ask for a machine for a waiting job, or any machine with an empty name."""
        with self.changed:
            job["node"] = node or None
            self.save()
        return job

    def update(self, pr, login, keep):
        """Run pull request `pr` again at its head: in place of its waiting or running job, keeping
        the results so far or starting over. A running job is stopped, and the new one goes first."""
        p, problem = self.pull(pr)
        if problem:
            return problem
        with self.changed:
            for j in self.jobs("waiting", "running"):
                if j.get("pr") == pr:
                    if j["state"] == "waiting":
                        j["keep"] = keep
                        self.save()
                        return None
                    j["cancel"] = True
            self.data["jobs"].append({"id": self.data["next"], "kind": "pr", "pr": pr, "title": p.get("title", ""), "by": login,
                                      "state": "waiting", "queued": int(time.time()), "keep": keep, "first": True})
            self.data["next"] += 1
            self.save()
        return None

    def cancel(self, job_id, login):
        with self.changed:
            for j in self.jobs("waiting", "running"):
                if j["id"] == job_id and (j["by"].lower() == login.lower() or self.permission(login) == "admin"):
                    # who cancelled, kept with the job, since a cancel is otherwise hard to account for
                    j["cancelled_by"], j["cancelled_at"] = login, int(time.time())
                    if j["state"] == "waiting" or j.get("external"):
                        j["state"], j["ended"] = "cancelled", int(time.time())
                        # its nodes are told to stop at their next word; none of them works for it any more
                        for v in j.get("nodes", {}).values():
                            if v.get("state") in ("setup", "running", "interrupted"):
                                v["state"] = "cancelled"
                    else:
                        j["cancel"] = True
                    self.save()
                    return True
        return False

    def status(self, job, state, description):
        if job.get("sha"):
            try:
                self.gh.api("POST", f"/repos/{self.cfg.repo}/statuses/{job['sha']}",
                            {"state": state, "context": "benchmark", "description": description[:140],
                             "target_url": f"{self.cfg.reports}/{folder(job)}/"})
            except urllib.error.HTTPError:
                pass

    def take(self, node=None):
        """The job a machine should work on: its running one, else the next waiting one it may take,
        master first. A job asked for on one machine waits for that machine; and a job never starts
        while another job writes the same report folder."""
        first = self.cfg.nodes[0]["name"] if self.cfg.nodes else None
        mine = lambda j: node is None or (j.get("node") or first) == node
        with self.changed:
            running = [j for j in self.jobs("running") if mine(j)]
            if running:
                return running[0]
            if self.cfg.drain and os.path.exists(self.cfg.drain):
                return None
            while True:
                # one run of a pull request at a time, and one writer per folder
                lane = lambda j: f"pr-{j['pr']}" if j["kind"] == "pr" and not variant(j) else folder({**j, "sha": j.get("sha") or "0" * 40})
                busy = {lane(j) for j in self.jobs("running")}
                waiting = [j for j in sorted(self.jobs("waiting"), key=order)
                           if (node is None or j.get("node") in (None, "", node)) and lane(j) not in busy]
                if not waiting:
                    return None
                job = waiting[0]
                if job["kind"] == "pr":
                    # the head when the run starts, not when it was queued
                    p, problem = self.pull(job["pr"])
                    if problem:
                        job["state"], job["note"], job["ended"] = "skipped", problem, int(time.time())
                        self.save()
                        continue
                    job["sha"] = p["head"]["sha"]
                elif job["kind"] == "branch":
                    try:
                        job["sha"] = self.gh.api("GET", f"/repos/{self.cfg.repo}/branches/{urllib.parse.quote(job['ref'], safe='')}")["commit"]["sha"]
                    except urllib.error.HTTPError:
                        job["state"], job["note"], job["ended"] = "skipped", "The branch is gone.", int(time.time())
                        self.save()
                        continue
                job["state"], job["started"] = "running", int(time.time())
                if node is not None:
                    job["asked"] = job.get("node") or ""
                    job["node"] = node
                self.save()
                break
        self.status(job, "pending", "Benchmark running")
        return job

    def report(self, job_id, state):
        with self.changed:
            job = next((j for j in self.jobs("running") if j["id"] == job_id), None)
            if job is None or state not in ("finished", "failed", "cancelled"):
                return False
            job["state"], job["ended"] = state, int(time.time())
            self.save()
        self.status(job, "success" if state == "finished" else "error", {"finished": "Benchmark finished", "failed": "Benchmark failed", "cancelled": "Benchmark cancelled"}[state])
        return True

    def wait(self, predicate, hold):
        with self.changed:
            self.changed.wait_for(predicate, timeout=hold)


def order(job):
    """Updated pull requests first, then master, then in the order queued."""
    return (not job.get("first"), job["kind"] != "master", job["id"])


def public(cfg, j):
    """A job as the API gives it."""
    out = {k: j.get(k) for k in ("id", "kind", "pr", "ref", "sha", "title", "by", "state", "queued", "started", "ended", "note", "cancelled_by", "cancelled_at", "node")}
    out["purpose"] = j.get("purpose", "")
    if j.get("against"):
        out["against"] = j["against"]
    if j.get("label"):
        out["label"] = j["label"]
    if j.get("external"):
        now = int(time.time())
        out["nodes"] = {k: {"host": v.get("host", ""), "state": v.get("state", ""), "joined": v.get("joined"),
                            "quiet": now - v.get("seen", v.get("joined", now))} for k, v in j.get("nodes", {}).items()}
        out["external"] = True
    if j.get("only"):
        out["subset"], out["instances"] = j.get("subset", ""), len(j["only"])
    out |= settings_of(j) | {"keep": j.get("keep", True), "cancelling": bool(j.get("cancel")), "url": f"{cfg.base}/job/{j['id']}",
            "report": f"{reports_of(cfg, j)}/{folder(j)}/" if j.get("sha") and j["state"] != "waiting" else None}
    if is_side(j):
        out["project"] = j["project"]
    return out


def folder(job):
    # the folder a job was started into, once it has one: a later change of naming leaves it as it was
    if job.get("folder"):
        return job["folder"]
    if job.get("external"):
        # run where its users chose, published through the API: a folder of its own, never master's
        target = (f"local-{(job.get('sha') or '')[:8]}" if job["kind"] == "local" else
                  f"pr{job['pr']}" if job["kind"] == "pr" else
                  re.sub(r"[^a-z0-9]+", "-", (job.get("ref") or "").lower()).strip("-")[:16] if job["kind"] == "branch" else (job.get("sha") or "")[:8])
        # ExaModels' are exa-x<id>-..., which the MadNLP builder leaves alone
        return f"{side_of(job).prefix if is_side(job) else 'run'}-x{job['id']}-{target}"[:48].rstrip("-")
    v = variant(job)
    if v:
        target = (f"pr{job['pr']}" if job["kind"] == "pr" else
                  re.sub(r"[^a-z0-9]+", "-", job.get("ref", "").lower()).strip("-")[:12] if job["kind"] == "branch" else (job.get("sha") or "")[:8])
        return f"run-{v}-{target}"[:48].rstrip("-")
    if job["kind"] == "pr":
        # a pull request's results are kept per commit, so a run at a new commit never takes over
        # another commit's; before the run starts its commit is not known yet
        sha = job.get("sha") or ""
        return f"pr-{job['pr']}-{sha[:8]}" if re.fullmatch(r"[0-9a-f]{40}", sha) and sha != "0" * 40 else f"pr-{job['pr']}"
    if job["kind"] == "branch":
        return "run-" + (re.sub(r"[^a-z0-9]+", "-", job["ref"].lower()).strip("-")[:40] or "branch")
    if job["kind"] == "commit":
        return f"run-{job['sha'][:8]}"
    return f"master-{job['sha'][:8]}"


# What ssh says when it cannot connect at all, as opposed to losing a connection it had
NO_CONNECTION = re.compile(r"ssh: (connect to host|Could not resolve)|No route to host|Connection refused|Connection timed out during banner")


class Dispatcher:
    """Runs the queue's jobs on one machine, one at a time, as the runner of the machine would."""

    def __init__(self, cfg, q, node=None):
        self.cfg, self.q = cfg, q
        self.node = node or {"name": None, "remote": cfg.remote, "live": cfg.live}

    def command(self, words):
        if self.node["remote"] == "local":
            return words
        # ssh joins its arguments into one line for the remote shell, so each is quoted
        return ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=30", "-o", "ServerAliveInterval=60", self.node["remote"], shlex.join(words)]

    def unreachable(self, rc):
        # ssh exits 255 when it cannot connect or loses the connection; the machine's commands never do
        return rc == 255 and self.node["remote"] != "local"

    def back_to_waiting(self, job, reason):
        """The machine cannot be reached before the job started on it: the job waits again, placed
        as it was, and the machine is marked down."""
        with self.q.changed:
            job["state"], job["started"] = "waiting", None
            job["node"] = job.pop("asked", job.get("node")) or None
            if not job.get("dispatched"):
                job.pop("folder", None)
            self.q.save()
        self.q.mark_down(self.node["name"], reason)
        return "unreachable"

    def run(self, job):
        unit = f"benchjob-{job['id']}"
        with self.q.changed:
            if job.get("dispatched") and not job.get("folder") and job["kind"] == "pr" and not variant(job):
                # started before results were kept per commit: it carries on in the folder it began in
                job["folder"] = f"pr-{job['pr']}"
            job["folder"] = folder(job)
            self.q.save()
        live = os.path.join(self.node["live"], job["folder"])
        # the machine's own start command takes care of everything around the job there, its
        # preemption of other work included
        # a job started before, and interrupted here, carries on from what it has
        keep = job.get("keep", True) or job.get("dispatched")
        # a job with other settings runs as a run of its branch or commit, so its results go to a folder
        # of their own (the machine lets a pull request's run write only pr-<N>)
        st, kind, pr = settings_of(job), job["kind"], str(job.get("pr") or "")
        if variant(job):
            kind, pr = ("branch" if job["kind"] in ("pr", "branch") else "commit"), ""
        extra = [st["config"], st["options"], st["harness"], st["devices"]] if st != DEFAULTS else []
        # the start command's output, of which the end becomes the job's note if it fails: a refusal
        # on the machine then shows on the job's page
        output = tempfile.TemporaryFile()
        start = self.command([*self.cfg.remote_start, unit, live, job["sha"], kind, pr, "keep" if keep else "fresh", *extra])
        if self.cfg.remote_wait:
            # the job lives on the machine: start it once, then wait on it, again after a restart
            if not job.get("started_on_machine"):
                rc = subprocess.run(start, stdin=subprocess.DEVNULL, stdout=output, stderr=subprocess.STDOUT).returncode
                if rc == 75:
                    output.close()
                    return "busy"
                output.seek(0)
                text = output.read().decode(errors="replace")
                if self.unreachable(rc):
                    output.close()
                    return self.back_to_waiting(job, text.strip())
                self.q.mark_up(self.node["name"])
                if rc != 0:
                    return self.finish(job, "failed", rc, text, False)
                with self.q.changed:
                    job["dispatched"] = job["started_on_machine"] = True
                    self.q.save()
            proc = subprocess.Popen(self.command([*self.cfg.remote_wait, unit]), stdin=subprocess.DEVNULL, stdout=output, stderr=subprocess.STDOUT)
        else:
            # stdin stays open for the whole job: the machine stops the job when it closes, so a lost
            # connection ends the job rather than leaving it running unseen
            proc = subprocess.Popen(start, stdin=subprocess.PIPE, stdout=output, stderr=subprocess.STDOUT)
            was_dispatched = job.get("dispatched")
            with self.q.changed:
                job["dispatched"] = True
                self.q.save()
        stopped = False
        while proc.poll() is None:
            self.q.wait(lambda: any(j["id"] == job["id"] and j.get("cancel") for j in self.q.jobs("running")), 5)
            if not stopped and any(j["id"] == job["id"] and j.get("cancel") for j in self.q.jobs("running")):
                subprocess.run(self.command([*self.cfg.remote_stop, unit]))
                stopped = True
        rc = proc.wait()
        if proc.stdin:
            proc.stdin.close()
        output.seek(max(0, output.seek(0, os.SEEK_END) - 2000))
        tail = output.read().decode(errors="replace")
        output.close()
        if rc == 75 and not stopped:
            # the machine is still cleaning up after this job's previous run: not a failure, try again
            return "busy"
        if self.unreachable(rc) and not stopped:
            if not self.cfg.remote_wait and not was_dispatched and NO_CONNECTION.search(tail):
                # never got to the machine, so the job did not start there
                job["dispatched"] = False
                return self.back_to_waiting(job, tail.strip())
            # the machine went away during the job: the job stays on it, and is waited on again (or
            # carried on from what it has) once the machine can be reached
            with self.q.changed:
                job["lost"] = True
                self.q.save()
            self.q.mark_down(self.node["name"], tail.strip())
            return "unreachable"
        self.q.mark_up(self.node["name"])
        if job.get("lost") and not stopped and rc != 0:
            # back after losing the machine, which no longer knows the job (it restarted): the job
            # starts again there, keeping its results so far
            with self.q.changed:
                job.pop("lost", None)
                job["started_on_machine"] = False
                self.q.save()
            return "interrupted"
        if job.pop("lost", None):
            self.q.save()
        if rc < 0 and not stopped:
            # the connection was killed on this side, e.g. the app is being stopped: not the job's
            # doing, so it stays running, and is waited on (or started) again
            return "interrupted"
        return self.finish(job, "cancelled" if stopped else "finished" if rc == 0 else "failed", rc, tail, stopped)

    def finish(self, job, state, rc, tail, stopped):
        if state == "failed":
            lines = [l for l in re.sub(r"\x1b\[[0-9;]*[A-Za-z]", "", tail).splitlines() if l.strip()]
            with self.q.changed:
                job["note"] = f"exit {rc}: " + " | ".join(lines[-3:])[-400:]
        self.q.report(job["id"], state)
        return state

    # A machine that could not be reached is tried again when the queue changes, at most this often,
    # or at once when someone marks it up. Not on a clock: nothing is retried while nothing changes.
    RETRY_DOWN = 900

    def serve(self):
        name = self.node["name"]
        while True:
            if name is not None and self.q.down(name):
                seen, since = getattr(self.q, "version", 0), self.q.down(name)["since"]
                self.q.wait(lambda: not self.q.down(name) or (getattr(self.q, "version", 0) != seen and time.time() - since >= self.RETRY_DOWN), 3600)
                if self.q.down(name) and (getattr(self.q, "version", 0) == seen or time.time() - since < self.RETRY_DOWN):
                    continue
            self.q.wait(lambda: self.q.jobs("running") or self.q.jobs("waiting"), 3600)
            job = self.q.take(self.node["name"])
            if job is None:
                # nothing this machine may take now: wait for the queue to change
                self.q.wait(lambda: False, 30)
                continue
            if self.run(job) == "busy":
                time.sleep(60)


class Builder:
    """Keeps the report builder running: started with the app, started again if it stops."""

    def __init__(self, cfg):
        self.cfg, self.proc = cfg, None

    def serve(self):
        while True:
            started = time.time()
            self.proc = subprocess.Popen(self.cfg.builder)
            rc = self.proc.wait()
            print(f"the report builder stopped ({rc}); starting it again", flush=True)
            # one that keeps failing at once is not started in a tight loop
            time.sleep(30 if time.time() - started < 60 else 1)


def live_dir(cfg, name):
    """Where the live files of report folder `name` are: uploads and external jobs in the uploads
    root, the runs of the app's machines in the live root. "" if not set up."""
    root = cfg.uploads if name.startswith(("run-up-", *JOB_FOLDERS)) else cfg.live_local
    return os.path.join(root, name) if root else ""


def stalled(cfg, name):
    """Seconds since the live folder `name` said it is running and last had new data, if that is
    longer than `cfg.stall`; else None."""
    if not live_dir(cfg, name) or not re.fullmatch(r"pr-\d+(-[0-9a-f]{8})?|master-[0-9a-f]{8}|run-[a-z0-9-]+", name):
        return None
    path = os.path.join(live_dir(cfg, name), "run.json")
    try:
        state = json.load(open(path)).get("state")
        age = time.time() - os.stat(path).st_mtime
    except (OSError, ValueError, AttributeError):
        return None
    return age if state == "running" and age > cfg.stall else None


def resume_form(cfg, login, name):
    """The button that resumes a stalled run: its pull request again, keeping what it has."""
    e = html.escape
    if not login or not name.startswith("pr-"):
        return ""
    return (f'<form method="post" action="{e(cfg.base)}/update" class="d-inline"><input type="hidden" name="csrf" value="{sign(cfg, "csrf|" + login)}">'
            f'<input type="hidden" name="pr" value="{name[3:]}"><button class="btn btn-sm btn-primary" name="keep" value="1">Resume</button></form>')


def stall_note(cfg, login, name, age):
    action = resume_form(cfg, login, name) or (f'<a href="{html.escape(cfg.base)}/login">Sign in</a> to resume it.' if name.startswith("pr-") else "")
    return (f'<div class="alert alert-warning container mt-2 mb-0">This run is <b>stalled</b>: it says it is running, but '
            f'no new data has arrived for {int(age // 60)} min. {action}</div>')


# The banner's menu as the site writes it, which the app replaces with the signed-in user's
NAV = ('<nav class="app"><details class="menu"><summary aria-label="Menu">☰</summary><div><a href="/queue/">Sign in</a>'
       '<button id="theme" type="button">Light or dark</button></div></details></nav>')


def app_nav(cfg, login):
    """The banner's menu for who is signed in: the same on every page. Collapsed behind one button,
    so the banner stays one line on a phone."""
    e = html.escape
    theme = '<button id="theme" type="button">Light or dark</button>'
    if not login:
        return (f'<nav class="app"><details class="menu"><summary aria-label="Menu">☰</summary><div>'
                f'<a href="{e(cfg.base)}/login">Sign in with GitHub</a><a href="{e(cfg.reports)}/">Reports</a>{theme}</div></details></nav>')
    csrf = sign(cfg, "csrf|" + login)
    return (f'<nav class="app"><details class="menu"><summary aria-label="Menu">{e(login)} ☰</summary><div>'
            f'<a href="{e(cfg.reports)}/">MadNLP</a>' + "".join(f'<a href="{e(side_base(cfg, s))}/">{e(s.name)}</a>' for s in SIDES.values())
            + f'<a href="{e(cfg.base)}/help">How it works</a>{theme}'
            f'<form method="post" action="{e(cfg.base)}/logout"><input type="hidden" name="csrf" value="{csrf}"><button>Sign out</button></form>'
            '</div></details></nav>')


class Links:
    """Each report's long, unguessable address, /<reports>/r/<token>/, which anyone given it can open
    (Sungho): reports are private by not being findable, and the list of them is for members. The
    reports there before this keep their short addresses (`legacy`). Kept in the uploads root."""

    def __init__(self, cfg):
        self.cfg, self.lock = cfg, threading.Lock()
        self.data = None

    @property
    def path(self):
        return os.path.join(self.cfg.uploads, "report-links.json") if self.cfg.uploads else ""

    def root(self):
        return os.path.join(self.cfg.site, urllib.parse.urlsplit(self.cfg.reports).path.strip("/")) if self.cfg.site else ""

    def load(self):
        if self.data is not None:
            return self.data
        try:
            self.data = json.load(open(self.path)) if self.path else {"tokens": {}, "legacy": []}
        except (OSError, ValueError):
            # the first time: every report already there keeps its short address
            root, legacy = self.root(), []
            if root and os.path.isdir(root):
                legacy = [n for n in os.listdir(root) if REPORT.fullmatch(n)]
                archive = os.path.join(root, "archive")
                if os.path.isdir(archive):
                    legacy += ["archive/" + c for c in os.listdir(archive) if re.fullmatch(r"[0-9a-f]{40}", c)]
            self.data = {"tokens": {}, "legacy": sorted(legacy)}
            self.save()
        return self.data

    def save(self):
        if not self.path:
            return
        tmp = self.path + ".tmp"
        with open(tmp, "w") as f:
            json.dump(self.data, f)
        os.replace(tmp, self.path)

    def token_of(self, name):
        with self.lock:
            d = self.load()
            if name not in d["tokens"]:
                d["tokens"][name] = secrets.token_urlsafe(24)
                self.save()
            return d["tokens"][name]

    def name_of(self, token):
        with self.lock:
            return next((n for n, t in self.load()["tokens"].items() if hmac.compare_digest(t, token)), None)

    def public(self, name):
        # without the uploads root to keep the addresses in, everything is as it was: public
        if not self.path:
            return True
        with self.lock:
            return name in self.load()["legacy"]


def site_file(cfg, path):
    """The file of the site for a URL path, or None: nothing outside the site, and no links out of it."""
    if not cfg.site or "\0" in path:
        return None
    root = os.path.realpath(cfg.site)
    target = os.path.realpath(os.path.join(root, urllib.parse.unquote(path).lstrip("/")))
    if target != root and not target.startswith(root + os.sep):
        return None
    if os.path.isdir(target):
        target = os.path.join(target, "index.html")
    return target if os.path.isfile(target) else None


UPLOAD_FILE = re.compile(r"[A-Za-z0-9_.+-]{1,100}(/[A-Za-z0-9_.+-]{1,100}){0,3}")
UPLOAD_KINDS = (".csv", ".toml", ".md", ".txt", ".log")


def receive_results(cfg, archive_path, name, login, repository, state="finished"):
    """Unpack an uploaded results root into a report folder `run-up-<name>`, or say why not.
    Everything in it is untrusted: only regular files of the kinds a run writes, under safe names,
    within limits, and at least one result file with its metadata."""
    if not re.fullmatch(r"[a-z0-9][a-z0-9-]{0,37}", name):
        return None, "Give a name of lowercase letters, digits and -, up to 38 characters."
    folder = f"run-up-{name}"
    target = os.path.join(cfg.uploads, folder)
    if os.path.exists(target):
        try:
            owner = json.load(open(os.path.join(target, "run.json"))).get("uploaded_by", "")
        except (OSError, ValueError):
            owner = ""
        if owner.lower() != login.lower():
            return None, f"{folder} exists, uploaded by someone else; choose another name."
    work = tempfile.mkdtemp(dir=cfg.uploads, prefix=".up-")
    try:
        total, count, results = 0, 0, set()
        try:
            tar = tarfile.open(archive_path, "r:gz")
        except (tarfile.TarError, OSError):
            return None, "The upload is not a .tar.gz archive."
        with tar:
            for m in tar:
                path = m.name.removeprefix("./").strip("/")
                if m.isdir() or not path:
                    continue
                if not m.isreg() or not UPLOAD_FILE.fullmatch(path) or ".." in path.split("/") or not path.endswith(UPLOAD_KINDS):
                    return None, f"Not allowed in an upload: {path[:80]}."
                count, total = count + 1, total + m.size
                if count > 20000 or total > cfg.upload_limit:
                    return None, "The upload is too large."
                dest = os.path.join(work, path)
                os.makedirs(os.path.dirname(dest), exist_ok=True)
                with tar.extractfile(m) as src, open(dest, "wb") as out:
                    shutil.copyfileobj(src, out)
                os.chmod(dest, 0o644)
                if re.fullmatch(rf"[A-Za-z0-9_.+-]+/{solverpages.SET_NAME}_[A-Za-z0-9_.+-]+\.csv", path):
                    results.add(path)
        good = [r for r in results if os.path.exists(os.path.join(work, r + ".meta.toml"))
                and open(os.path.join(work, r)).readline().startswith("case,status")]
        if not good:
            return None, "No result files: expected <machine>/<set>_<config>.csv with its .meta.toml, as run.jl writes them."
        commits = set()
        for r in good:
            m = re.search(r'^madnlp_commit\s*=\s*"([0-9a-f]{40})"', open(os.path.join(work, r + ".meta.toml")).read(), re.M)
            commits.add(m[1] if m else "")
        commit = commits.pop() if len(commits) == 1 else ""
        doc = {"repository": repository, "pr": "", "commit": commit, "title": f"{name} (uploaded by {login})",
               "state": state, "uploaded_by": login, "uploaded_at": int(time.time())}
        with open(os.path.join(work, ".run.json"), "w") as f:
            json.dump(doc, f)
        os.chmod(work, 0o755)
        if not os.path.exists(target):
            os.rename(work, target)
        else:
            # into the same folder, file by file: the builder watches the folder, not its name, so a
            # replaced folder would never be read again
            for dirpath, _, files in os.walk(work):
                rel = os.path.relpath(dirpath, work)
                os.makedirs(os.path.join(target, rel), mode=0o755, exist_ok=True)
                for f in files:
                    if f != ".run.json":
                        os.replace(os.path.join(dirpath, f), os.path.join(target, rel, f))
            os.replace(os.path.join(work, ".run.json"), os.path.join(target, ".run.json"))
        # run.json last, by rename: that is what makes the builder take it
        os.rename(os.path.join(target, ".run.json"), os.path.join(target, "run.json"))
        return folder, None
    finally:
        if os.path.isdir(work):
            shutil.rmtree(work, ignore_errors=True)


DOCS_KINDS = (".html", ".css", ".js", ".json", ".xml", ".txt", ".map", ".svg", ".png", ".jpg", ".gif", ".webp", ".ico", ".woff", ".woff2", ".ttf", ".gz")
DOCS_LIMIT = 64 << 20


DOCS_PARTS = ("docs", "coverage")    # /<package>/docs/ and /<package>/coverage/: each is sent and replaced on its own


SITE_SESSION = 14 * 86400


def site_ticket(cfg, side, use, *fields, seconds):
    """What says who reads a package's own site (`Side.host`), for `use` alone: the app's session is neither
    known to that host nor made by it. `sign_in`: a minute, to hand over a sign-in; `session`: its cookie."""
    payload = base64.urlsafe_b64encode("|".join([*fields, str(int(time.time()) + seconds)]).encode()).decode()
    return payload + "." + sign(cfg, f"{side.host}|{use}|{payload}")


def site_ticket_of(cfg, side, use, value):
    """The fields of a `site_ticket`, or None."""
    payload, _, mac = (value or "").partition(".")
    if not mac or not hmac.compare_digest(sign(cfg, f"{side.host}|{use}|{payload}"), mac):
        return None
    *fields, until = base64.urlsafe_b64decode(payload).decode().split("|")
    return fields if int(until) > time.time() else None


SITE_PATH = re.compile(r"/(?:[A-Za-z0-9_.+@%-][A-Za-z0-9_./+@%-]*)?")      # a path of a site, never //another.host


def site_note(side, text):
    return (f'<!doctype html><html lang="en"><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>{html.escape(side.name)}</title>'
            f'<body style="font-family:system-ui,sans-serif;max-width:36em;margin:4em auto;padding:0 1em"><h1>{html.escape(side.name)}</h1><p>{text}</p></body></html>')


def docs_dir(cfg, side, part="docs"):
    return os.path.join(cfg.uploads, f"{part}-{side.key}")


def docs_versions(cfg, side):
    """The released versions of a package's documentation, `v1.2`, newest first. Each is a part of its own,
    `docs-v1.2`; `docs` is that of its default branch, `dev`."""
    found = (re.fullmatch(rf"docs-(v\d+\.\d+)-{side.key}", n) for n in (os.listdir(cfg.uploads) if cfg.uploads and os.path.isdir(cfg.uploads) else ()))
    return sorted((m[1] for m in found if m), key=lambda v: tuple(map(int, v[1:].split("."))), reverse=True)


PREVIEW_DAYS = 14       # a preview nobody sent again is gone after that, where the call that removes it was missed


def preview_part(name):
    """What a preview `pr-N` is stored as, or None for another name."""
    return f"preview-{name}" if re.fullmatch(r"pr-[1-9]\d{0,5}", name) else None


def remove_docs(cfg, side, part):
    """Take away what was sent as `part`, if there is any."""
    target, old = docs_dir(cfg, side, part), os.path.join(cfg.uploads, f".docs-{secrets.token_hex(8)}")
    with DOCS_LOCK:
        if os.path.isdir(target):
            os.rename(target, old)
    shutil.rmtree(old, ignore_errors=True)


def drop_old_previews(cfg, side):
    for n in os.listdir(cfg.uploads) if cfg.uploads and os.path.isdir(cfg.uploads) else ():
        m = re.fullmatch(rf"(preview-pr-\d+)-{side.key}", n)
        try:
            if m and os.stat(os.path.join(cfg.uploads, n)).st_mtime < time.time() - PREVIEW_DAYS * 86400:
                remove_docs(cfg, side, m[1])
        except OSError:
            pass


def receive_docs(cfg, archive_path, side, part="docs"):
    """The built documentation of a package, or its coverage report, a .tar.gz with index.html at its top, in place of what was
    there: regular files of the kinds a static site has. An error, or None."""
    work = tempfile.mkdtemp(dir=cfg.uploads, prefix=".docs-")
    try:
        total, count = 0, 0
        try:
            with tarfile.open(archive_path, "r:gz") as tar:
                for m in tar:
                    path = m.name.removeprefix("./").strip("/")
                    if m.isdir() or path in ("", ".") or (m.isreg() and os.path.basename(path).startswith(".")):
                        continue   # and the marker files of generators, .nojekyll
                    if not m.isreg() or not re.fullmatch(r"[A-Za-z0-9_.+@/-]+", path) or ".." in path.split("/") or not path.endswith(DOCS_KINDS):
                        return f"Not allowed in the documentation: {path[:80]}."
                    count, total = count + 1, total + m.size
                    if count > 5000 or total > DOCS_LIMIT:
                        return "The documentation is too large."
                    dest = os.path.join(work, path)
                    os.makedirs(os.path.dirname(dest), exist_ok=True)
                    with tar.extractfile(m) as src, open(dest, "wb") as out:
                        shutil.copyfileobj(src, out)
        except (tarfile.TarError, OSError, EOFError):
            return "The upload is not a .tar.gz archive."
        if not os.path.isfile(os.path.join(work, "index.html")):
            return "There is no index.html at the top of the archive."
        os.chmod(work, 0o755)
        os.utime(work)
        target, old = docs_dir(cfg, side, part), work + ".old"
        with DOCS_LOCK:
            if os.path.isdir(target):
                os.rename(target, old)
            os.rename(work, target)
        shutil.rmtree(old, ignore_errors=True)
        return None
    finally:
        shutil.rmtree(work, ignore_errors=True)


DOCS_LOCK = threading.Lock()


RESULT_FILE = re.compile(rf"([A-Za-z0-9_.+-]+)/({solverpages.SET_NAME})_([A-Za-z0-9_.+-]+)\.csv")


def merge_rows(path, lines):
    """Merge result rows into the result file `path`, one row per instance: a row sent again (a
    rerun, or a resumed node) replaces the one there. The header must be run.jl's."""
    if not lines or not lines[0].startswith("case,status"):
        return False
    rows = {}
    head = lines[0]
    if os.path.exists(path):
        with open(path) as f:
            old = f.read().splitlines()
        if old and old[0] != lines[0]:
            # a later version of the benchmark adds columns at the end (t_symbolic): the file takes
            # them, its rows given NaN for them; any other difference is refused
            new_cols, old_cols = lines[0].split(","), old[0].split(",")
            if new_cols[:len(old_cols)] == old_cols:
                pad = ",NaN" * (len(new_cols) - len(old_cols))
                old = [lines[0]] + [x + pad for x in old[1:]]
            elif old_cols[:len(new_cols)] == new_cols:
                head = old[0]          # a node of the earlier version, into a file of the later one
                lines = [old[0]] + [x + ",NaN" * (len(old_cols) - len(new_cols)) for x in lines[1:]]
            else:
                return False
        for line in old[1:]:
            rows[line.split(",", 1)[0]] = line
    for line in lines[1:]:
        if line.strip():
            rows[line.split(",", 1)[0]] = line
    tmp = path + ".tmp"
    with open(tmp, "w") as f:
        f.write(head + "\n" + "".join(r + "\n" for r in rows.values()))
    os.chmod(tmp, 0o644)
    os.replace(tmp, path)
    return True


# A row with one of these is the machine's failure, not the solver's: killed (a hang, out of memory)
# or an error (the worker crashed, the model could not be built). Such an instance is tried again,
# RETRIES more times, on another node where there is one.
MACHINE_FAILURES = ("-100", "-101")
RETRIES = 2


def note_failures(cfg, q, j, node, target, r, lines):
    """For rows a node sent: which node a machine failure happened on, and, for an instance that now
    has a row of another kind, its failure rows from other machines taken away (a retry elsewhere)."""
    try:
        device = re.search(r'^device\s*=\s*"([a-z]+)"', open(os.path.join(target, r[1], f"{r[2]}_{r[3]}.csv.meta.toml")).read(), re.M)[1]
    except (OSError, TypeError):
        device = j.get("devices", "cpu")
    failed_on, fixed = j.setdefault("failed_on", {}), set()
    prov = load_provenance(cfg, j)
    streak, bad_since = j.setdefault("failing", {}), j.setdefault("bad_since", {})
    requeued = set(j.get("requeue", []))
    now = time.time()                # to the fraction: what came before a node's first failure is kept
    for line in lines[1:]:
        f = line.split(",", 2)
        if len(f) < 2:
            continue
        key = f"{device}/{r[2]}/{f[0]}/{r[3]}"
        # every row's node and time (Vole, Sungho), and a node's machine failures in a row
        if prov.get(key, [None, None, None, None])[0:1] != [node] or prov[key][3] != f[1]:
            prov[key] = [node, host_of(j, node), now, f[1]]
            requeued.discard(key)
            if f[1] in MACHINE_FAILURES:
                # the same failure on a second host is the instance's, not a machine's (Papaya, job
                # 244: a solve that throws for an instance throws on every host): it is not tried again
                # and does not count against the node
                hosts = j.setdefault("failed_hosts", {}).setdefault(key, [])
                host = host_of(j, node) or node
                host in hosts or hosts.append(host)
                # an error on two hosts; a kill (a hang, out of memory) after its retries, as a slower
                # machine may yet finish it
                if len(hosts) >= (2 if f[1] == "-101" else RETRIES + 1):
                    instance_failures = j.setdefault("instance_failures", [])
                    key in instance_failures or instance_failures.append(key)
                else:
                    # instances, not rows: one that cannot be built fails in every configuration
                    case = f"{r[2]}/{f[0]}"
                    case in streak.setdefault(node, []) or streak[node].append(case)
                    bad_since.setdefault(node, now)
            else:
                streak[node] = []
        if f[1] in MACHINE_FAILURES:
            failed_on[f"{device}/{r[2]}/{f[0]}/{r[3]}"] = node
            # a retry that failed again lets go of the instance, for another node to try
            retrying = q.__dict__.get("retrying", {}).get(j["id"], {})
            if retrying.get(f"{device}/{r[2]}/{f[0]}") == node:
                retrying.pop(f"{device}/{r[2]}/{f[0]}")
                q.__dict__.get("retry_given", {}).pop((j["id"], f"{device}/{r[2]}/{f[0]}"), None)
        else:
            fixed.add(f[0])
    j["requeue"] = sorted(requeued)
    save_provenance(cfg, j, prov)
    if len(streak.get(node, [])) >= j.get("quarantine_after", QUARANTINE_AFTER) and j["nodes"].get(node, {}).get("state") != "quarantined":
        quarantine(cfg, q, j, node)
    if not fixed:
        return
    for m in os.listdir(target):
        other = os.path.join(target, m, f"{r[2]}_{r[3]}.csv")
        if m == r[1] or not os.path.isfile(other):
            continue
        rows = open(other).read().splitlines()
        keep = rows[:1] + [x for x in rows[1:] if not (x.split(",", 1)[0] in fixed and x.split(",", 2)[1:2] and x.split(",", 2)[1] in MACHINE_FAILURES)]
        if len(keep) != len(rows):
            tmp = other + ".tmp"
            with open(tmp, "w") as out:
                out.write("".join(x + "\n" for x in keep))
            os.chmod(tmp, 0o644)
            os.replace(tmp, other)


# A node whose solves fail for a machine reason this many times in a row is put aside (a GPU already
# full, a broken driver): it is given no more instances and told to leave, and what it sent since its
# first such failure is handed out again to the others (Vole, Sungho).
# A job can have a higher number, for a solver known to crash on a family of instances in a row.
QUARANTINE_AFTER = 3


def host_of(j, node):
    return (j.get("nodes", {}).get(node) or {}).get("host", "")


def provenance_file(cfg, j):
    return os.path.join(cfg.uploads, folder(j), "provenance.json")


def load_provenance(cfg, j):
    """Which node sent each result of a job, and when: {"device/set/case/config": [node, host, time, status]}."""
    try:
        return json.load(open(provenance_file(cfg, j)))
    except (OSError, ValueError):
        return {}


def save_provenance(cfg, j, prov):
    path = provenance_file(cfg, j)
    tmp = path + ".tmp"
    with open(tmp, "w") as f:
        json.dump(prov, f)
    os.replace(tmp, path)


def discarded_file(cfg, j):
    return os.path.join(cfg.uploads, folder(j), "discarded.json")


def without_discarded(cfg, j, target, r, lines):
    """A node's rows less the ones discarded by a rerun: a node sends its whole result file again with
    each new row, so a discarded row would come back; a new row of the instance is taken."""
    try:
        gone = json.load(open(discarded_file(cfg, j)))
    except (OSError, ValueError):
        return lines
    try:
        device = re.search(r'^device\s*=\s*"([a-z]+)"', open(os.path.join(target, r[1], f"{r[2]}_{r[3]}.csv.meta.toml")).read(), re.M)[1]
    except (OSError, TypeError):
        return lines
    return lines[:1] + [x for x in lines[1:] if gone.get(f"{device}/{r[2]}/{x.split(',', 1)[0]}/{r[3]}") != x]


def result_keys(cfg, j):
    """Every result of a job, as (device, set, case, config), read from its result files."""
    root = os.path.join(cfg.uploads, folder(j))
    out = []
    try:
        machines = [m for m in os.listdir(root) if os.path.isdir(os.path.join(root, m))]
    except OSError:
        return out
    for m in machines:
        for fname in os.listdir(os.path.join(root, m)):
            rm = RESULT_FILE.fullmatch(f"{m}/{fname}")
            if not rm:
                continue
            try:
                dev = re.search(r'^device\s*=\s*"([a-z]+)"', open(os.path.join(root, m, fname) + ".meta.toml").read(), re.M)[1]
                out += [(dev, rm[2], x.split(",", 1)[0], rm[3]) for x in open(os.path.join(root, m, fname)).read().splitlines()[1:] if x]
            except (OSError, TypeError):
                continue
    return out


def requeue(cfg, q, j, keys):
    """Hand instances out again, {"device/set/case/config"}: their rows taken out of the job's result
    files, on every machine, and the instances given to the next node that asks."""
    keys = set(keys)
    if not keys:
        return 0
    root = os.path.join(cfg.uploads, folder(j))
    try:
        gone = json.load(open(discarded_file(cfg, j)))
    except (OSError, ValueError):
        gone = {}
    for m in os.listdir(root):
        mdir = os.path.join(root, m)
        if not os.path.isdir(mdir):
            continue
        for fname in os.listdir(mdir):
            rm = RESULT_FILE.fullmatch(f"{m}/{fname}")
            if not rm:
                continue
            try:
                dev = re.search(r'^device\s*=\s*"([a-z]+)"', open(os.path.join(mdir, fname) + ".meta.toml").read(), re.M)[1]
            except (OSError, TypeError):
                continue
            path = os.path.join(mdir, fname)
            rows = open(path).read().splitlines()
            for x in rows[1:]:
                k = f"{dev}/{rm[2]}/{x.split(',', 1)[0]}/{rm[3]}"
                if k in keys:
                    gone[k] = x
            keep = rows[:1] + [x for x in rows[1:] if f"{dev}/{rm[2]}/{x.split(',', 1)[0]}/{rm[3]}" not in keys]
            if len(keep) != len(rows):
                tmp = path + ".tmp"
                with open(tmp, "w") as out:
                    out.write("".join(x + "\n" for x in keep))
                os.chmod(tmp, 0o644)
                os.replace(tmp, path)
    tmp = discarded_file(cfg, j) + ".tmp"
    with open(tmp, "w") as f:
        json.dump(gone, f)
    os.replace(tmp, discarded_file(cfg, j))
    prov = load_provenance(cfg, j)
    for k in keys:
        prov.pop(k, None)
    save_provenance(cfg, j, prov)
    with q.changed:
        j["requeue"] = sorted(set(j.get("requeue", [])) | keys)
        tries = j.setdefault("retries", {})
        for k in keys:
            tries.pop(k, None)
        retrying = q.__dict__.get("retrying", {}).get(j["id"], {})
        given = q.__dict__.get("retry_given", {})
        for k in keys:
            retrying.pop(k.rsplit("/", 1)[0], None)
            given.pop((j["id"], k.rsplit("/", 1)[0]), None)
        q.save()
    return len(keys)


def quarantine(cfg, q, j, node):
    """Put `node` aside: no more instances, told to leave, and what it sent since its first machine
    failure handed out again."""
    since = j.get("bad_since", {}).get(node, 0)
    prov = load_provenance(cfg, j)
    keys = {k for k, (n, _, t, _) in prov.items() if n == node and t >= since} - set(j.get("instance_failures", []))
    with q.changed:
        j["nodes"].setdefault(node, {})["state"] = "quarantined"
        q.save()
    requeue(cfg, q, j, keys)
    print(f"job {j['id']}: node {node} ({host_of(j, node)}) quarantined, {len(keys)} results handed out again", flush=True)


def failure_rows(cfg, j, device):
    """The instances of `j` on `device` whose last row is a machine failure: (set, case, config)."""
    root = os.path.join(cfg.uploads, folder(j))
    found = []
    try:
        machines = sorted(m for m in os.listdir(root) if os.path.isdir(os.path.join(root, m)))
    except OSError:
        return found
    for m in machines:
        for f in sorted(os.listdir(os.path.join(root, m))):
            r = RESULT_FILE.fullmatch(f"{m}/{f}")
            if not r:
                continue
            try:
                meta = open(os.path.join(root, m, f) + ".meta.toml").read()
                lines = open(os.path.join(root, m, f)).read().splitlines()[1:]
            except OSError:
                continue
            if not re.search(rf'^device\s*=\s*"{re.escape(device)}"', meta, re.M):
                continue
            found += [(r[2], line.split(",", 2)[0], r[3]) for line in lines if line.split(",", 2)[1:2] and line.split(",", 2)[1] in MACHINE_FAILURES]
    return found


def next_retry(cfg, q, j, node, device):
    """An instance for `node` to try again, {"set", "case", "configs"}, or None: one whose row is a
    machine failure, tried fewer than RETRIES more times, held by no node still alive, and not failed
    on this node, unless no other node is left to take it."""
    if j["nodes"].get(node, {}).get("state") == "quarantined":
        return None
    # what was handed out again (a rerun, a node put aside) comes first
    by_case = {}
    instance_failures = set(j.get("instance_failures", []))
    for k in j.get("requeue", []):
        dev, set_name, case, config = k.split("/", 3)
        if dev == device and k not in instance_failures:
            by_case.setdefault((set_name, case), []).append(config)
    for (set_name, case), configs in by_case.items():
        if q.claim(j, node, f"{device}/{set_name}/{case}", again=True):
            return {"set": set_name, "case": case, "configs": configs}
    # what a node took and never finished, that node having gone (Papaya, job 231)
    for key, holder in unfinished(cfg, q, j, device):
        if holder != node and q.claim(j, node, key, again=True):
            _, set_name, case = key.split("/", 2)
            return {"set": set_name, "case": case, "configs": [j["nodes"][holder]["config"]]}
    tries, failed_on = j.setdefault("retries", {}), j.setdefault("failed_on", {})
    others = any(k != node and v.get("state") not in ("finished", "failed", "cancelled") and q.alive(j, k) for k, v in j["nodes"].items())
    by_case = {}
    for set_name, case, config in failure_rows(cfg, j, device):
        key = f"{device}/{set_name}/{case}"
        if tries.get(f"{key}/{config}", 0) >= RETRIES or (others and failed_on.get(f"{key}/{config}") == node) or f"{key}/{config}" in instance_failures:
            continue
        by_case.setdefault((set_name, case), []).append(config)
    for (set_name, case), configs in by_case.items():
        if q.claim(j, node, f"{device}/{set_name}/{case}", again=True):
            with q.changed:
                for c in configs:
                    tries[f"{device}/{set_name}/{case}/{c}"] = tries.get(f"{device}/{set_name}/{case}/{c}", 0) + 1
                q.save()
            return {"set": set_name, "case": case, "configs": configs}
    return None


def unfinished(cfg, q, j, device=None):
    """What a node took of `j` and never sent a row for, the node having gone: (key, node), key
    `device/set/case`. A node still working may yet send it."""
    out = []
    for key, holder in j.get("claimed", {}).items():
        dev, set_name, case = key.split("/", 2)
        n = j["nodes"].get(holder, {})
        if (device and dev != device) or not n.get("config") or q.quiet(j, holder) < q.NODE_GONE and n.get("state") not in ("finished", "failed", "cancelled", "quarantined", "gone"):
            continue
        if not solved_already(cfg, j, dev, set_name, case, [n["config"]]):
            out.append((key, holder))
    return out


def record_unfinished(cfg, j):
    """Rows for what the nodes of an ended job took and never finished (Papaya): -100, its node having
    stopped, in the file the node's other rows are in, so that the population stays explicit."""
    for key, holder in j.get("claimed", {}).items():
        dev, set_name, case = key.split("/", 2)
        n = j["nodes"].get(holder, {})
        if not n.get("machine") or not n.get("config") or solved_already(cfg, j, dev, set_name, case, [n["config"]]):
            continue
        path = os.path.join(cfg.uploads, folder(j), n["machine"], f"{set_name}_{n['config']}.csv")
        try:
            with open(path) as f:
                head = f.readline().strip()
        except OSError:
            continue
        with open(path) as f:       # a claim can name another device than the results: a row that is there stays
            if any(line.split(",", 1)[0] == case for line in f):
                continue
        cols = head.split(",")
        zero = {"iters", "nvar", "ncon", "nnzj", "nnzh", "bt_n"}
        row = [case, "-100"] + ["0" if c in zero or c.startswith("n_") else "NaN" for c in cols[2:]]
        merge_rows(path, [head, ",".join(row)])


def solved_already(cfg, j, device, set_name, case, configs):
    """The configurations of an instance whose rows the job already has, from any node, on that device."""
    root = os.path.join(cfg.uploads, folder(j))
    done = set()
    try:
        machines = [m for m in os.listdir(root) if os.path.isdir(os.path.join(root, m))]
    except OSError:
        return done
    for m in machines:
        for c in configs:
            path = os.path.join(root, m, f"{set_name}_{c}.csv")
            try:
                meta = open(path + ".meta.toml").read()
            except OSError:
                continue
            if not re.search(rf'^device\s*=\s*"{re.escape(device)}"', meta, re.M):
                continue
            try:
                with open(path) as f:       # the metadata can come before the first row
                    if any(line.split(",", 1)[0] == case for line in f):
                        done.add(c)
            except OSError:
                continue
    return done


SUBSET_TERM = re.compile(r"(size)=((?:small|medium|large)(?:\+(?:small|medium|large))*)|(constrained)=(yes|no)|(failed|solved|resto)=(ipopt|[a-z0-9-]{1,60})|(suspects)")

_SUSPECTS = {"key": None, "data": {}}


def usual_suspects(cfg, device, top=0.25):
    """The usual suspects on `device` (Sungho): of the finished, full runs of jobs run elsewhere, each
    configuration ranked by how many instances it solved (solved, or to the acceptable level), the
    union of the instances that the best `top` of them failed at least once. Only configurations
    with nearly every instance (90% of the most any has) are ranked, so that a partial run does not
    count. {"set/case": (failed by how many of them, how many of them)}."""
    if not cfg.uploads:
        return {}
    import csv as _csv, glob as _glob
    runs = sorted(_glob.glob(os.path.join(cfg.uploads, "run-x*", "run.json")))
    key = tuple((r, os.stat(r).st_mtime_ns) for r in runs)
    if _SUSPECTS["key"] != key:
        configs = []   # (device, run, config, solved, failed instances, instances)
        for r in runs:
            folder_ = os.path.dirname(r)
            try:
                doc = json.load(open(r))
            except (OSError, ValueError):
                continue
            if doc.get("state") != "finished" or doc.get("only"):
                continue
            rows = {}
            for f in _glob.glob(os.path.join(folder_, "*", "*_*.csv")):
                m = re.fullmatch(rf"({solverpages.SET_NAME})_(.+)\.csv", os.path.basename(f))
                if not m or m[2] == "ipopt":
                    continue
                try:
                    meta = open(f + ".meta.toml").read()
                    dev = (re.search(r'^device\s*=\s*"([a-z]+)"', meta, re.M) or [None, ""])[1]
                    for row in _csv.DictReader(open(f)):
                        rows.setdefault((dev, m[2]), {})[f"{m[1]}/{row['case']}"] = row["status"] in ("1", "2")
                except (OSError, KeyError, ValueError):
                    continue
            for (dev, config), got in rows.items():
                configs.append((dev, os.path.basename(folder_), config, sum(got.values()), {k for k, ok in got.items() if not ok}, len(got)))
        _SUSPECTS.update(key=key, data=configs)
    mine = [c for c in _SUSPECTS["data"] if c[0] == device]
    if not mine:
        return {}
    most = max(c[5] for c in mine)
    full = sorted((c for c in mine if c[5] >= 0.9 * most), key=lambda c: -c[3])
    best = full[:max(1, round(top * len(full)))]
    out = {}
    for c in best:
        for k in c[4]:
            out[k] = (out.get(k, (0, 0))[0] + 1, len(best))
    return {k: (v[0], len(best)) for k, v in out.items()}


def resolve_subset(cfg, subset, instances, sets, device):
    """The instances of a job's subset, from what the site knows now (each report's instances.json,
    the Ipopt reference's ipopt-instances.json): (sorted names, None) or (None, problem). `subset` is
    terms joined by commas, all of which an instance meets: size=small+medium, constrained=yes|no,
    failed=<source>, solved=<source>, resto=<source>, a source being ipopt or a report; `instances`
    a list of names. The list is fixed in the job, as the site's data moves on."""
    root = os.path.join(cfg.site, urllib.parse.urlsplit(cfg.reports).path.strip("/")) if cfg.site else ""
    def catalog(source):
        path = os.path.join(root, "ipopt-instances.json" if source == "ipopt" else os.path.join(source, "instances.json"))
        if source != "ipopt" and not REPORT.fullmatch(source):
            return None
        try:
            return json.load(open(path))
        except (OSError, ValueError):
            return None
    # every instance of the job's sets, with its size and constraints, from the reference
    reference = catalog("ipopt") or {}
    known = {}
    for key, v in reference.items():
        _, set_name, case, _ = key.split("/", 3)
        if set_name in sets:
            known[case] = v
    chosen = set(known)
    for term in [t for t in (subset or "").split(",") if t]:
        m = SUBSET_TERM.fullmatch(term)
        if not m:
            return None, f"Not a subset term: {term[:60]}. Use size=, constrained=, failed=, solved=, resto=, suspects."
        if m[7]:
            # the usual suspects of this device, of the job's sets
            chosen &= {k.split("/", 1)[1] for k in usual_suspects(cfg, device) if k.split("/", 1)[0] in sets}
        elif m[1]:
            chosen = {c for c in chosen if known[c].get("class") in m[2].split("+")}
        elif m[3]:
            chosen = {c for c in chosen if known[c].get("constrained") == (m[4] == "yes")}
        else:
            what, source = m[5], m[6]
            data = catalog(source)
            if data is None:
                return None, f"No instances known for {source}."
            # the source's own results on this device (the reference's on the host), any configuration
            of = {}
            for key, v in data.items():
                dev, set_name, case, _ = key.split("/", 3)
                if set_name in sets and (source == "ipopt" or dev == device):
                    of.setdefault(case, []).append(v)
            test = {"failed": lambda vs: any(not v.get("solved") for v in vs),
                    "solved": lambda vs: all(v.get("solved") for v in vs),
                    "resto": lambda vs: any(v.get("resto") for v in vs)}[what]
            chosen = {c for c in chosen if c in of and test(of[c])}
    if instances:
        names = [n for n in instances if re.fullmatch(r"[A-Za-z0-9_.+-]{1,100}", n)]
        if len(names) != len(instances):
            return None, "Instance names are letters, digits and _ . + - only."
        chosen = (chosen & set(names)) if subset else set(names)
    if not chosen:
        return None, "The subset has no instances."
    return sorted(chosen), None


def display_name(j):
    """A job's short name: its label, else what it runs; local code and a fork's pull request say so
    first, wherever the name shows (Sungho)."""
    name = j.get("label") or j.get("title") or folder(j)
    for flag, mark in (("local", "Local: "), ("fork", "Fork: ")):
        if j.get(flag) and not name.startswith(mark):
            name = mark + name
    return name


def backfill_by(cfg, q):
    """Who started each external job, in the run.json of those written before it said so: once, as
    rewriting one makes the builder rebuild its run."""
    if not cfg.uploads:
        return
    for j in q.data["jobs"]:
        path = os.path.join(cfg.uploads, folder(j), "run.json")
        try:
            if j.get("external") and j.get("sha") and '"by"' not in open(path).read():
                write_run_json(cfg, j)
        except OSError:
            pass


def write_run_json(cfg, j):
    """The run.json of an external job's report folder; replacing it is what makes the builder rebuild."""
    target = os.path.join(cfg.uploads, folder(j))
    os.makedirs(target, mode=0o755, exist_ok=True)
    hosts = sorted({v.get("host", "") for v in j.get("nodes", {}).values()} - {""})
    st = settings_of(j)
    # the device is a column of the list of runs, not part of the name (Sungho)
    what = ", ".join(x for x in (st["config"] if st["config"] != "default" else "", st["options"],
                                 f"{len(j['only'])} instances: {j.get('subset', '')}" if j.get("only") else "") if x)
    # short: the job's label, else what it runs; its note, settings and hosts are in its details (Sungho)
    title = f"Job {j['id']}: {display_name(j)}"
    doc = {"repository": repo_of(cfg, j), "pr": "", "commit": j.get("sha") or "", "title": title, "state": j["state"], "job": j["id"], "by": j.get("by", "")}
    if is_side(j):
        doc["project"] = j["project"]
    if j.get("local"):
        doc["local"] = True          # code not on GitHub: marked everywhere, never a reference
    if j.get("fork"):
        doc["fork"] = j["fork"]      # a fork's pull request: marked, never a reference
    if j.get("only"):
        doc["only"] = j["only"]      # a subset: the report compares over these instances only
    tmp = os.path.join(target, ".run.json")
    with open(tmp, "w") as f:
        json.dump(doc, f)
    os.chmod(tmp, 0o644)
    os.rename(tmp, os.path.join(target, "run.json"))


def receive_job_files(cfg, q, j, node, archive_path, state):
    """Take the files a node of external job `j` sends: result rows merged into the job's files, its
    workers' status as a file of its own, solver logs, metadata and its log. Everything is untrusted,
    checked as an upload is. Returns a problem, or None."""
    target = os.path.join(cfg.uploads, folder(j))
    os.makedirs(target, mode=0o755, exist_ok=True)
    total, count = 0, 0
    try:
        tar = tarfile.open(archive_path, "r:gz")
    except (tarfile.TarError, OSError):
        return "The upload is not a .tar.gz archive."
    with tar:
        members = []
        for m in tar:
            path = m.name.removeprefix("./").strip("/")
            if m.isdir() or not path:
                continue
            if not m.isreg() or not UPLOAD_FILE.fullmatch(path) or ".." in path.split("/") or not path.endswith(UPLOAD_KINDS):
                return f"Not allowed in an upload: {path[:80]}."
            count, total = count + 1, total + m.size
            if count > 20000 or total > cfg.upload_limit:
                return "The upload is too large."
            members.append((path, m))
        for path, m in members:
            data = tar.extractfile(m).read()
            parts = path.split("/")
            r = RESULT_FILE.fullmatch(path)
            if r:
                # a node put aside sends nothing more to the results
                if j.get("nodes", {}).get(node, {}).get("state") == "quarantined":
                    continue
                os.makedirs(os.path.join(target, parts[0]), mode=0o755, exist_ok=True)
                n = j.get("nodes", {}).get(node)
                if n is not None and (n.get("machine"), n.get("config")) != (r[1], r[3]):
                    n["machine"], n["config"] = r[1], r[3]      # where its rows go: for those it never sends
                lines = without_discarded(cfg, j, target, r, data.decode(errors="replace").splitlines())
                merge_rows(os.path.join(target, path), lines)
                note_failures(cfg, q, j, node, target, r, lines)
                continue
            if len(parts) == 2 and parts[1] == "summary.md":
                # each node's workers in a file of its own; summary.md is all of them
                dest = os.path.join(target, parts[0], "workers", f"{node}.md")
            elif len(parts) == 1 and path.endswith(".log"):
                # each node's log of its own, for the workers page; job.log is the one that sent last
                nodes_dir = os.path.join(target, "nodes")
                os.makedirs(nodes_dir, mode=0o755, exist_ok=True)
                with open(os.path.join(nodes_dir, f".{node}.log.tmp"), "wb") as out:
                    out.write(data)
                os.replace(os.path.join(nodes_dir, f".{node}.log.tmp"), os.path.join(nodes_dir, f"{node}.log"))
                dest = os.path.join(target, "job.log")
            elif path.endswith(".complete"):
                continue                                       # a node does not know the whole job
            else:
                dest = os.path.join(target, path)
            os.makedirs(os.path.dirname(dest), mode=0o755, exist_ok=True)
            tmp = dest + ".tmp"
            with open(tmp, "wb") as out:
                out.write(data)
            os.chmod(tmp, 0o644)
            os.replace(tmp, dest)
    # the combined workers' status of every machine
    for machine in os.listdir(target):
        wdir = os.path.join(target, machine, "workers")
        if not os.path.isdir(wdir):
            continue
        lines = []
        for f in sorted(os.listdir(wdir)):
            m = re.match(r"^```\n(.*?)\n```", open(os.path.join(wdir, f)).read(), re.S)
            nid = f[:-3]
            # a node that has finished, stopped or gone silent has released its workers: only the
            # others are listed
            if m and j.get("nodes", {}).get(nid, {}).get("state") not in ("finished", "cancelled", "failed", "interrupted") and (nid == node or q.alive(j, nid)):
                host = j.get("nodes", {}).get(nid, {}).get("host", "")
                lines.append(f"node {host} ({nid[:4]}):" if host else f"node {nid}:")
                lines.extend(m[1].split("\n"))
        tmp = os.path.join(target, machine, ".summary.md")
        with open(tmp, "w") as out:
            out.write("```\n" + "\n".join(lines) + "\n```\n")
        os.replace(tmp, os.path.join(target, machine, "summary.md"))
    write_run_json(cfg, j)
    return None


def sign(cfg, value):
    return hmac.new(cfg.session_key, value.encode(), hashlib.sha256).hexdigest()


def session(cfg, value):
    """The login of a session cookie, or None if it is forged or expired."""
    try:
        payload, mac = value.rsplit(".", 1)
        if not hmac.compare_digest(sign(cfg, payload), mac):
            return None
        login, expires = base64.urlsafe_b64decode(payload).decode().split("|")
        return login if int(expires) > time.time() else None
    except (ValueError, UnicodeDecodeError):
        return None


def new_session(cfg, login, days=14):
    payload = base64.urlsafe_b64encode(f"{login}|{int(time.time()) + days * 86400}".encode()).decode()
    return payload + "." + sign(cfg, payload)


def command(cfg, body):
    """Whether a comment asks for a benchmark: `@<bot> benchmark` on a line of its own."""
    names = "|".join(re.escape(b) for b in cfg.bots)
    return re.search(rf"^\s*@({names})(\[bot\])?\s+benchmark\s*$", body or "", re.I | re.M) is not None


# times in the reader's own time zone, as report.js does on the reports' pages
LOCAL_TIMES = ("<script>document.querySelectorAll('time.lt').forEach(t=>{const d=new Date(t.getAttribute('datetime'));if(isNaN(d))return;"
               "const p=n=>String(n).padStart(2,'0');t.textContent=d.getFullYear()+'-'+p(d.getMonth()+1)+'-'+p(d.getDate())+' '+p(d.getHours())+':'+p(d.getMinutes());"
               "t.title=t.getAttribute('datetime')})</script>")


def shell(cfg, login, title, body, message=""):
    """Every page of the app: the banner of the reports, with the app's links and the signed-in user."""
    e, r = html.escape, html.escape(cfg.reports)
    note = f'<div class="alert alert-warning">{e(message)}</div>' if message else ""
    return ('<!doctype html><html lang="en"><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">'
            f'<title>{e(title)}: MadSuite benchmarks</title><link rel="icon" href="{r}/favicon.ico" sizes="any"><script src="{r}/theme.js"></script>'
            f'<link rel="stylesheet" href="{r}/bootstrap.min.css"><link rel="stylesheet" href="{r}/style.css"><body>'
            f'<header class="site"><div class="container"><a class="brand" href="/"><img src="{r}/madsuite-logo.svg" alt="MadSuite" class="logo"> benchmarks</a>'
            f'{app_nav(cfg, login)}</div></header>'
            f'<main class="container py-3">{note}{body}</main>{LOCAL_TIMES}</body></html>')


def packages(cfg):
    """The packages benchmarked here, as (name, what is timed, address, repository): the landing page
    lists them, and a new one is a line here."""
    return [("MadNLP", "nonlinear programming solver: solve times, iterations and failures", cfg.reports, cfg.repo),
            *((s.name, s.about, side_base(cfg, s), s.repo) for s in SIDES.values())]


def landing_page(cfg, login):
    """benchmark.madsuite.org: which package (Sungho)."""
    e = html.escape
    cards = "".join(f'<div class="col"><a class="card h-100 text-decoration-none" href="{e(url)}/"><div class="card-body">'
                    f'<h2 class="h5">{e(name)}</h2><p class="m mb-0">{e(what)}</p></div></a></div>'
                    for name, what, url, _ in packages(cfg))
    body = (f'<h1 class="h3">MadSuite benchmarks</h1><p class="m">Which package?</p>'
            f'<div class="row row-cols-1 row-cols-md-2 g-3">{cards}</div>')
    return shell(cfg, login, "Packages", body)


def help_page(cfg, login):
    """How the site works, for anyone: who may use it, running a benchmark, runs and reports, the API.
    How to run a node is MadNLPBenchmark.jl's, linked from here."""
    e, org = html.escape, html.escape(cfg.repo.split("/")[0])
    harness = "https://github.com/madsuite-org/MadNLPBenchmark.jl#readme"
    api = [("GET me", "who you are and whether you can run jobs"),
           ("GET jobs, GET jobs/&lt;id&gt;", "jobs, with each node's state (setup, running, ...) and the seconds since it was heard from (quiet)"),
           ('POST jobs {"external": true, "branch"|"pr"|"commit"|"master": ..., "devices", "options", "sets", "subset", "instances", "note", "label"}',
            "create a job (what madbench new does; \"project\" names a package other than MadNLP); answers its number and its token"),
           ("GET packages", "the packages benchmarked: repository, harness, sets, configurations, address"),
           ("POST jobs/&lt;id&gt;/cancel, …/note, …/label, …/reopen", "cancel a job; change its note or label; run a failed job again, keeping its results"),
           ('POST jobs/&lt;id&gt;/failures {"failures": 10}', "how many machine failures in a row put a node of the job aside, 3 unless set"),
           ("POST jobs/&lt;id&gt;/token", "replace a job's token, for one that leaked: answers the new one, and the old one stops working"),
           ('GET reports, POST reports {"title", "runs": [JOB, {"job": JOB, "label": "..."}], "project"}', "list or make reports: the first run is the first column; up to 12. A run of a package other than MadNLP can have several configurations: \"config\" takes one of them as the column; runs of different sets given one label are one column"),
           ("GET, PATCH, DELETE reports/&lt;id&gt;", "read, change (title, runs) or delete a report"),
           ("GET suspects?device=cpu|cuda", "the usual suspects: of the finished full runs, each configuration ranked by instances solved, what the best quarter of them failed at least once")]
    rows = "".join(f"<tr><td class=\"l\"><code>{a}</code></td><td class=\"l\">{b}</td></tr>" for a, b in api)
    body = f'''<h1>How it works</h1>
<p>This site coordinates benchmark jobs of <a href="https://github.com/{e(cfg.repo)}">{e(cfg.repo)}</a>, collects their results and
shows them as runs and reports. It runs no benchmark itself: <b>a job runs on the machines its creator starts nodes on</b>; the site
hands out the instances, merges the results and builds the pages.</p>
<ul>{"".join(f'<li><b>{e(n)}</b> ({e(a)}): <a href="https://github.com/{e(r)}">{e(r)}</a>, its harness <a href="{e(h)}#readme">{e(h.rsplit("/", 1)[1])}</a>, its runs and reports at <a href="{e(u)}/">{e(u)}/</a>.</li>'
           for n, a, u, r, h in [("MadNLP", "nonlinear programming solver: solve times, iterations and failures, with Ipopt as the reference", cfg.reports, cfg.repo, "https://github.com/madsuite-org/MadNLPBenchmark.jl")]
                               + [(x.name, x.about, side_base(cfg, x), x.repo, x.harness) for x in SIDES.values() if not x.private])
           + "".join(f'<li><b>{e(x.name)}</b>: its runs and reports at <a href="{e(side_base(cfg, x))}/">{e(side_base(cfg, x))}/</a>.</li>' for x in SIDES.values() if x.private)}</ul>
{install_card(cfg)}
<h2>Who can use it</h2>
<p>Any member of {org}, and anyone with write access to {e(cfg.repo)}, signs in with GitHub to see the runs and reports and to make
jobs and reports. A run or a report is open to anyone given its link (<i>Copy link</i> on its page); nothing else is public, and the
site is not indexed.</p>
<h2>Running a benchmark</h2>
<p>Everything goes through <code>madbench</code> (above). A GitHub token is needed to create a job (<code>gh auth login</code>, or
<code>BENCHMARK_TOKEN</code>); a node needs only the job's file, which <code>madbench new</code> writes to <code>~/.config/madbench</code>.</p>
<ol>
<li><b>Create a job</b>: <code>madbench new PACKAGE REF --note="what it is for"</code>. <code>REF</code> is main (or master), a
branch, a commit or a pull request (a fork's too, marked as such); <code>--local=PATH</code> takes a checkout of your own (marked as
local code, and never a reference). <code>--devices=cpu</code> or <code>cuda</code> (one per job), <code>--sets</code>,
<code>--instances</code>, <code>--config</code> and <code>--label</code> fix the rest. <code>madbench packages</code> lists the
packages, their sets and configurations.</li>
<li><b>Start nodes</b>, as many as you like, at once or later: <code>madbench up JOB</code> on a machine (<code>-d</code> in the
background), or <code>madbench up JOB --slurm=N --sbatch="--partition=… --gres=gpu:1 --time=06:00:00"</code> on a cluster. Each node
asks the site for instances, sends results as it goes, and leaves when nothing is left. A preempted batch job carries on where it
stopped; one stopped at its time limit or failing is replaced, and one unfit for the job (a GPU taken) is replaced on another
host. <code>madbench config depot=… src=… hsl=…</code> sets where nodes keep the compiled packages and the set-up commits (on a
cluster, its shared file system) and a licensed HSL_jll.</li>
<li><b>Follow and compare</b>: <code>madbench status JOB</code>, <code>madbench report PACKAGE "title" JOB JOB…</code>, and
<code>madbench down JOB</code> to stop the nodes and batch jobs <code>madbench</code> started for it.</li>
</ol>
<p>A job's page shows its progress and, under <i>Workers</i>, each node and what it solves: click a node for its log, an instance for
its solver log, as it is written.</p>
<h2>Runs and reports</h2>
<p>A <b>run</b> is a job's results; its page shows that run alone. A <b>report</b> compares runs: its columns are the runs it is made of,
each named by a label (a job's <code>--label</code> by default), and every table counts only the instances that every column has.
Make one with <i>Add column</i> on a report's page or through the API below, and share it by its link.</p>
<h2>API</h2>
<p><code>{e(cfg.base)}/api/</code>, with <code>Authorization: Bearer &lt;GitHub token&gt;</code>; JSON in and out.</p>
<div class="wide"><table class="table table-sm"><tbody>{rows}</tbody></table></div>'''
    return shell(cfg, login, "How it works", body)


def signin(cfg, message="", side=None):
    if side is not None:         # on the way to a package's own site
        return shell(cfg, None, "Sign in", '<div class="card mx-auto mt-4" style="max-width:32em"><div class="card-body"><h1 class="h4">Sign in</h1>'
                     f'<p>{html.escape(side.name)} is for members of {html.escape(side.repo.split("/")[0])} for now.</p>'
                     f'<a class="btn btn-primary" href="{html.escape(cfg.base)}/login">Sign in with GitHub</a></div></div>', message)
    body = ('<div class="card mx-auto mt-4" style="max-width:32em"><div class="card-body"><h1 class="h4">Sign in</h1>'
            f'<p>Sign in with GitHub to see the benchmark runs and jobs. Any member of {html.escape(cfg.repo.split("/")[0])}, '
            f'and anyone with write access to {html.escape(cfg.repo)}, can. A report is open to anyone given its link.</p>'
            f'<a class="btn btn-primary" href="{html.escape(cfg.base)}/login">Sign in with GitHub</a></div></div>')
    return shell(cfg, None, "Sign in", body, message)


STATE_BADGE = {"running": "primary", "waiting": "secondary", "finished": "success", "failed": "danger", "cancelled": "warning", "skipped": "light"}


def badge(j, cfg=None):
    if cfg is not None and j["state"] == "running" and j.get("sha") and stalled(cfg, folder(j)) is not None:
        return '<span class="badge text-bg-warning">stalled</span>'
    state = "cancelling" if j.get("cancel") and j["state"] == "running" else j["state"]
    return f'<span class="badge text-bg-{STATE_BADGE.get(j["state"], "secondary")}">{html.escape(state)}</span>'


def describe(j):
    """What a job runs besides its commit: its harness, configuration, options and devices."""
    st, out = settings_of(j), []
    if st["harness"]:
        out.append(f"harness {st['harness']}")
    if st["config"] != "default":
        out.append(st["config"])
    if st["options"]:
        out.append(st["options"])
    if st["devices"] != DEFAULTS["devices"]:
        out.append({"cpu": "CPU only", "cuda": "GPU only", "amdgpu": "AMD GPU"}[st["devices"]])
    return ", ".join(out)


def name(cfg, j):
    base = {"pr": f'#{j["pr"]}', "branch": j.get("ref", ""), "commit": (j.get("sha") or j.get("ref", ""))[:8]}.get(j["kind"], "master")
    # an experiment is named by what it tries, then what it runs on
    return f"{describe(j)} on {base}" if describe(j) else base


def when(t):
    """A time for a page: in UTC here, shown in the reader's own time zone by report.js (Sungho)."""
    if not t:
        return ""
    return (f'<time class="lt" datetime="{time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(t))}">'
            f'{time.strftime("%Y-%m-%d %H:%M", time.gmtime(t))} UTC</time>')


def cancel_button(cfg, q, login, j):
    """Cancel, for a waiting or running job, to whoever queued it and to admins."""
    if not login or j["state"] not in ("waiting", "running") or j.get("cancel"):
        return ""
    if j["by"].lower() != login.lower() and q.permission(login) != "admin":
        return ""
    return (f'<form method="post" action="{html.escape(cfg.base)}/cancel" class="d-inline"><input type="hidden" name="csrf" value="{sign(cfg, "csrf|" + login)}">'
            f'<input type="hidden" name="id" value="{j["id"]}"><button class="btn btn-sm btn-outline-danger">Cancel</button></form>')


def commits_panel(cfg, q, name):
    """On a report of one commit of a pull request: its other commits' reports, and any newer run
    of it that is waiting or running, so that a rerun never silently stands for these results."""
    m = re.fullmatch(r"pr-(\d+)(?:-([0-9a-f]{8}))?", name)
    if not m or not cfg.site:
        return ""
    pr, sha = m[1], m[2]
    root = os.path.join(cfg.site, urllib.parse.urlsplit(cfg.reports).path.strip("/"))
    try:
        others = sorted((n for n in os.listdir(root) if re.fullmatch(rf"pr-{pr}(-[0-9a-f]{{8}})?", n) and n != name),
                        key=lambda n: os.stat(os.path.join(root, n)).st_mtime, reverse=True)
    except OSError:
        others = []
    e, out = html.escape, []
    newer = [j for j in q.jobs("waiting", "running") if j["kind"] == "pr" and str(j.get("pr")) == pr and not variant(j)
             and (j.get("sha") or "")[:8] != sha]
    if newer:
        j = newer[0]
        what = f"a run of {e((j.get('sha') or '')[:8])} is in progress" if j["state"] == "running" else "a run of its latest commit is waiting"
        out.append(f'For #{pr}, {what}; this page shows {e(sha or "the earlier")} commit\'s results.')
    if others:
        links = ", ".join(f'<a href="../{e(n)}/">{e(n[len(f"pr-{pr}-"):] if n != f"pr-{pr}" else "before per-commit reports")}</a>' for n in others)
        out.append(f"Other commits of #{pr}: {links}.")
    return f'<div class="container mt-2"><div class="alert alert-info py-2 mb-0">{" ".join(out)}</div></div>' if out else ""


REPORT = re.compile(r"(pr-\d+(-[0-9a-f]{8})?|run-[a-z0-9-]+|master-[0-9a-f]{8}|report-\d+)")


LABEL = re.compile(r"[A-Za-z0-9 #()._+-]{1,40}")


def set_label(cfg, q, j, label):
    """A job's label: its title, and its column's name in a report unless the report names it. Why
    not, or None."""
    label = " ".join(str(label or "").split())
    if label and not LABEL.fullmatch(label):
        return "A label has letters, digits, spaces and # ( ) . _ + - only, up to 40."
    with q.changed:
        j["label"] = label
        q.save()
    if j.get("external"):
        write_run_json(cfg, j)
    return None


# Reports: compositions of runs (Sungho), made and changed through the API. Kept in the uploads
# root, reports.json, each with a folder report-<id> whose report.toml the builder reads.
def reports_file(cfg):
    return os.path.join(cfg.uploads, "reports.json") if cfg.uploads else ""


def load_reports(cfg):
    try:
        return json.load(open(reports_file(cfg)))
    except (OSError, ValueError):
        return {"next": 1, "reports": {}}


def save_reports(cfg, data):
    tmp = reports_file(cfg) + ".tmp"
    with open(tmp, "w") as f:
        json.dump(data, f)
    os.replace(tmp, reports_file(cfg))


def write_report_spec(cfg, r):
    """report.toml for the builder: its title, the runs' folders and their columns' labels."""
    q = lambda v: '"' + v.replace("\\", "\\\\").replace('"', '\\"') + '"'
    target = os.path.join(cfg.uploads, f"report-{r['id']}")
    os.makedirs(target, mode=0o755, exist_ok=True)
    text = (f"title = {q(r['title'])}\nruns = [{', '.join(q(c['folder']) for c in r['runs'])}]\n"
            f"labels = [{', '.join(q(c['label']) for c in r['runs'])}]\n")
    tmp = os.path.join(target, ".report.toml")
    with open(tmp, "w") as f:
        f.write(text)
    os.chmod(tmp, 0o644)
    os.replace(tmp, os.path.join(target, "report.toml"))


def side_jobs(cfg, q, side):
    """`{number: job}` of every run of a package: the queue's, and those that have left its list (it keeps
    the last 50 of all packages), read back from their run folders."""
    out = {j["id"]: j for j in q.data["jobs"] if j.get("project") == side.key}
    try:
        names = [n for n in os.listdir(cfg.uploads) if re.fullmatch(rf"{side.prefix}-x\d+-[a-z0-9-]{{0,40}}", n)]
    except (OSError, TypeError):
        return out
    for n in names:
        jid, root = int(re.match(rf"{side.prefix}-x(\d+)", n)[1]), os.path.join(cfg.uploads, n)
        if jid in out:
            continue
        try:
            with open(os.path.join(root, "run.json")) as f:
                doc, at = json.load(f), int(os.fstat(f.fileno()).st_mtime)
        except (OSError, ValueError):
            continue
        files = {(d, m[2]): os.path.join(root, d, f) for d in sorted(os.listdir(root)) if os.path.isdir(os.path.join(root, d)) and d not in ("nodes", "logs")
                 for f in sorted(os.listdir(os.path.join(root, d))) for m in [re.fullmatch(rf"({solverpages.SET_NAME})_([A-Za-z0-9_.+-]+)\.csv", f)] if m}
        devices = set()
        for path in {os.path.dirname(p): p for p in files.values()}.values():       # one of each machine's
            try:
                with open(path + ".meta.toml") as f:
                    devices |= set(re.findall(r'^device\s*=\s*"([a-z]+)"', f.read(), re.M))
            except OSError:
                pass
        # the solver's own configurations first, then the reference solvers
        config = sorted({c for _, c in files}, key=lambda c: (c in CONFIG_LABELS, c != "default", c))
        out[jid] = {"id": jid, "folder": n, "kind": "commit", "pr": None, "ref": doc.get("commit"), "sha": doc.get("commit") or "", "project": side.key,
                    **({"repo": doc["repository"]} if side.former and doc.get("repository") in (side.repo, side.former) else {}),
                    "title": re.sub(r"^Job \d+: ", "", str(doc.get("title") or "")), "by": str(doc.get("by") or ""), "state": "finished", "queued": at, "started": at,
                    "ended": at, "external": True, "nodes": {}, "devices": ",".join(sorted(devices)) or "cpu", "config": ",".join(config) or "default", "gone": True,
                    "sets": ",".join(sorted({re.match(solverpages.SET_NAME, os.path.basename(p))[0] for p in files.values()})) or side.sets,
                    **({"local": True} if doc.get("local") else {}), **({"fork": doc["fork"]} if doc.get("fork") else {})}
    return out


def guest_jobs(cfg, side, only=None):
    """`{number: job}` of MadNLP's runs that have one of the configurations `side.refs`, those alone: a reference
    solver's results, to stand beside a package's own in a report. Of the jobs `only`, where given."""
    out = {}
    try:
        names = [n for n in os.listdir(cfg.uploads) if (m := re.fullmatch(r"run-x(\d+)-[a-z0-9-]{1,40}", n)) and (only is None or int(m[1]) in only)] if side.refs else []
    except (OSError, TypeError):
        return out
    for n in names:
        root, have = os.path.join(cfg.uploads, n), {}
        for f in glob.glob(os.path.join(glob.escape(root), "*", "*.csv")):
            m = re.fullmatch(rf"({solverpages.SET_NAME})_([A-Za-z0-9_.+-]+)\.csv", os.path.basename(f))
            if m and m[2] in side.refs:
                have.setdefault(m[2], set()).add(m[1])
        if not have:
            continue
        doc = {}
        try:
            with open(os.path.join(root, "run.json")) as f:
                doc = json.load(f)
        except (OSError, ValueError):
            pass
        jid, at = int(re.match(r"run-x(\d+)", n)[1]), int(os.stat(root).st_mtime)
        out[jid] = {"id": jid, "folder": n, "kind": "commit", "sha": str(doc.get("commit") or ""), "title": re.sub(r"^Job \d+: ", "", str(doc.get("title") or "")), "state": "finished",
                    "queued": at, "started": at, "ended": at, "external": True, "gone": True, "config": ",".join(sorted(have)), "sets": ",".join(sorted(set().union(*have.values())))}
    return out


def old_run_folder(cfg, job):
    """The run folder `run-x<job>-...` in the uploads root of a job no longer in the queue's list, or None."""
    try:
        found = sorted(n for n in os.listdir(cfg.uploads) if re.fullmatch(rf"run-x{job}-[a-z0-9-]+", n)
                       and os.path.isfile(os.path.join(cfg.uploads, n, "run.json")))
    except (OSError, TypeError):
        return None
    return found[0] if len(found) == 1 else None


def column_key(c):
    """What names a column of a report: its job's number, with its configuration where it is one of several."""
    return f"{c['job']}:{c['config']}" if c.get("config") else str(c["job"])


def side_report_runs(cfg, q, side, given):
    """`report_runs` for a package the app renders itself. A run of it can have several configurations,
    each a column of its own: {job, config, label}, or a job alone for all of its (a reference solver the
    report has already is not taken twice). Runs of the same configuration given one label are one column,
    with the sets of them all (Sungho): a benchmark run as several jobs is one table."""
    if not isinstance(given, list) or not given:
        return None, "runs is a list of jobs, a number or {\"job\": N, \"config\": \"...\", \"label\": \"...\"} each."
    jobs, out = side_jobs(cfg, q, side), []
    jobs.update(guest_jobs(cfg, side, {n for g in given for n in [g.get("job") if isinstance(g, dict) else g] if isinstance(n, int) and n not in jobs}))
    same = lambda config: side.renamed.get(config, config)
    sets_of = lambda j: set((j.get("sets") or side.sets).split(","))
    for g in given:
        g = {"job": g} if isinstance(g, int) and not isinstance(g, bool) else g
        if not isinstance(g, dict) or set(g) - {"job", "config", "label", "folder"}:
            return None, "Each of runs is a job's number, or {\"job\": N, \"config\": \"...\", \"label\": \"...\"}."
        j = jobs.get(g.get("job")) if isinstance(g.get("job"), int) else None
        if j is None or not (j.get("sha") or j.get("folder")) or j["state"] == "waiting":
            return None, f"There is no run of job {g.get('job')} of {side.name}."
        configs, asked, label = (j.get("config") or "default").split(","), str(g.get("config") or ""), " ".join(str(g.get("label") or "").split())
        if asked and asked not in configs:
            return None, f"Job {j['id']} has no configuration {asked}: it has {', '.join(configs)}."
        for config in [asked] if asked else configs:
            ref = CONFIG_LABELS.get(config)
            if not asked and ref and len(configs) > 1 and any(same(c.get("config")) == same(config) and sets_of(jobs[c["job"]]) & sets_of(j) for c in out):
                continue
            base = label or (j.get("label") or f"job {j['id']}")
            name_ = (label if asked and label else ref or base + config_suffix(side, config))
            if not LABEL.fullmatch(name_):
                return None, "A label has letters, digits, spaces and # ( ) . _ + - only, up to 40."
            out.append({"job": j["id"], "folder": folder(j), "label": name_, **({"config": config} if len(configs) > 1 else {})})
    if len({c["label"] for c in out}) > 12:
        return None, "A report has up to 12 columns."
    config_of = lambda c: same(c.get("config") or jobs[c["job"]].get("config") or "default")
    for i, c in enumerate(out):
        for d in out[:i]:
            if c["label"] == d["label"] and (side.pages is exa or config_of(c) != config_of(d) or sets_of(jobs[c["job"]]) & sets_of(jobs[d["job"]])):
                return None, f"Two columns have the same label, {c['label']}: give one of them another. Runs share a column only with one configuration and different sets."
    return out, None


def report_runs(q, given):
    """The columns of a report from what was given, [{job, label}] or job numbers: ([{job, folder,
    label}], None) or (None, problem). Every job must have a report of its own (a run)."""
    if not isinstance(given, list) or not 1 <= len(given) <= 12:
        return None, "runs is a list of 1 to 12 jobs, a number or {\"job\": N, \"label\": \"...\"} each."
    out = []
    for g in given:
        job, label = (g, "") if isinstance(g, int) else (g.get("job"), str(g.get("label") or "")) if isinstance(g, dict) else (None, "")
        j = next((x for x in q.data["jobs"] if isinstance(job, int) and x["id"] == job), None)
        if j is None:
            # a job old enough to have left the queue's list still has its run folder (with its run.json)
            old = old_run_folder(q.cfg, job) if isinstance(job, int) and not isinstance(job, bool) else None
            if old is None:
                return None, f"There is no run of job {job}."
            label = " ".join(label.split()) or f"job {job}"
            if not LABEL.fullmatch(label):
                return None, "A label has letters, digits, spaces and # ( ) . _ + - only, up to 40."
            out.append({"job": job, "folder": old, "label": label})
            continue
        if not (j.get("sha") or j.get("folder")) or j["state"] == "waiting":
            return None, f"There is no run of job {job}."
        label = " ".join(label.split()) or j.get("label") or f"job {j['id']}"
        if not LABEL.fullmatch(label):
            return None, "A label has letters, digits, spaces and # ( ) . _ + - only, up to 40."
        out.append({"job": j["id"], "folder": folder(j), "label": label})
    if len({c["label"] for c in out}) != len(out):
        return None, "Two columns have the same label."
    return out, None


def public_report(cfg, r, links=None):
    out = {k: r[k] for k in ("id", "title", "runs", "by", "created")}
    out["url"] = f"{side_base(cfg, r['project']) if r.get('project') in SIDES else cfg.reports}/report-{r['id']}/"
    if r.get("project") in SIDES:
        out["project"] = r["project"]
        return out
    if links is not None and links.path:
        name = "report-" + str(r["id"])
        out["link"] = f"{cfg.reports.rstrip('/')}/r/{links.token_of(name)}/"
    return out


def change_report(cfg, q, rid, add=None, label="", remove=None):
    """Add a column to report `rid`, a run by its job's number (or `N:config`, one configuration of it), or
    take one away. Why not, or None."""
    with q.changed:
        store = load_reports(cfg)
        r = store["reports"].get(str(rid))
        if r is None:
            return "There is no such report."
        side = SIDES.get(r.get("project") or "")
        columns = r["runs"]
        if side is not None:
            # a report from before columns were configurations: its runs' configurations, each a column
            columns, problem = side_report_runs(cfg, q, side, columns)
            if problem:
                return problem
        given = [{k: c[k] for k in ("job", "config", "label") if c.get(k)} for c in columns
                 if c["label"] not in {x["label"] for x in columns if column_key(x) == str(remove)}]         # with every run of it
        if add is not None:
            job, _, config = str(add).partition(":")
            if any(column_key(c) == str(add) for c in given):
                return f"Job {job}{', ' + config if config else ''} is a column already."
            given.append({"job": int(job), "label": label, **({"config": config} if config else {})})
        if not given:
            return "A report keeps at least one column."
        runs, problem = side_report_runs(cfg, q, side, given) if side is not None else report_runs(q, given)
        if problem:
            return problem
        r["runs"] = runs
        save_reports(cfg, store)
        if side is None:
            write_report_spec(cfg, r)
    return None


def column_choices(side, jobs):
    """What can be a column of a report, newest first: [(`N` or `N:config`, its description)]."""
    out = []
    for j in sorted((j for j in jobs if (j.get("sha") or j.get("folder")) and j["state"] != "waiting"), key=lambda j: -j["id"])[:300]:
        what, configs = f'Job {j["id"]}: {(j.get("label") or j.get("title") or "")[:60]}', (j.get("config") or "default").split(",")
        out += [(str(j["id"]), what)] if side is None or len(configs) == 1 else [(f'{j["id"]}:{c}', f"{what}, {CONFIG_LABELS.get(c, c)}") for c in configs]
    return out


def new_report_form(cfg, q, login, side):
    """On a package's dashboard, for those who may: a report of any runs and configurations that are ticked."""
    e = html.escape
    boxes = "".join(f'<label class="d-block"><input type="checkbox" name="run" style="width:auto;margin:0" value="{e(k)}"> {e(what)}</label>' for k, what in column_choices(side, [*side_jobs(cfg, q, side).values(), *guest_jobs(cfg, side).values()]))
    return (f'<details class="newreport mb-3"><summary class="btn btn-sm btn-outline-primary">New report</summary>'
            f'<form method="post" action="{e(cfg.base)}/new-report" class="mt-2"><input type="hidden" name="csrf" value="{sign(cfg, "csrf|" + login)}"><input type="hidden" name="project" value="{e(side.key)}">'
            '<p class="m">Tick the runs to see side by side: each is a column of one table. Runs of one configuration over different sets, as MadNLP\'s, share a column.</p>'
            '<input name="title" required maxlength="120" class="form-control form-control-sm mb-2" placeholder="title" aria-label="Title">'
            '<input type="search" class="form-control form-control-sm mb-2" placeholder="Search runs" aria-label="Search the runs to choose" '
            'oninput="for(const l of this.form.querySelectorAll(\'.choices label\'))l.classList.toggle(\'d-none\',!l.textContent.toLowerCase().includes(this.value.toLowerCase())&amp;&amp;!l.firstChild.checked)">'
            f'<div class="choices border rounded p-2 mb-2" style="max-height:20em;overflow:auto">{boxes}</div>'
            '<button class="btn btn-sm btn-primary">Make the report</button></form></details>') if boxes else ""


def ticked_columns(cfg, q, side, ticked):
    """The columns of a report of the runs ticked in `new_report_form`, each named by its run and
    configuration, a reference solver after the package's own; with the job's number where a name is taken."""
    jobs, out = {**guest_jobs(cfg, side), **side_jobs(cfg, q, side)}, []
    sets_of = lambda j: set((j.get("sets") or side.sets).split(","))
    for v in ticked:
        n, _, config = v.partition(":")
        j = jobs.get(int(n))
        if j is None:
            out.append({"job": int(n)})
            continue
        config = config or (j.get("config") or "default").split(",")[0]
        suffix = "" if config in CONFIG_LABELS or side.pages is exa else config_suffix(side, config)
        base = CONFIG_LABELS.get(config) or re.sub(r"[^A-Za-z0-9 #()._+-]", " ", j.get("label") or f"job {n}")
        name_ = " ".join(base[:40 - len(suffix)].split()) + suffix
        same = [c for c in out if c.get("label") == name_]
        if any(c["config"] != config or side.pages is exa or sets_of(jobs[c["job"]]) & sets_of(j) for c in same):
            name_ = " ".join(base[:40 - len(suffix) - len(n) - 1].split()) + f" {n}{suffix}"
        out.append({"job": int(n), "config": config, "label": name_})
    return sorted(out, key=lambda c: c.get("config") in CONFIG_LABELS)


def add_report(cfg, q, side, title, given, login):
    """A new report of a package the app renders itself: (its number, None) or (None, why not)."""
    title = " ".join(title.split())
    if not 1 <= len(title) <= 120:
        return None, "Give a title, up to 120 characters."
    with q.changed:
        runs, problem = side_report_runs(cfg, q, side, given)
        if problem:
            return None, problem if given else "Tick at least one run."
        store = load_reports(cfg)
        rid = store["next"]
        store["next"] += 1
        store["reports"][str(rid)] = {"id": rid, "by": login, "created": int(time.time()), "title": title, "runs": runs, "project": side.key}
        save_reports(cfg, store)
    return rid, None


def report_columns(cfg, q, login, name):
    """On a report, for members: its columns, each with a button to take it away, and a form to add
    a run as one more (of a package whose runs have several configurations, one of them)."""
    e, rid = html.escape, name.removeprefix("report-")
    r = load_reports(cfg)["reports"].get(rid)
    if not r:
        return ""
    side = SIDES.get(r.get("project") or "")
    columns = r["runs"] if side is None else side_report_runs(cfg, q, side, r["runs"])[0] or r["runs"]
    hidden = f'<input type="hidden" name="csrf" value="{sign(cfg, "csrf|" + login)}"><input type="hidden" name="report" value="{e(rid)}">'
    chips = " ".join(f'<form method="post" action="{e(cfg.base)}/report-columns" class="d-inline">{hidden}<input type="hidden" name="remove" value="{e(column_key(c))}">'
                     f'<button class="btn btn-sm btn-outline-secondary" title="Take this column away">{e(c["label"])} ×</button></form>' for c in {c["label"]: c for c in columns}.values())
    have = {column_key(c) for c in columns}
    jobs = [j for j in q.data["jobs"] if not is_side(j)] if side is None else [*side_jobs(cfg, q, side).values(), *guest_jobs(cfg, side).values()]
    options = "".join(f'<option value="{e(k)}">{e(what)}</option>' for k, what in column_choices(side, jobs) if k not in have)
    add = (f'<details class="d-inline-block addcol"><summary class="btn btn-sm btn-outline-primary">Add column</summary>'
           f'<form method="post" action="{e(cfg.base)}/report-columns" class="d-inline-flex gap-1 mt-1">{hidden}'
           f'<select name="add" class="form-select form-select-sm" style="width:auto;max-width:22em">{options}</select>'
           '<input name="name" class="form-control form-control-sm" style="width:10em" placeholder="column name">'
           '<button class="btn btn-sm btn-primary">Add</button></form></details>')
    return f'<div class="reportcols"><span class="m">Columns:</span> {chips} {add}</div>'


def report_details(cfg, q, name):
    """On a report, what it is made of: each column and the run it comes from."""
    e = html.escape
    r = load_reports(cfg)["reports"].get(name.removeprefix("report-"))
    if not r:
        return ""
    cols = " · ".join(f'<span class="m">{e(c["label"])}</span> <a href="{e(cfg.reports.rstrip("/")) if c["folder"].startswith("run-") else ".."}/{e(c["folder"])}/">job {c["job"]}</a>' for c in r["runs"])
    return f'<div>{cols}</div><div class="m">made by {e(r["by"])}, {when(r["created"])}</div>'


def header_panel(cfg, q, login, name, member, report, links):
    """The top of a report: one line with its job, state, a button to copy its link and the job's
    actions, and the rest (what it runs, its times, the columns compared) folded under Details."""
    j = job_of(q, name)
    e = html.escape
    if j is None and not member:
        return ""
    # the job's number, state and title are in the bar above; here only what to do with it
    line = ""
    if member and report:
        share = f"{cfg.reports.rstrip('/')}/r/{links.token_of(report)}/"
        line += f' <button type="button" class="btn btn-sm btn-outline-secondary copylink" data-link="{e(share)}" title="Anyone with the link can open the report, without signing in">Copy link</button>'
    more = ""
    if j is not None:
        if member:
            line += " " + actions(cfg, q, login, j)
        times = ", ".join(x for x in (f"queued {when(j['queued'])}", j.get("started") and f"started {when(j['started'])}",
                                      j.get("ended") and f"ended {when(j['ended'])}") if x)
        more = (f'<div>Job <a href="{e(cfg.base)}/job/{j["id"]}">{j["id"]}</a> {badge(j, cfg)}</div>' if member else "") + \
            f'<div>{job_details(cfg, j)}</div><div class="m">{times}</div>'
    if name.startswith("report-"):
        more += report_details(cfg, q, name)
        if member:
            line += report_columns(cfg, q, login, name)
    return (f'<div class="container mt-2"><div class="jobbar jobhead">{line}'
            f'<details class="more"><summary>Details</summary>{more}</details></div></div>')


def job_details(cfg, j):
    """What a job is, in one line of fields: its note, what it runs and at which commit, its
    settings, its subset, its harness, who started it and when."""
    e = html.escape
    st = settings_of(j)
    what = ("<b>local code</b>, not on GitHub" + (", with uncommitted changes" if j.get("changes") else "") if j["kind"] == "local" else
            f'pull request <a href="https://github.com/{repo_of(cfg, j)}/pull/{j["pr"]}">#{j["pr"]}</a>' + (f' <b>from the fork {e(j["fork"])}</b>' if j.get("fork") else "") if j["kind"] == "pr" else
            f'branch <a href="https://github.com/{repo_of(cfg, j)}/tree/{urllib.parse.quote(j.get("ref") or "", safe="/")}">{e(j.get("ref") or "")}</a>' if j["kind"] == "branch" else
            "master" if j["kind"] == "master" or (j.get("title") or "").startswith("master ") else
            "main" if is_side(j) and (j.get("title") or "").startswith("main ") else "commit")
    sha = j.get("sha") or ""
    fields = [("label", e(j["label"])) if j.get("label") else None,
              ("note", e(j["purpose"])) if j.get("purpose") else None,
              ("nodes put aside", f'after {int(j["quarantine_after"])} machine failures in a row') if j.get("quarantine_after") else None,
              ("against", ", ".join(f"job {int(i)}" for i in j["against"])) if j.get("against") else None,
              ("runs", what + ((f' at <code>{sha[:8]}</code>' if j.get("local") else f' at <a href="https://github.com/{repo_of(cfg, j)}/commit/{sha}"><code>{sha[:8]}</code></a>') if sha else "")),
              ("device", e(st["devices"].replace("amdgpu", "AMD GPU").replace("cuda", "GPU").replace("cpu", "CPU"))),
              ("configuration", e(st["config"])),
              ("options", f"<code>{e(st['options'])}</code>") if st["options"] else None,
              ("sets", e(j["sets"])) if j.get("sets") and j["sets"] != "acopf,cops,mittelmann,cutest" else None,
              ("subset", f'{e(j.get("subset") or "listed")}, {len(j["only"])} instances') if j.get("only") else None,
              ("harness", e(st["harness"])) if st["harness"] else None,
              ("started by", f'{e(j["by"])}, {when(j.get("started") or j["queued"])}')]
    return " · ".join(f'<span class="m">{k}</span> {v}' for k, v in (f for f in fields if f))


def job_of(q, name):
    """The newest job that makes the report folder `name`, or None."""
    jobs = [j for j in q.data["jobs"] if (j.get("sha") or j["kind"] == "pr") and folder({**j, "sha": j.get("sha") or "0" * 40}) == name]
    return max(jobs, key=lambda j: j["id"]) if jobs else None


def details_panel(cfg, q, name):
    """On a report, for every reader: what its job runs (see `job_details`)."""
    j = job_of(q, name)
    return f'<div class="container mt-2"><div class="jobbar">{job_details(cfg, j)}</div></div>' if j else ""


def job_panel(cfg, q, login, name):
    """On a report, for members, the job that makes it: its state and its actions."""
    jobs = [j for j in q.data["jobs"] if (j.get("sha") or j["kind"] == "pr") and folder({**j, "sha": j.get("sha") or "0" * 40}) == name]
    if not jobs:
        return ""
    j = max(jobs, key=lambda j: j["id"])
    e = html.escape
    times = ", ".join(x for x in (f"queued {when(j['queued'])}", j.get("started") and f"started {when(j['started'])}",
                                  j.get("ended") and f"ended {when(j['ended'])}") if x)
    where = f" on {e(j['node'])}" if j.get("node") else ""
    return (f'<div class="container mt-2"><div class="jobbar">Job <a href="{e(cfg.base)}/job/{j["id"]}">{j["id"]}</a> {badge(j, cfg)}{where} '
            f'<span class="m">by {e(j["by"])}, {times}</span> {actions(cfg, q, login, j)}</div></div>')


def actions(cfg, q, login, j):
    """The buttons a signed-in user has on a job: update a pull request, cancel what they may."""
    e, csrf = html.escape, sign(cfg, "csrf|" + login)
    hidden = f'<input type="hidden" name="csrf" value="{csrf}">'
    out = ""
    if j["kind"] == "pr" and not j.get("cancel"):
        out += (f'<form method="post" action="{e(cfg.base)}/update" class="d-inline">{hidden}<input type="hidden" name="pr" value="{j["pr"]}">'
                '<div class="btn-group btn-group-sm" role="group" aria-label="Update to the latest commit">'
                '<button class="btn btn-outline-primary" name="keep" value="1" title="Run the latest commit, keeping the results so far">Update, keep results</button>'
                '<button class="btn btn-outline-primary" name="keep" value="0" title="Run the latest commit, throwing away the results so far">Update, start over</button></div></form> ')
    if j["state"] in ("waiting", "running") and not j.get("cancel") and (j["by"].lower() == login.lower() or q.permission(login) == "admin"):
        out += (f'<form method="post" action="{e(cfg.base)}/cancel" class="d-inline">{hidden}<input type="hidden" name="id" value="{j["id"]}">'
                '<button class="btn btn-sm btn-outline-danger">Cancel</button></form>')
    return out


def recent(q, n=30):
    """Finished jobs, newest first: the latest job of each report, and none of a report that is
    being made again. Runs of one commit with other settings (CPU, GPU, Ipopt) are reports of their
    own, so each is listed."""
    def key(j):
        if j["kind"] == "pr" and not variant(j) and not j.get("external"):
            return ("pr", j["pr"])           # a pull request's latest run, whatever its commit
        return folder(j) if j.get("sha") or j.get("folder") else (j["kind"], j.get("pr") or j.get("ref"))
    active = {key(j) for j in q.jobs("waiting", "running") if j["kind"] != "master"}
    seen, out = set(), []
    for j in reversed(q.jobs("finished", "failed", "cancelled", "skipped")):
        key_ = key(j)
        if key_ in seen or key_ in active:
            continue
        seen.add(key_)
        out.append(j)
    return out[:n]


WORKER = re.compile(r"worker (\d+): (\S+) (\S*) for (\d+) s, ([\d.]+) GB")


def log_tail(path, lines=80, limit=1 << 20):
    """The end of a job's log as safe text: terminal colours and carriage-return redraws taken out."""
    try:
        with open(path, "rb") as f:
            f.seek(0, os.SEEK_END)
            f.seek(max(0, f.tell() - limit))
            text = f.read().decode(errors="replace")
    except OSError:
        return None
    text = re.sub(r"\x1b\[[0-9;?]*[A-Za-z]", "", text)
    text = "\n".join(line.rsplit("\r", 1)[-1] for line in text.split("\n"))
    return "\n".join(text.rstrip("\n").split("\n")[-lines:])


NODE_STATES = ("setup", "running", "interrupted", "finished", "failed", "cancelled")
NODE_SAY = {"setup": "setting up: cloning, installing, precompiling", "running": "solving", "interrupted": "stopped (preempted?)", "gone": "gone: not heard from when the job ended",
            "quarantined": "put aside: machine failures in a row; its results since are handed out again"}


def nodes_table(j):
    """The nodes of an external job: what each said last, and how long ago it was heard from."""
    if not j or not j.get("nodes"):
        return ""
    e, now, rows = html.escape, int(time.time()), []
    released = lambda v: v.get("state") in ("finished", "cancelled", "failed", "interrupted", "gone") or now - v.get("seen", v.get("joined", now)) >= Queue.NODE_GONE
    done = sum(released(v) for v in j["nodes"].values())
    for k, v in sorted(j["nodes"].items(), key=lambda kv: kv[1].get("joined", 0)):
        if released(v):
            continue   # a node that has finished, stopped or gone is listed no more, only counted
        quiet = now - v.get("seen", v.get("joined", now))
        state = v.get("state", "")
        heard = f"{quiet} s ago" if quiet < 120 else f"{quiet // 60} min ago"
        rows.append(f'<tr><td class="l"><a href="?node={e(k)}">{e(v.get("host", "") or "?")}</a></td><td class="l"><code>{e(k)}</code></td>'
                    f'<td class="l">{e(NODE_SAY.get(state, state))}</td><td>{heard}</td></tr>')
    note = f'<p class="m">{done} node{"s" * (done != 1)} finished or released, no longer listed.</p>' if done else ""
    return (f'<h2>Nodes</h2>{note}' + ('<div class="wide"><table class="table table-sm"><thead><tr><th class="l">host</th><th class="l">node</th>'
            '<th class="l">state</th><th>last heard</th></tr></thead><tbody>' + "".join(rows) + "</tbody></table></div>" if rows else ""))


STREAM_LIMIT = 1 << 20


def read_stream(data):
    """The logs in a node's stream, {path: text}: a .tar.gz of at most 200 files, each one of its
    logs (`<machine>/logs/<set>/<case>__<config>.txt`) or its own (`job.log`), or None."""
    import io as _io
    try:
        tar = tarfile.open(fileobj=_io.BytesIO(data), mode="r:gz")
    except (tarfile.TarError, OSError, EOFError):
        return None
    out = {}
    with tar:
        for m in tar:
            path = m.name.removeprefix("./").strip("/")
            if m.isdir() or not path:
                continue
            if (not m.isreg() or len(out) >= 200 or ".." in path.split("/")
                    or not (path == "job.log" or re.fullmatch(r"[A-Za-z0-9_.+-]{1,100}/logs/[a-z_]+/[A-Za-z0-9_.+-]{1,100}\.txt", path))):
                return None
            out[path] = tar.extractfile(m).read()[-16384:].decode(errors="replace")
    return out


def streamed(q, j, path, node=None):
    """The newest streamed copy of a log of job `j` (from `node`, or any), (time, text) or None."""
    if q is None or j is None:
        return None
    found = [v[path] for (jid, n), v in q.__dict__.get("streams", {}).items() if jid == j["id"] and (node is None or n == node) and path in v]
    return max(found) if found else None


def streamed_prefix(q, j, prefix):
    """The newest streamed copy of any log of job `j` whose path starts with `prefix`."""
    if q is None or j is None:
        return None
    found = [t for (jid, _), v in q.__dict__.get("streams", {}).items() if jid == j["id"] for p, t in v.items() if p.startswith(prefix)]
    return max(found) if found else None


def workers_page(cfg, login, name, q=None, view=None):
    """What every worker of a run is on, read from its live folder when asked."""
    e = html.escape
    root = live_dir(cfg, name)
    try:
        state = json.load(open(os.path.join(root, "run.json"))).get("state", "")
    except (OSError, ValueError, AttributeError):
        state = ""
    age = stalled(cfg, name)
    if state != "running":
        note = f'<div class="alert alert-secondary">This run is not running: it {e(state or "has no state")}. The workers below are as it left them.</div>'
    elif age is not None:
        note = f'<div class="alert alert-warning">This run is stalled: no new data for {int(age // 60)} min. The workers below are as it left them.</div>'
    else:
        note = ""
    body = f'<h1>Workers</h1><p class="m">Read live from the run, every few seconds. <a href="./">Back to the report</a></p>{note}'
    j = job_of(q, name) if q is not None and name.startswith(JOB_FOLDERS) else None
    body += nodes_table(j) if j else ""
    view = view or {}
    want_node, want_log = (view.get("node") or [""])[0], (view.get("log") or [""])[0]
    # the full name of a node from what the status shows of it, `host (abcd)`
    def node_id(shown):
        m = re.search(r"\(([0-9a-f]{4})\)$", shown)
        ids = [k for k in (j or {}).get("nodes", {}) if m and k.startswith(m[1])]
        return ids[0] if len(ids) == 1 else ""
    for machine in sorted(d for d in os.listdir(root) if os.path.isdir(os.path.join(root, d))):
        try:
            text = open(os.path.join(root, machine, "summary.md")).read()
        except OSError:
            continue
        m = re.match(r"^```\n(.*?)\n```", text, re.S)
        if not m:
            continue
        age = int(time.time() - os.stat(os.path.join(root, machine, "summary.md")).st_mtime)
        # a job run on several machines has the status of each, under `node <name>:` lines
        rows, notes, node, nodes = [], [], "", "\nnode " in "\n" + m[1]
        for line in m[1].split("\n"):
            n = re.fullmatch(r"node (.+):", line)
            if n:
                node = n[1]
                continue
            w = WORKER.search(line)
            if w:
                # a node shows its log, a worker the solver log of what it solves (Sungho)
                nid = node_id(node)
                node_cell = (f'<a href="?node={e(nid)}">{e(node)}</a>' if nid else e(node))
                inst = w[3]
                inst_cell = (f'<a href="?log={e(urllib.parse.quote(machine + "|" + inst))}{"&node=" + e(nid) if nid else ""}">{e(inst)}</a>'
                             if re.fullmatch(r"[a-z_]+/[A-Za-z0-9_.+-]+", inst) else e(inst))
                cells = [e(w[1]), e(w[2]), inst_cell, e(w[4]), e(w[5])]
                rows.append("<tr>" + (f'<td class="l">{node_cell}</td>' if nodes else "")
                            + "".join(f'<td{" class=l" if i in (1, 2) else ""}>{x}</td>' for i, x in enumerate(cells)) + "</tr>")
            elif line.strip():
                notes.append(f'<p class="m">{e(node + ": ") if node else ""}{e(line.strip())}</p>')
        body += (f'<h2>{e(machine.replace("_", " "))}</h2><p class="m">updated {age} s ago</p>' + "".join(notes)
                 + ('<div class="wide"><table class="table table-sm"><thead><tr>' + ('<th class="l">node</th>' if nodes else "") + '<th>worker</th><th class="l">state</th><th class="l">instance</th>'
                    '<th>for (s)</th><th>memory (GB)</th></tr></thead><tbody>' + "".join(rows) + "</tbody></table></div>" if rows else ""))
    # the log written to last: the job's during setup, run.jl's once it runs. An empty one, or one left
    # by an earlier job in the same folder, is passed over
    logs = []
    for log, what in (("run.log", "the run's output: precompilation and the workers"), ("job.log", "the job's output: setup and the run")):
        try:
            st = os.stat(os.path.join(root, log))
        except OSError:
            continue
        if st.st_size:
            logs.append((st.st_mtime, log, what))
    shown = None
    if want_log:
        # a solver log: <machine>/logs/<set>/<case>__<config>.txt, as the node sends it
        mach, _, inst = want_log.partition("|")
        if re.fullmatch(r"[A-Za-z0-9_.+-]+", mach) and re.fullmatch(r"[a-z_]+/[A-Za-z0-9_.+-]+", inst):
            set_name, case = inst.split("/")
            folder_ = os.path.join(root, mach, "logs", set_name)
            try:
                found = sorted(f for f in os.listdir(folder_) if f.startswith(case + "__") and f.endswith(".txt"))
            except OSError:
                found = []
            text = log_tail(os.path.join(folder_, found[0])) if found else None
            # a streamed copy is newer than the last upload
            live = streamed_prefix(q, j, f"{mach}/logs/{set_name}/{case}__")
            if live is not None and (not found or live[0] >= os.stat(os.path.join(folder_, found[0])).st_mtime):
                text = "\n".join(live[1].splitlines()[-80:])
            shown = (f"the solver log of {inst}", text if text else "No solver log yet: a node sends it as it writes it, so it may come only when the instance ends.")
    elif want_node and re.fullmatch(r"[A-Za-z0-9_-]{1,40}", want_node):
        host = ((j or {}).get("nodes", {}).get(want_node) or {}).get("host", want_node)
        live = streamed(q, j, "job.log", want_node)
        text = "\n".join(live[1].splitlines()[-80:]) if live else log_tail(os.path.join(root, "nodes", f"{want_node}.log"))
        shown = (f"the log of node {host}", text or "No log from this node yet.")
    if shown:
        body += f'<h2>Log</h2><p class="m">The last lines of {e(shown[0])}. <a href="?">The latest log of the run</a></p><pre class="log">{e(shown[1])}</pre>'
    elif logs:
        _, log, what = max(logs)
        body += (f'<h2>Log</h2><p class="m">The last lines of {what} ({log}), from the node that sent last. Click a node for its log, an instance for its solver log.</p>'
                 f'<pre class="log">{e(log_tail(os.path.join(root, log)) or "")}</pre>')
    page = shell(cfg, login, f"Workers of {name}", body)
    # the page takes itself again, as the reports do
    return page.replace("<body>", '<body><meta name="live" content="1"><div id="live">', 1).replace(f"</main>{LOCAL_TIMES}</body>", f'</main></div><script src="{e(cfg.reports)}/report.js"></script></body>', 1)


_STATUS = {"mtime": 0, "data": {}}


def progress_of(cfg, j):
    """`done/total` instances of a running job's report, from the builder's status.json; "" if unknown."""
    if j["state"] != "running" or not cfg.site or not (j.get("sha") or j.get("folder")):
        return ""
    path = os.path.join(cfg.site, urllib.parse.urlsplit(cfg.reports).path.strip("/"), "status.json")
    try:
        m = (path, os.stat(path).st_mtime_ns)
        if m != _STATUS["mtime"]:
            _STATUS["data"], _STATUS["mtime"] = json.load(open(path)), m
    except (OSError, ValueError):
        return ""
    entry = _STATUS["data"].get(folder(j), {})
    return f"{entry['done']}/{entry['total']}" if isinstance(entry, dict) and entry.get("total") else ""


def machine_of(j):
    """Where a job runs: its machine, or the hosts of an external job's nodes."""
    if j.get("external"):
        hosts = sorted({v.get("host") or k for k, v in j.get("nodes", {}).items()})
        return "external: " + (", ".join(hosts) if hosts else "no node yet")
    return j.get("node") or ("any" if j["state"] == "waiting" else "")


def job_row(cfg, j):
    """A job as a row of the lists of jobs and runs: the same columns, tags and styles everywhere (Sungho)."""
    e = html.escape
    # the columns and styles of the list of runs below (Sungho): run, device, GitHub, commit,
    # state, time, raw data
    short = display_name(j)
    started = j.get("sha") and j["state"] != "waiting"
    target = f'{e(reports_of(cfg, j))}/{folder(j)}/' if started else f'{e(cfg.base)}/job/{j["id"]}'
    devices = " ".join(f'<span class="tag {d}">{d.upper()}</span>' for d in settings_of(j)["devices"].split(","))
    # only a pull request number or a commit hash links to GitHub (Sungho)
    github = f'<a href="https://github.com/{repo_of(cfg, j)}/pull/{j["pr"]}">#{j["pr"]}</a>' if j["kind"] == "pr" else "–"
    commit = f'<a href="https://github.com/{repo_of(cfg, j)}/commit/{j["sha"]}">{j["sha"][:8]}</a>' if j.get("sha") else "–"
    state = "cancelling" if j.get("cancel") and j["state"] == "running" else j["state"]
    shown = f'<span class="state {"on" if state == "running" else "off"}">{e(state)}</span>'
    progress = progress_of(cfg, j)
    return (f'<tr><td><a class="trunc" href="{target}" title="{e(j.get("purpose") or short)}">Job {j["id"]}: {e(short)}</a></td>'
            f'<td class="l">{devices}</td><td class="l">{github}</td><td class="l">{commit}</td><td class="l">{e(j.get("by") or "")}</td>'
            f'<td class="l">{shown}{" <span class=m>" + e(progress) + "</span>" if progress else ""}</td>'
            f'<td>{when(j.get("started") or j["queued"])}</td>'
            f'<td class="l">{f"<a href={chr(34)}{e(reports_of(cfg, j))}/{folder(j)}/data/{chr(34)}>files</a>" if started else ""}</td></tr>')


JOB_HEAD = ('<div class="wide"><table class="table table-sm"{id}><thead><tr><th>run</th><th class="l">device</th><th class="l">PR</th>'
            '<th class="l">commit</th><th class="l">by</th><th class="l">state</th><th>started</th><th class="l">raw data</th></tr></thead><tbody>')


RUN_SEARCH = ("<script>(()=>{const tb=document.querySelector('#runs'),q=document.querySelector('#runsearch'),nav=document.querySelector('#runpages');"
              "if(!tb||!q||!nav)return;let page=0;const per=10,show=()=>{const v=q.value.toLowerCase(),rows=[...tb.tBodies[0].rows],"
              "hit=rows.filter(r=>r.textContent.toLowerCase().includes(v)),pages=Math.max(1,Math.ceil(hit.length/per));page=Math.min(page,pages-1);"
              "rows.forEach(r=>r.style.display='none');hit.slice(page*per,(page+1)*per).forEach(r=>r.style.display='');"
              "nav.innerHTML=pages<2?'':[...Array(pages).keys()].map(i=>'<a href=\"#\" data-p=\"'+i+'\"'+(i===page?' class=\"active\" aria-current=\"page\"':'')+'>'+(i+1)+'</a>').join(' ');"
              "nav.querySelectorAll('a').forEach(a=>a.addEventListener('click',e=>{e.preventDefault();page=+a.dataset.p;show()}))};"
              "q.addEventListener('input',()=>{page=0;show()});show()})()</script>")


def origin_badge(title):
    """Local code and forks' pull requests, marked as on MadNLP's pages (src/site.jl)."""
    return ('<span class="origin" title="code from the creator\'s machine, not on GitHub: not reproducible by others">local code</span> ' if title.startswith("Local:") else
            '<span class="origin" title="a pull request from a fork">fork</span> ' if title.startswith("Fork:") else "")


# what the reference solvers among a run's configurations are called in a column (MadIPM's, MadFuse's)
CONFIG_LABELS = {"highs": "HiGHS", "ipopt": "Ipopt", "madnlp": "MadNLP", "condensed": "MadNLP (condensed)",
                 "madnlp_condensed": "MadNLP (condensed)", "madnlp_condensed_preset": "MadNLP (condensed)", "madnlp_shifted": "MadNLP (shifted)"}


def config_suffix(side, config):
    """What a configuration of a package's own solver is called after its name: ` (tuned)`, nothing for the default."""
    return "" if config == "default" else f" ({re.sub(f'^{side.key}(?=[a-z0-9]*_)_?', '', config).replace('_', ' ')})"


def side_columns(side, runs, root_of, own=False):
    """The columns of a package's page for `runs` [(label, job)]. ExaModels: a run each. A solver: each
    run's configurations; on a run's own page labelled by configuration, in a report by the run's label,
    with the configuration where the run has several of its solver; each reference once, the first run's that has it."""
    if side.pages is exa:
        return exa.Columns([(label, j, root_of(j)) for label, j, *_ in runs])
    cols, seen, renamed = [], set(), renamed_of(side, [j for _, j, *_ in runs])
    for label, j, *one in runs:
        if one and not one[0] and "," not in (j.get("config") or "default"):
            one = [j.get("config") or "default"]            # a run of a single configuration
        if one and one[0]:
            # a report's column: one configuration, by its label; of several runs, their sets together
            same = lambda c: renamed.get(c, c)
            i = next((i for i, c in enumerate(cols) if (c[0], same(c[2])) == (label, same(one[0]))), None)
            if i is None:
                cols.append((label, (root_of(j),), one[0]))
            else:
                cols[i] = (label, (*cols[i][1], root_of(j)), one[0])
            continue
        configs = (j.get("config") or "default").split(",")
        several = own or sum(c not in CONFIG_LABELS for c in configs) > 1
        for config in configs:
            ref = config in CONFIG_LABELS
            if ref and side.renamed.get(config, config) in seen:
                continue
            seen.add(side.renamed.get(config, config))
            name = CONFIG_LABELS.get(config, (side.name if own else label) + (config_suffix(side, config) if several else ""))
            cols.append((name, root_of(j), config))
    return solverpages.Columns(cols, tuple(side.sets.split(",")), side.apart, renamed, side.total, side.kinds, side.refs, side.large, side.together and not own)


def side_commit(side, j):
    sha = j.get("sha") or ""
    if not sha:
        return ""
    return f'<code class="m">{html.escape(sha[:8])}</code>' if j.get("local") else f'<a class="m" href="https://github.com/{j.get("repo") or side.former or side.repo}/commit/{html.escape(sha)}">{html.escape(sha[:8])}</a>'


def side_shell(cfg, login, side, title, crumb, line, menu, content, live):
    """A page of a package's runs and reports in the shell of MadNLP's (src/site.jl `page`, `banner`): the
    banner with its trail, the bar with the page's line and tabs, and report.js, which refreshes a live
    page in place."""
    e, r = html.escape, html.escape(cfg.reports)
    return ('<!doctype html><html lang="en"><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">'
            '<meta name="robots" content="noindex, nofollow">' + ('<meta name="live" content="1">' if live else "") +
            f'<title>{e(title)}: {e(side.name)} benchmarks</title><link rel="icon" href="{r}/favicon.ico" sizes="any"><script src="{r}/theme.js"></script>'
            f'<link rel="stylesheet" href="{r}/bootstrap.min.css"><link rel="stylesheet" href="{r}/style.css"><body><div id="live">'
            f'<header class="site"><div class="container"><a class="brand" href="/"><img src="{r}/madsuite-logo.svg" alt="MadSuite" class="logo"> benchmarks</a>'
            f'<span class="trail"><a href="{e(side_base(cfg, side))}/">{e(side.name)}</a></span><span class="trail">{e(crumb)}</span>{app_nav(cfg, login)}</div></header>'
            f'<div class="bar"><div class="container"><div class="line">{line}</div>{menu}</div></div>'
            f'<main class="container">{content}</main></div><script src="{r}/report.js"></script></body></html>')


def side_dashboard(cfg, q, login, side):
    """A package's dashboard, as MadNLP's (Sungho): reports, the current jobs, the past ones, with the
    same tables, tags and search."""
    q.settle_all(cfg)
    e = html.escape
    jobs = side_jobs(cfg, q, side)
    reports = sorted((r for r in load_reports(cfg)["reports"].values() if r.get("project") == side.key), key=lambda r: -r["id"])
    def report_row(r):
        cols = ", ".join(e(c["label"]) for c in r["runs"])
        states = {jobs[c["job"]]["state"] for c in r["runs"] if c["job"] in jobs}
        state = "running" if "running" in states else "finished"
        return (f'<tr><td><a class="trunc" href="report-{r["id"]}/">{e(r["title"])}</a></td><td class="l">{cols}</td><td class="l">{e(r.get("by", ""))}</td>'
                f'<td class="l"><span class="state {"on" if state == "running" else "off"}">{state}</span></td><td>{when(r.get("created"))}</td></tr>')
    body = (f'<h1 class="h3">{e(side.name)} benchmarks</h1>'
            f'<p class="m"><a href="https://github.com/{e(side.repo)}">{e(side.repo)}</a>{": " + e(side.about) if side.about else ""}. Run with '
            + (f'<a href="{e(side.harness)}/tree/{e(side.default)}/benchmark">its benchmark/</a>' if side.private else
               f'<a href="{e(side.harness)}#readme">{e(side.harness.rsplit("/", 1)[1])}</a>') +
            f'. A run\'s page shows the run alone; a report compares runs.'
            + (' <a href="docs/">Documentation</a>' if cfg.uploads and os.path.isdir(docs_dir(cfg, side)) else "") + '</p>')
    body += '<h2>Reports</h2>' + ('<div class="wide"><table id="reports" class="table table-sm"><thead><tr><th>report</th><th class="l">columns</th>'
                                  '<th class="l">by</th><th class="l">state</th><th>made</th></tr></thead><tbody>' + "".join(map(report_row, reports)) + "</tbody></table></div>"
                                  if reports else '<p class="m">No reports yet.</p>')
    if login and q.permission(login) in WRITE:
        body += new_report_form(cfg, q, login, side)
    current = sorted((j for j in jobs.values() if j["state"] in ("running", "waiting")), key=lambda j: -j["id"])
    past = sorted((j for j in jobs.values() if j["state"] not in ("running", "waiting")), key=lambda j: -j["id"])
    body += '<h2>Current jobs</h2>' + (JOB_HEAD.format(id="") + "".join(job_row(cfg, j) for j in current) + "</tbody></table></div>"
                                       if current else '<p class="m">Nothing is running or waiting.</p>')
    body += ('<h2>Past jobs</h2><input id="runsearch" class="form-control form-control-sm mb-2" placeholder="Search runs: name, commit, device, user, state" aria-label="Search runs">'
             + JOB_HEAD.format(id=' id="runs"') + "".join(job_row(cfg, j) for j in past) + '</tbody></table></div><nav id="runpages" class="pages" aria-label="Pages of runs"></nav>')
    return shell(cfg, login, side.name, body).replace("</body>", RUN_SEARCH + "</body>", 1)


def jobs_section(cfg, q, login=None):
    """The jobs: what runs and waits, and what ran lately. On the dashboard, above the reports."""
    q.settle_all(cfg)
    e = html.escape
    def table(title, jobs, empty):
        return f'<h2>{title}</h2>' + (JOB_HEAD.format(id="") + "".join(job_row(cfg, j) for j in jobs) + "</tbody></table></div>" if jobs else f'<p class="m">{empty}</p>')
    # MadNLP's only: ExaModels' jobs are on its own pages (Sungho)
    queue = [j for j in q.jobs("running") + sorted(q.jobs("waiting"), key=order) if not is_side(j)]
    # jobs start through the API (Sungho), so the dashboard has no form for them: it says how
    # the dashboard's sections, as ExaModels': reports, current jobs, past jobs (Sungho)
    return table("Current jobs", queue, "Nothing is running or waiting.")


def jobs_page(cfg, q, login, message=""):
    body = jobs_section(cfg, q) + f'<p class="mt-3"><a href="{html.escape(cfg.reports)}/">All reports</a></p>'
    return shell(cfg, login, "Jobs", body, message)


def job_page(cfg, q, login, j):
    e = html.escape
    link = (f'https://github.com/{repo_of(cfg, j)}/tree/{urllib.parse.quote(j.get("ref", ""))}' if j["kind"] == "branch" else
            f'https://github.com/{repo_of(cfg, j)}/commit/{j.get("sha") or ""}' if j["kind"] == "commit" else
            f'https://github.com/{repo_of(cfg, j)}/pull/{j["pr"]}' if j["kind"] == "pr" else f'https://github.com/{repo_of(cfg, j)}/commits/master')
    rows = [("Run", f'<a href="{link}">{e(name(cfg, j))}</a> {e(j.get("title", ""))}'), ("Details", job_details(cfg, j)),
            ("State", badge(j, cfg) + (f' {e(j["note"])}' if j.get("note") else "")),
            ("Commit", f'<a href="https://github.com/{repo_of(cfg, j)}/commit/{j["sha"]}"><code>{j["sha"][:8]}</code></a>' if j.get("sha") else "resolved when it starts"),
            ("Machine", e(machine_of(j) or "any free")), ("Queued by", e(j["by"])), ("Queued", when(j["queued"])), ("Started", when(j.get("started"))), ("Ended", when(j.get("ended"))),
            ("Results", "keep the results so far" if j.get("keep", True) else "start over")]
    st = settings_of(j)
    if st != DEFAULTS:
        rows.append(("Settings", e(", ".join(f"{k} {v}" for k, v in st.items() if v != DEFAULTS[k]))))
    if j.get("sha") and j["state"] != "waiting":
        rows.append(("Report", f'<a href="{e(reports_of(cfg, j))}/{folder(j)}/">{e(reports_of(cfg, j))}/{folder(j)}/</a>'))
    table = "".join(f'<tr><th class="l">{k}</th><td class="l">{v}</td></tr>' for k, v in rows)
    body = (f'<h1>Job {j["id"]}: {e(name(cfg, j))}</h1><div class="wide"><table class="table table-sm"><tbody>{table}</tbody></table></div>'
            f'<div class="mt-2">{actions(cfg, q, login, j)}</div><p class="mt-3"><a href="{e(cfg.base)}/">All jobs</a></p>')
    return shell(cfg, login, f"Job {j['id']}", body)


def configs_list(cfg):
    """The configurations the harness has, as suggestions for the field."""
    return '<datalist id="configs">' + "".join(f'<option value="{html.escape(n)}">' for n in sorted(known_configs(cfg))) + "</datalist>"


def node_select(cfg):
    if len(cfg.nodes) < 2:
        return ""
    options = '<option value="">Any free machine</option>' + "".join(f'<option value="{html.escape(n["name"])}">{html.escape(n["name"])}</option>' for n in cfg.nodes)
    return f'<label class="form-label" for="node">Machine</label><select class="form-select mb-3" id="node" name="node">{options}</select>'


MADBENCH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "cli", "madbench")


def install_script(cfg):
    """`curl -fsSL <site>/queue/install.sh | sh`: madbench into ~/.local/bin (MADBENCH_BIN)."""
    return f"""#!/bin/sh
# Install madbench, the command line tool of {cfg.base.rsplit("/queue", 1)[0]}: madbench help for what it does.
set -eu
d=${{MADBENCH_BIN:-$HOME/.local/bin}}
mkdir -p "$d"
curl -fsSL {shlex.quote(cfg.base)}/madbench -o "$d/madbench.tmp" && chmod +x "$d/madbench.tmp" && mv "$d/madbench.tmp" "$d/madbench"
echo "madbench installed: $d/madbench"
case ":$PATH:" in *":$d:"*) ;; *) echo "add $d to your PATH" ;; esac
"""


def install_card(cfg):
    """The one-line install of madbench, with a button that copies it (Sungho)."""
    line = f"curl -fsSL {cfg.base}/install.sh | sh"
    e = html.escape
    return (f'<h2>The command line tool</h2><p><code>madbench</code> creates jobs, runs nodes (on this machine, or as Slurm batch jobs), '
            f'and makes reports, without curl or the harness by hand. Install it with one line:</p>'
            f'<div class="d-flex gap-2 align-items-center mb-2"><pre class="log mb-0 flex-grow-1" id="installline">{e(line)}</pre>'
            f'<button type="button" class="btn btn-sm btn-primary" onclick="navigator.clipboard.writeText(document.getElementById(\'installline\').textContent).then(()=>{{this.textContent=\'Copied\';setTimeout(()=>this.textContent=\'Copy\',1500)}})">Copy</button></div>'
            f'<pre class="log">madbench packages                                  # what is benchmarked\n'
            f'madbench new madipm main --note="baseline"          # a job, of main\n'
            f'madbench up 264                                     # a node of it here (-d: in the background)\n'
            f'madbench up 264 --slurm=4 --sbatch="--partition=... --gres=gpu:1 --time=06:00:00"\n'
            f'madbench status 264 / madbench down 264 / madbench report madipm "title" 264 265</pre>'
            f'<p class="m">It needs Python 3.6 or later; a node also needs julia, git, curl and tar. <code>madbench help</code> lists every command.</p>')


def run_script(cfg):
    """The script behind the one-line command that runs a benchmark on one's own machine: it gets
    the harness and runs its runner/publish.sh, which uploads the results here as they come."""
    site = cfg.base.rsplit("/queue", 1)[0]
    return f"""#!/bin/bash
# Benchmark MadNLP.jl on machines of your own, with {site} coordinating them and building the report.
#
#     curl -fsSL {cfg.base}/run.sh | bash -s -- new master --devices=cuda       # once: creates a job, writes its job file
#     curl -fsSL {cfg.base}/run.sh | bash -s -- run --job-file=benchmark-job-N  # on each machine, as many as you like
#
# `new` needs a GitHub token of someone with write access to MadNLP.jl (BENCHMARK_TOKEN, or
# `gh auth token`); a node needs only the job file. Needs julia, git, curl and tar. The harness,
# MadNLPBenchmark.jl, goes to ./MadNLPBenchmark.jl (BENCHMARK_HARNESS_DIR); its runner/publish.sh
# describes every option.
set -eu
dir=${{BENCHMARK_HARNESS_DIR:-$PWD/MadNLPBenchmark.jl}}
if [ -d "$dir/.git" ]; then
    git -C "$dir" pull -q --ff-only
else
    git clone -q https://github.com/madsuite-org/MadNLPBenchmark.jl "$dir"
fi
cd "$dir"
exec env BENCHMARK_SITE={shlex.quote(site)} runner/publish.sh "$@"
"""


def run_card(cfg):
    e = html.escape
    return ('<details class="card mt-3 mb-3"><summary class="card-body py-2">Starting a job</summary><div class="card-body pt-0">'
            f'<p class="m">With <code>madbench</code> (<a href="{e(cfg.base)}/help">How it works</a>):</p>'
            f'<pre class="log">curl -fsSL {e(cfg.base)}/install.sh | sh\n'
            'madbench new madnlp master --devices=cuda --note="what it is for"\n'
            'madbench up JOB          # or --slurm=N on a cluster</pre></div></details>')


def new_page(cfg, q, login, message=""):
    e = html.escape
    csrf = sign(cfg, "csrf|" + login)
    options = '<option value="master">master, at its latest commit</option><option value="ref">A branch or a commit…</option>'
    for p in q.open_pulls():
        options += f'<option value="{p["number"]}">#{p["number"]} {e(p["title"])} ({e(p["branch"])})</option>'
    body = (f'<h1>New job</h1><form method="post" action="{e(cfg.base)}/new" class="card"><div class="card-body">'
            f'<input type="hidden" name="csrf" value="{csrf}">'
            f'<label class="form-label" for="what">What to benchmark</label><select class="form-select mb-2" id="what" name="what">{options}</select>'
            '<input class="form-control mb-3" name="ref" placeholder="Branch name, or a commit in master\'s history" '
            'aria-label="Branch or commit, if chosen above">'
            f'{node_select(cfg)}<label class="form-label" for="devices">Run on</label><select class="form-select mb-3" id="devices" name="devices">'
            '<option value="cpu,cuda">CPU and GPU</option><option value="cpu">CPU only</option><option value="cuda">GPU only</option></select>'
            '<details class="mb-3"><summary>More settings: configuration, options, harness</summary><div class="mt-2">'
            '<label class="form-label" for="config">Configuration</label>'
            f'<input class="form-control mb-2" id="config" name="config" value="default" list="configs">{configs_list(cfg)}'
            '<label class="form-label" for="options">MadNLP options, on top of the configuration</label>'
            '<input class="form-control mb-2" id="options" name="options" placeholder="tol=1e-6,max_iter=500">'
            '<label class="form-label" for="harness">Harness: a branch of MadNLPBenchmark.jl, for an experiment</label>'
            '<input class="form-control mb-2" id="harness" name="harness" placeholder="main, as deployed">'
            '<p class="m">A job with another configuration, options or harness gets a report of its own, never mixed with the standard runs. '
            'A run of master with other settings runs as a run of its commit.</p></div></details>'
            '<fieldset class="mb-3"><legend class="form-label fs-6">If a report of this pull request exists</legend>'
            '<div class="form-check"><input class="form-check-input" type="radio" name="keep" id="keep1" value="1" checked>'
            '<label class="form-check-label" for="keep1">Keep its results, and solve only what is missing</label></div>'
            '<div class="form-check"><input class="form-check-input" type="radio" name="keep" id="keep0" value="0">'
            '<label class="form-check-label" for="keep0">Throw them away and start over</label></div></fieldset>'
            '<p class="m">A pull request or branch runs its latest commit when the job starts, with the sets, configurations and limits '
            'of the benchmark. Only pull requests and branches of the repository can run, never a fork.</p>'
            '<button class="btn btn-primary">Queue the job</button></div></form>')
    return shell(cfg, login, "New job", body + run_card(cfg), message)


def handler(cfg, q):
    tokens = {}   # SHA-256 of a GitHub token => (login, expiry)
    links = Links(cfg)
    class H(http.server.BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *args):
            pass

        def cookie(self, name):
            for part in self.headers.get("Cookie", "").split(";"):
                k, _, v = part.strip().partition("=")
                if k == name:
                    return v
            return ""

        def end_headers(self):
            # no page of this site is for search engines (Sungho)
            self.send_header("X-Robots-Tag", "noindex, nofollow")
            super().end_headers()

        def send(self, code, body="", headers=(), kind="text/html; charset=utf-8"):
            data = body.encode()
            self.send_response(code)
            for k, v in headers:
                self.send_header(k, v)
            self.send_header("Content-Type", kind)
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(data)

        def redirect(self, to, headers=()):
            self.send(303, "", [("Location", to), *headers])

        def runner(self):
            if cfg.nodes:
                return False   # this app runs the jobs itself, so no runner may take one
            got = self.headers.get("Authorization", "").removeprefix("Bearer ").strip()
            return bool(cfg.runner_hash) and hmac.compare_digest(hashlib.sha256(got.encode()).hexdigest(), cfg.runner_hash)

        def api_login(self):
            """Who calls the API: a GitHub token in Authorization, else the app's session cookie."""
            auth = self.headers.get("Authorization", "")
            if auth.startswith("Bearer ") or auth.startswith("token "):
                token = auth.split(" ", 1)[1].strip()
                key = hashlib.sha256(token.encode()).hexdigest()
                cached = tokens.get(key)
                if cached and cached[1] > time.time():
                    return cached[0]
                try:
                    login = q.gh.login_of(token)
                except (urllib.error.HTTPError, urllib.error.URLError):
                    login = None
                tokens[key] = (login, time.time() + 300)
                return login
            return session(cfg, self.cookie("s"))

        def upload(self, first):
            """POST /queue/api/results?name=<slug>, the body a .tar.gz of a results root."""
            reply = lambda code, data: self.send(code, json.dumps(data), kind="application/json")
            login = self.api_login()
            if not login:
                return reply(401, {"error": "Send a GitHub token as Authorization: Bearer <token>."})
            if q.permission(login) not in WRITE:
                return reply(403, {"error": f"{login} has no write access to {cfg.repo}."})
            if not cfg.uploads:
                return reply(503, {"error": "Uploads are not set up on this server."})
            query = urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query)
            name = query.get("name", [""])[0]
            # a run still going can upload as it goes: running until its last upload says otherwise
            state = query.get("state", ["finished"])[0]
            if state not in ("running", "finished", "failed"):
                return reply(400, {"error": "state is running, finished or failed."})
            fd, path = tempfile.mkstemp(dir=cfg.uploads, prefix=".up-", suffix=".tar.gz")
            try:
                with os.fdopen(fd, "wb") as out:
                    out.write(first)
                    left = int(self.headers.get("Content-Length", 0)) - len(first)
                    if left + len(first) > cfg.upload_limit:
                        return reply(413, {"error": "The upload is too large."})
                    while left > 0:
                        chunk = self.rfile.read(min(left, 1 << 20))
                        if not chunk:
                            break
                        out.write(chunk)
                        left -= len(chunk)
                folder, problem = receive_results(cfg, path, name, login, cfg.repo, state)
            finally:
                os.remove(path)
            if problem:
                return reply(400, {"error": problem})
            return reply(201, {"report": f"{cfg.reports}/{folder}/", "folder": folder})

        def docs_upload(self, side, part, first):
            """POST /queue/api/docs/<package>, or .../coverage or .../site (`Side.host`) for that part, or .../dev (the same as none) or .../v1.2.3 for that version of it (shown as v1.2), the body a .tar.gz of its built documentation, with the
            token POST /queue/api/docs/<package>/token gave out: what a workflow of its repository holds.
            .../preview/pr-N is its whole site for a pull request, the introduction with the documentation in docs/: members read it
            at /preview/pr-N/, whatever `side.open` says. DELETE takes it away."""
            reply = lambda code, data: self.send(code, json.dumps(data), kind="application/json")
            got = self.headers.get("Authorization", "").removeprefix("Bearer ").strip()
            want = q.data.get("docs_tokens", {}).get(side.key, "")
            if not want or not hmac.compare_digest(hashlib.sha256(got.encode()).hexdigest(), want):
                return reply(401, {"error": "That is not the token of this documentation."})
            shown = part
            if cfg.uploads:
                drop_old_previews(cfg, side)
            preview = preview_part(part.removeprefix("preview/")) if part.startswith("preview/") and side.host else None
            if self.command == "DELETE":
                if not preview:
                    return reply(400, {"error": "Only a preview, preview/pr-N, can be taken away."})
                if cfg.uploads:
                    remove_docs(cfg, side, preview)
                return reply(200, {"removed": part})
            if preview:
                part = preview
            elif part in ("docs", "dev"):
                part, shown = "docs", "docs/dev" if side.host else "docs"
            elif part not in (*DOCS_PARTS, "site"):
                m = re.fullmatch(r"(v\d+\.\d+)(?:\.\d+)?", part)
                if not m or not side.host:
                    return reply(400, {"error": "A version is dev, v1.2 or v1.2.3: a prerelease has no documentation of its own."})
                part, shown = f"docs-{m[1]}", f"docs/{m[1]}"
            if not cfg.uploads:
                return reply(503, {"error": "Uploads are not set up on this server."})
            left = int(self.headers.get("Content-Length", 0)) - len(first)
            if left + len(first) > DOCS_LIMIT:
                return reply(413, {"error": "The upload is too large."})
            fd, path = tempfile.mkstemp(dir=cfg.uploads, prefix=".docs-", suffix=".tar.gz")
            try:
                with os.fdopen(fd, "wb") as out:
                    out.write(first)
                    while left > 0:
                        chunk = self.rfile.read(min(left, 1 << 20))
                        if not chunk:
                            break
                        out.write(chunk)
                        left -= len(chunk)
                problem = receive_docs(cfg, path, side, part)
            finally:
                os.remove(path)
            return reply(400, {"error": problem}) if problem else reply(201, {"url": (f"https://{side.host}/" if side.host else side_base(cfg, side) + "/") + ("" if part == "site" else shown + "/")})

        def site_of(self):
            """The package whose own site this request is for, or None: the benchmark site."""
            host = self.headers.get("Host", "").partition(":")[0].lower()
            return next((x for x in SIDES.values() if x.host and x.host == host), None)

        def site_page(self, side, path, args):
            """A package's own site: its introduction at /, its documentation at /docs/ and its coverage at /coverage/, nothing else of
            the app. Each part is for those who may read the package until it is in `side.open`."""
            if path == "/robots.txt":
                return self.send(200, "User-agent: *\nDisallow: /\n", kind="text/plain; charset=utf-8")
            if path == "/_signin":
                got = site_ticket_of(cfg, side, "sign_in", args.get("t", [""])[0])
                if got is None or not SITE_PATH.fullmatch(got[1]):
                    return self.send(400, site_note(side, 'That sign-in has expired. <a href="/">Try again</a>'))
                return self.redirect(got[1], [("Set-Cookie", f"r={site_ticket(cfg, side, 'session', got[0], seconds=SITE_SESSION)}; Path=/; HttpOnly; Secure; SameSite=Lax; Max-Age={SITE_SESSION}")])
            if path.strip("/") in DOCS_PARTS and not path.endswith("/"):
                return self.redirect(path + "/")
            part = next((x for x in (*DOCS_PARTS, "preview") if path.startswith(f"/{x}/")), "site")
            if part not in side.open:
                who = site_ticket_of(cfg, side, "session", self.cookie("r"))
                if who is None:
                    return self.redirect(f"{cfg.base}/site?" + urllib.parse.urlencode({"site": side.key, "to": path if SITE_PATH.fullmatch(path) else "/"}))
                if not q.reads(who[0], side.key):
                    return self.send(403, site_note(side, f"This site is for members of {html.escape(side.repo.split('/')[0])}."))
            if part == "preview":
                # nothing leads here but the link the pull request has
                name, slash, rest = path[len("/preview/"):].partition("/")
                if not slash and preview_part(name):
                    return self.redirect(path + "/")
                drop_old_previews(cfg, side)
                here = f"/preview/{name}/"
                if not preview_part(name) or rest == "versions.json" or not os.path.isdir(docs_dir(cfg, side, preview_part(name))):
                    return self.send(404, site_note(side, "There is no such preview. It is taken away when its pull request closes."))
                return self.docs_file(side, preview_part(name), path, rest, f"https://{side.host}{here}", here, lambda text: site_note(side, text))
            here = "/" if part == "site" else f"/{part}/"
            if part == "docs":
                # /docs/dev/, /docs/v1.2/ and /docs/stable/, the newest of those; an address without a version leads to
                # the default. /docs/versions.json is for the pages' own switch between them
                versions, (version, slash, name_) = docs_versions(cfg, side), path[len(here):].partition("/")
                default = "stable" if versions else "dev"
                if path == "/docs/versions.json":
                    return self.send(200, json.dumps({"stable": versions[0] if versions else None, "versions": versions, "dev": os.path.isdir(docs_dir(cfg, side))}), kind="application/json")
                if not re.fullmatch(r"dev|stable|v\d+\.\d+", version):
                    return self.redirect(f"/docs/{default}/{path[len(here):]}")
                if not slash:
                    return self.redirect(path + "/")
                which = versions[0] if version == "stable" and versions else version
                if which not in ("dev", *versions):
                    return self.send(404, site_note(side, f'There is no such version of the documentation. <a href="/docs/{default}/">Documentation</a>'))
                return self.docs_file(side, "docs" if which == "dev" else f"docs-{which}", path, name_, f"https://{side.host}{here}", f"/docs/{version}/", lambda text: site_note(side, text))
            return self.docs_file(side, part, path, path[len(here):], f"https://{side.host}{here}", here, lambda text: site_note(side, text))

        def docs_page(self, side, part, path, login):
            """A file of a package's documentation, on the benchmark site."""
            here = f"/{side.key}/{part}/"
            return self.docs_file(side, part, path, path[len(here):], f"{side_base(cfg, side)}/{part}/", here, lambda text: shell(cfg, login, "Not found", f"<p>{text}</p>"))

        def docs_file(self, side, part, path, name_, here, first, note):
            """File `name_` of what was sent as `part`. Its scripts may read the files at `here` and nothing else."""
            root = os.path.realpath(docs_dir(cfg, side, part)) if cfg.uploads else ""
            if not root or not os.path.isdir(root):
                return self.send(404, note(f"There is no {dict(docs='documentation', site='page').get(part, part + ' report')} of {html.escape(side.name)} here yet."))
            target = os.path.realpath(os.path.join(root, urllib.parse.unquote(name_)))
            if os.path.isdir(target):
                if not path.endswith("/"):
                    return self.redirect(path + "/")
                target = os.path.join(target, "index.html")
            if not target.startswith(root + os.sep) or not os.path.isfile(target):
                return self.send(404, note(f'There is no such page. <a href="{first}">First page</a>'))
            with open(target, "rb") as f:
                data = f.read()
            kind = mimetypes.guess_type(target)[0] or "application/octet-stream"
            if kind.startswith("text/") or kind in ("application/javascript", "application/json"):
                kind += "; charset=utf-8"
            self.send_response(200)
            self.send_header("Content-Type", kind)
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "private, no-cache")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Content-Security-Policy", f"default-src 'none'; script-src {here} 'unsafe-inline'; style-src {here} 'unsafe-inline'; "
                             f"img-src {here} data:; font-src {here} data:; connect-src {here}; worker-src {here} blob:; form-action 'none'; base-uri 'none'; frame-ancestors 'none'")
            self.end_headers()
            self.wfile.write(data)

        def from_node(self, job_id, what, first):
            """A node of an external job: POST .../files (a .tar.gz of what changed, with ?node=&state=)
            or .../claim (JSON {node, device, set, case, configs}). Authorized by the job's token."""
            reply = lambda code, data: self.send(code, json.dumps(data), kind="application/json")
            token = self.headers.get("Authorization", "").removeprefix("Bearer ").strip()
            j = q.external_job(job_id, token)
            if j is None:
                return reply(401, {"error": "Not this job's token."})
            query = urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query)
            if what == "spec":
                # what a node runs: everything about the job is the server's, set when it was created
                return reply(200, {"id": j["id"], "sha": j["sha"], "repository": repo_of(cfg, j), "state": j["state"], "project": j.get("project", "madnlp"),
                                   # the harness its nodes run, so that a node needs only the job file (madbench up)
                                   "harness_url": side_of(j).harness if is_side(j) else "https://github.com/madsuite-org/MadNLPBenchmark.jl",
                                   **({"private": True} if is_side(j) and side_of(j).private else {}),
                                   **({"local": "true", "changes": j.get("changes", "")} if j.get("local") else {}),
                                   **({"pull": str(j["pr"])} if j.get("pr") else {}),
                                   "sets": j.get("sets", side_of(j).sets if is_side(j) else "acopf,cops,mittelmann,cutest"), "only": ",".join(j.get("only", [])), **settings_of(j),
                                   "files": f"{cfg.base}/api/jobs/{j['id']}/files", "claim": f"{cfg.base}/api/jobs/{j['id']}/claim",
                                   "report": f"{reports_of(cfg, j)}/{folder(j)}/"})
            if what == "stream":
                # the ends of the logs a node is writing, every few seconds: kept in memory only, for
                # the workers page to show as they come (Sungho); results go through .../files
                node = query.get("node", [""])[0]
                if not re.fullmatch(r"[A-Za-z0-9_-]{1,40}", node):
                    return reply(400, {"error": "Give node."})
                if len(first) > STREAM_LIMIT:
                    return reply(413, {"error": "The stream is too large."})
                logs = read_stream(first)
                if logs is None:
                    return reply(400, {"error": "The stream is not a .tar.gz of logs."})
                q.seen(j, node)
                streams = q.__dict__.setdefault("streams", {})
                with q.changed:
                    held = streams.setdefault((j["id"], node), {})
                    now_ = time.time()
                    held.update({k: (now_, v) for k, v in logs.items()})
                    for k in [k for k, (t, _) in held.items() if now_ - t > 600]:
                        del held[k]
                return reply(200, {"cancel": j["state"] != "running"})
            if what == "retry":
                # a node done with its own pass asks for an instance that failed for a machine reason
                try:
                    data = json.loads(first or b"{}")
                except ValueError:
                    return reply(400, {"error": "The body is not JSON."})
                node, device = str(data.get("node", "")), str(data.get("device", ""))
                if not re.fullmatch(r"[A-Za-z0-9_-]{1,40}", node) or device not in DEVICES:
                    return reply(400, {"error": "Give node and device."})
                if j["state"] != "running":
                    return reply(200, {"cancel": True})
                q.seen(j, node)
                device = j["devices"] if j.get("devices") in DEVICES else device
                found = next_retry(cfg, q, j, node, device)
                return reply(200, {"cancel": False, **(found or {})})
            if what == "claim":
                try:
                    data = json.loads(first or b"{}")
                except ValueError:
                    return reply(400, {"error": "The body is not JSON."})
                node, device, set_name, case = (str(data.get(k, "")) for k in ("node", "device", "set", "case"))
                device = j["devices"] if j.get("devices") in DEVICES else device        # of a job on one device, whatever its node says
                configs = [str(c) for c in data.get("configs", []) if isinstance(c, str)]
                if not (re.fullmatch(r"[A-Za-z0-9_-]{1,40}", node) and device in DEVICES and re.fullmatch(solverpages.SET_NAME, set_name)
                        and re.fullmatch(r"[A-Za-z0-9_.+-]{1,100}", case) and all(re.fullmatch(r"[A-Za-z0-9_.+-]{1,100}", c) for c in configs)):
                    return reply(400, {"error": "Give node, device, set, case and configs."})
                if j["state"] != "running" or j["nodes"].get(node, {}).get("state") == "quarantined":
                    return reply(200, {"todo": [], "cancel": True})
                q.seen(j, node)
                todo = [c for c in configs if c not in solved_already(cfg, j, device, set_name, case, configs)]
                if todo and not q.claim(j, node, f"{device}/{set_name}/{case}"):
                    todo = []
                return reply(200, {"todo": todo, "cancel": False})
            node, state = query.get("node", [""])[0], query.get("state", ["running"])[0]
            host = query.get("host", [""])[0]
            if not re.fullmatch(r"[A-Za-z0-9_-]{1,40}", node) or state not in NODE_STATES:
                return reply(400, {"error": "Give node, and a state of " + ", ".join(NODE_STATES) + "."})
            if not cfg.uploads:
                return reply(503, {"error": "Uploads are not set up on this server."})
            fd, path = tempfile.mkstemp(dir=cfg.uploads, prefix=".up-", suffix=".tar.gz")
            try:
                with os.fdopen(fd, "wb") as out:
                    out.write(first)
                    left = int(self.headers.get("Content-Length", 0)) - len(first)
                    if left + len(first) > cfg.upload_limit:
                        return reply(413, {"error": "The upload is too large."})
                    while left > 0:
                        chunk = self.rfile.read(min(left, 1 << 20))
                        if not chunk:
                            break
                        out.write(chunk)
                        left -= len(chunk)
                q.seen(j, node, re.sub(r"[^A-Za-z0-9_.-]", "", host))
                if j["state"] == "running":
                    q.node_state(j, node, state)
                problem = receive_job_files(cfg, q, j, node, path, state) if os.path.getsize(path) else None
            finally:
                os.remove(path)
            if problem:
                return reply(400, {"error": problem})
            # a node put aside is told to stop, as for a cancelled job
            out_ = j.get("nodes", {}).get(node, {}).get("state") == "quarantined"
            return reply(200, {"cancel": j["state"] == "cancelled" or out_, "quarantined": out_, "state": j["state"], "report": f"{reports_of(cfg, j)}/{folder(j)}/"})

        def api(self, method, path, body):
            reply = lambda code, data: self.send(code, json.dumps(data), kind="application/json")
            login = self.api_login()
            if not login:
                return reply(401, {"error": "Sign in, or send a GitHub token as Authorization: Bearer <token>."})
            permission = q.permission(login)
            if path == "/queue/api/me":
                return reply(200, {"login": login, "permission": permission, "can_run": permission in WRITE})
            if permission not in WRITE:
                return reply(403, {"error": f"{login} has no write access to {cfg.repo}."})
            if method in ("POST", "PATCH") and self.headers.get("Content-Type", "").split(";")[0].strip() != "application/json":
                # a form on another site cannot send this without the browser asking first
                return reply(415, {"error": "Send JSON, with Content-Type: application/json."})
            try:
                data = json.loads(body or b"{}")
            except ValueError:
                return reply(400, {"error": "The body is not JSON."})
            parts = path[len("/queue/api/"):].strip("/").split("/")
            reads = lambda x: q.reads(login, x.get("project"))       # a job or a report of a private package is as if it were not there
            find = lambda i: next((j for j in q.data["jobs"] if i.isdigit() and j["id"] == int(i) and reads(j)), None)
            if parts == ["packages"] and method == "GET":
                # what is benchmarked here, for madbench and anyone else: one source for every client
                madnlp = {"key": "madnlp", "name": "MadNLP", "repo": cfg.repo, "harness": "https://github.com/madsuite-org/MadNLPBenchmark.jl",
                          "default_branch": "master", "sets": "acopf,cops,mittelmann,cutest", "configs": sorted(known_configs(cfg)), "url": cfg.reports + "/"}
                return reply(200, {"packages": [madnlp] + [{"key": x.key, "name": x.name, "repo": x.repo, "harness": x.harness, "default_branch": x.default,
                                                             "sets": x.sets, "configs": sorted(x.configs), "devices": list(x.devices), "private": x.private,
                                                             "url": side_base(cfg, x) + "/"} for x in SIDES.values() if q.reads(login, x.key)]})
            if len(parts) == 3 and parts[0] == "docs" and parts[1] in SIDES and q.reads(login, parts[1]) and parts[2] == "token" and method == "POST":
                # shown once; a new one ends the one before
                fresh = secrets.token_urlsafe(32)
                with q.changed:
                    q.data.setdefault("docs_tokens", {})[parts[1]] = hashlib.sha256(fresh.encode()).hexdigest()
                    q.save()
                return reply(201, {"token": fresh, "upload": f"{cfg.base}/api/docs/{parts[1]}"})
            if parts == ["jobs"] and method == "GET":
                q.settle_all(cfg)
                jobs = q.jobs("running") + sorted(q.jobs("waiting"), key=order) + list(reversed(q.jobs("finished", "failed", "cancelled", "skipped")))
                want = (urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query).get("project") or [""])[0]
                if want:
                    jobs = [j for j in jobs if (j.get("project") or "madnlp") == want]
                return reply(200, {"jobs": [public(cfg, j) for j in jobs if reads(j)]})
            if parts == ["jobs"] and method == "POST":
                unknown = sorted(set(data) - {"pr", "master", "branch", "commit", "keep", "node", "external", "sets", "subset", "instances", "note", "label", "local", "project", *DEFAULTS})
                if unknown:
                    # a field this app does not know would otherwise be ignored without a word
                    return reply(400, {"error": "Unknown fields: " + ", ".join(unknown) + "."})
                keep = bool(data.get("keep", True))
                settings = {k: str(data.get(k) or DEFAULTS[k]) for k in DEFAULTS}
                project = str(data.get("project") or "madnlp")
                side = SIDES.get(project)
                if project != "madnlp" and (side is None or not q.reads(login, project)):
                    return reply(400, {"error": "project is one of madnlp, " + ", ".join(SIDES) + "."})
                if side is not None:
                    # a package the app renders itself: its configurations, solver options if it takes them; its sets are its own
                    settings["config"] = str(data.get("config") or side.default_config)
                    configs_ = settings["config"].split(",")
                    if settings["options"] and side.systems:
                        problem = options_problem(settings["options"])
                        if problem:
                            return reply(400, {"error": problem})
                        settings["config"] = options_config(settings["options"])        # runs in place of a configuration with a name
                    if not all(map(side.takes, configs_)) or settings["options"] and not side.systems or settings["harness"] or data.get("subset"):
                        return reply(400, {"error": f"A {side.name} job takes devices, sets, instances, note, label{', options' if side.systems else ''} and a configuration of "
                                                    + ", ".join(sorted(side.configs)) + "."})
                    settings["devices"] = settings["devices"] if data.get("devices") else ",".join(d for d in side.devices if d != "amdgpu" and not (side.private and d == "cpu"))        # those when asked
                    devices = settings["devices"].split(",")
                    if not set(devices) <= set(side.devices) or ("amdgpu" in devices or side.private) and len(devices) > 1:
                        return reply(400, {"error": f"A {side.name} job runs on {' or '.join(side.devices)}: give \"devices\"."})
                    if not data.get("external"):
                        return reply(400, {"error": f"A {side.name} job runs where you start its nodes: create it with \"external\": true."})
                    # MadIPM's reference, HiGHS, runs beside it on the host unless a configuration is named
                    if "highs" in side.configs and settings["config"] == "default" and settings["devices"] == "cpu" and not data.get("config"):
                        settings["config"] = "default,highs"
                problem = None if side is not None else settings_problem(cfg, settings)
                if problem:
                    return reply(400, {"error": problem})
                if not data.get("external"):
                    return reply(400, {"error": "A job runs where you start its nodes: create it with \"external\": true "
                                                "(runner/publish.sh new does), then run runner/publish.sh run on your machines."})
                if data.get("external"):
                    # run on a machine of the caller's: it publishes through /queue/api/jobs/<id>/files
                    if not cfg.uploads:
                        return reply(503, {"error": "Uploads are not set up on this server."})
                    what = {k: data[k] for k in ("master", "pr", "branch", "commit", "local") if data.get(k)}
                    purpose = " ".join(str(data.get("note") or "").split())
                    if len(purpose) > 200:
                        return reply(400, {"error": "A note is up to 200 characters."})
                    sets = str(data.get("sets") or (side.sets if side is not None else "acopf,cops,mittelmann,cutest"))
                    if not re.fullmatch(rf"{solverpages.SET_NAME}(,{solverpages.SET_NAME}){{0,9}}", sets):
                        return reply(400, {"error": "sets is a comma-separated list of set names."})
                    if side is not None and not set(sets.split(",")) <= side.known:
                        return reply(400, {"error": f"The sets of {side.name} are " + ", ".join(sorted(side.known)) + "."})
                    settings = settings | {"sets": sets}
                    if side is not None and data.get("instances"):
                        # a list of names, kept as given: the nodes time those of them their sets have
                        given = data.get("instances")
                        if not (isinstance(given, list) and 0 < len(given) <= 5000 and all(isinstance(x, str) and re.fullmatch(r"[A-Za-z0-9_.+-]{1,100}", x) for x in given)):
                            return reply(400, {"error": "instances is a list of instance names."})
                        settings = settings | {"only": sorted(set(given)), "subset": "listed instances"}
                    elif data.get("subset") or data.get("instances"):
                        given = data.get("instances") or []
                        if not isinstance(given, list) or len(given) > 5000:
                            return reply(400, {"error": "instances is a list of instance names."})
                        only, problem = resolve_subset(cfg, str(data.get("subset") or ""), [str(x) for x in given], sets.split(","), settings["devices"])
                        if problem:
                            return reply(400, {"error": problem})
                        settings = settings | {"only": only, "subset": str(data.get("subset") or "") + (" + listed instances" if given else "")}
                    if len(what) != 1 or ("pr" in what and not str(what["pr"]).isdigit()):
                        return reply(400, {"error": "Give one of master, pr, branch, commit or local."})
                    if "local" in what:
                        # code on the creator's machines only (Sungho): the commit of a checkout there,
                        # and a hash of its uncommitted changes, if any; its nodes check both
                        loc = what["local"]
                        if not (isinstance(loc, dict) and re.fullmatch(r"[0-9a-f]{40}", str(loc.get("commit", "")))
                                and re.fullmatch(r"([0-9a-f]{40})?", str(loc.get("changes") or ""))
                                and re.fullmatch(r"[A-Za-z0-9 ._/+-]{0,60}", str(loc.get("name") or ""))):
                            return reply(400, {"error": 'local is {"commit": <40 hex>, "changes": <40 hex of the uncommitted diff, or "">, "name": <up to 60 characters>}.'})
                    job, token = q.add_external(login, {k: (int(v) if k == "pr" else v) for k, v in what.items()}, settings | ({"purpose": purpose} if purpose else {}), project)
                    if job is None:
                        return reply(400, {"error": token})
                    if data.get("label"):
                        problem = set_label(cfg, q, job, data["label"])
                        if problem:
                            return reply(400, {"error": f"Job {job['id']} is created, but has no label: {problem}", "id": job["id"], "token": token})
                    return reply(201, public(cfg, job) | {"token": token, "files": f"{cfg.base}/api/jobs/{job['id']}/files",
                                                          "claim": f"{cfg.base}/api/jobs/{job['id']}/claim"})
                node = str(data.get("node") or "")
                if node and node not in [n["name"] for n in cfg.nodes]:
                    return reply(400, {"error": "Unknown machine; it is one of " + ", ".join(n["name"] for n in cfg.nodes) + "."})
                if data.get("master"):
                    try:
                        return reply(201, public(cfg, q.place(q.add_master_now(login, settings, keep), node)))
                    except ValueError as err:
                        return reply(400, {"error": str(err)})
                if isinstance(data.get("branch") or data.get("commit"), str):
                    job, problem = q.add_ref(data.get("branch") or data.get("commit"), login, keep, settings)
                    return reply(400, {"error": problem}) if problem else reply(201, public(cfg, q.place(job, node)))
                pr = data.get("pr")
                if not isinstance(pr, int) or pr <= 0:
                    return reply(400, {"error": 'Give {"pr": <number>}, {"branch": "<name>"}, {"commit": "<sha>"} or {"master": true}.'})
                problem = q.add_pr(pr, login, keep, settings)
                if problem:
                    return reply(400, {"error": problem})
                return reply(201, public(cfg, q.place([j for j in q.jobs("waiting") if j.get("pr") == pr][-1], node)))
            if len(parts) == 2 and parts[0] == "jobs" and method == "GET":
                j = find(parts[1])
                return reply(200, public(cfg, j)) if j else reply(404, {"error": "There is no such job."})
            if len(parts) == 3 and parts[0] == "jobs" and parts[2] == "note" and method == "POST":
                # what a job is for, set or changed by whoever started it (or an admin)
                j = find(parts[1])
                if j is None:
                    return reply(404, {"error": "There is no such job."})
                if j["by"].lower() != login.lower() and permission != "admin":
                    return reply(403, {"error": "Only who started the job can change its note."})
                purpose = " ".join(str(data.get("note") or "").split())
                if len(purpose) > 200:
                    return reply(400, {"error": "A note is up to 200 characters."})
                with q.changed:
                    j["purpose"] = purpose
                    q.save()
                if j.get("external"):
                    write_run_json(cfg, j)
                return reply(200, public(cfg, j))
            if len(parts) == 3 and parts[0] == "jobs" and parts[2] == "failures" and method == "POST":
                # how many machine failures in a row put a node of this job aside
                j, n = find(parts[1]), data.get("failures")
                if j is None or not j.get("external"):
                    return reply(404, {"error": "There is no such job run elsewhere."})
                if j["by"].lower() != login.lower() and permission != "admin":
                    return reply(403, {"error": "Only who started the job can change this."})
                if type(n) is not int or not QUARANTINE_AFTER <= n <= 50:
                    return reply(400, {"error": f"failures is a number from {QUARANTINE_AFTER} to 50."})
                with q.changed:
                    j["quarantine_after"] = n
                    q.save()
                return reply(200, public(cfg, j) | {"failures": n})
            if len(parts) == 3 and parts[0] == "jobs" and parts[2] == "token" and method == "POST":
                # a new token for a job run elsewhere, the old one no longer valid: for one that leaked. Its
                # nodes still running hold the old one and stop reaching the site
                j = find(parts[1])
                if j is None or not j.get("external"):
                    return reply(404, {"error": "There is no such job run elsewhere."})
                if j["by"].lower() != login.lower() and permission != "admin":
                    return reply(403, {"error": "Only who started the job can replace its token."})
                fresh = secrets.token_urlsafe(32)
                with q.changed:
                    j["token_hash"] = hashlib.sha256(fresh.encode()).hexdigest()
                    q.save()
                return reply(200, public(cfg, j) | {"token": fresh})
            if len(parts) == 3 and parts[0] == "jobs" and parts[2] == "reopen" and method == "POST":
                # a job run elsewhere that ended failed (its nodes could not set up) runs again: new
                # nodes carry on with what it has
                j = find(parts[1])
                if j is None or not j.get("external"):
                    return reply(404, {"error": "There is no such job run elsewhere."})
                if j["by"].lower() != login.lower() and permission != "admin":
                    return reply(403, {"error": "Only who started the job can reopen it."})
                if j["state"] != "failed":
                    return reply(400, {"error": f"Job {j['id']} is {j['state']}; only a failed job can be reopened."})
                with q.changed:
                    j["state"], j["ended"] = "running", None
                    q.save()
                write_run_json(cfg, j)
                return reply(200, public(cfg, j))
            if len(parts) == 3 and parts[0] == "jobs" and parts[2] == "rerun" and method == "POST":
                # results thrown away and the instances handed out again (Vole, Sungho): by instance
                # ("set/case" or "case"), or everything a node sent; a finished job runs again for them
                j = find(parts[1])
                if j is None or not j.get("external"):
                    return reply(404, {"error": "There is no such job run elsewhere."})
                if j["by"].lower() != login.lower() and permission != "admin":
                    return reply(403, {"error": "Only who started the job can rerun its instances."})
                names, node = data.get("instances") or [], str(data.get("node") or "")
                if not isinstance(names, list) or not all(isinstance(x, str) for x in names) or not (names or node):
                    return reply(400, {"error": 'Give "instances": ["set/case" or "case", ...] or "node": "<node>".'})
                prov = load_provenance(cfg, j)
                keys = {k for k, (n, *_rest) in prov.items() if (node and n == node)
                        or any(k.split("/", 1)[1].rsplit("/", 1)[0] == x or k.split("/")[2] == x for x in names)}
                # results sent before nodes were recorded are found in the result files themselves
                keys |= {f"{dev}/{set_name}/{case}/{config}" for dev, set_name, case, config in result_keys(cfg, j)
                         if any(x in (case, f"{set_name}/{case}") for x in names)}
                if not keys:
                    return reply(400, {"error": "No results of this job match."})
                n_ = requeue(cfg, q, j, keys)
                if node and j["nodes"].get(node):
                    with q.changed:
                        j["nodes"][node]["state"] = "quarantined"
                        q.save()
                if j["state"] != "running":
                    with q.changed:
                        j["state"], j["ended"] = "running", None
                        q.save()
                write_run_json(cfg, j)
                return reply(200, public(cfg, j) | {"rerun": n_, "note": "start a node (runner/publish.sh run) if none is running"})
            if len(parts) == 3 and parts[0] == "jobs" and parts[2] == "label" and method == "POST":
                # a run's label: its column's name in a report, unless the report names it
                j = find(parts[1])
                if j is None:
                    return reply(404, {"error": "There is no such job."})
                problem = set_label(cfg, q, j, data.get("label"))
                return reply(400, {"error": problem}) if problem else reply(200, public(cfg, j))
            if parts == ["suspects"] and method == "GET":
                # the usual suspects, for a device: what MadNLP fails in most runs, with how often
                args_ = urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query)
                device = (args_.get("device") or ["cuda"])[0]
                if device not in ("cpu", "cuda"):
                    return reply(400, {"error": "device is cpu or cuda."})
                found = usual_suspects(cfg, device)
                return reply(200, {"device": device, "rule": "failed at least once by the best quarter of the finished full runs' configurations, ranked by instances solved",
                                   "suspects": [{"instance": k, "failed": f_, "runs": n_} for k, (f_, n_) in sorted(found.items(), key=lambda kv: (-kv[1][0] / kv[1][1], kv[0]))]})
            if parts[:1] == ["reports"]:
                # reports, apart from runs (Sungho): compositions of runs, each a column with a label
                if not cfg.uploads:
                    return reply(503, {"error": "Uploads are not set up on this server."})
                with q.changed:
                    store = load_reports(cfg)
                    r = store["reports"].get(parts[1]) if len(parts) == 2 else None
                    r = r if r is None or reads(r) else None
                    if parts == ["reports"] and method == "GET":
                        want = (urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query).get("project") or [""])[0]
                        return reply(200, {"reports": [public_report(cfg, x) for x in sorted(store["reports"].values(), key=lambda x: -x["id"])
                                                       if reads(x) and (not want or x.get("project", "madnlp") == want)]})
                    if parts == ["reports"] and method == "POST" or (len(parts) == 2 and method == "PATCH"):
                        if len(parts) == 2 and r is None:
                            return reply(404, {"error": "There is no such report."})
                        unknown = sorted(set(data) - {"title", "runs", "project"})
                        if unknown:
                            return reply(400, {"error": "Unknown fields: " + ", ".join(unknown) + "."})
                        title = " ".join(str(data.get("title") or (r or {}).get("title") or "").split())
                        if not 1 <= len(title) <= 120:
                            return reply(400, {"error": "Give a title, up to 120 characters."})
                        # a report is of one package's runs: MadNLP's (built by the builder) or ExaModels' (exa.py)
                        project = (r or {}).get("project") or str(data.get("project") or "madnlp")
                        if project != "madnlp" and (project not in SIDES or not q.reads(login, project)):
                            return reply(400, {"error": "project is one of madnlp, " + ", ".join(SIDES) + "."})
                        side = SIDES.get(project)
                        if "runs" not in data and r is not None:
                            runs, problem = r["runs"], None
                        else:
                            given = data.get("runs")
                            runs, problem = side_report_runs(cfg, q, side, given) if side is not None else report_runs(q, given)
                        if problem:
                            return reply(400, {"error": problem})
                        by_id = {j["id"]: j for j in q.data["jobs"]}
                        if side is None and any((by_id.get(c["job"]) or {}).get("project", "madnlp") != project for c in runs):
                            return reply(400, {"error": f"Every run of a report of {project} is a job of {project}."})
                        if r is None:
                            r = {"id": store["next"], "by": login, "created": int(time.time())}
                            store["next"] += 1
                        r.update(title=title, runs=runs)
                        if project in SIDES:
                            r["project"] = project
                        store["reports"][str(r["id"])] = r
                        save_reports(cfg, store)
                        if project not in SIDES:
                            write_report_spec(cfg, r)      # ExaModels' are rendered by the app
                        return reply(201 if method == "POST" else 200, public_report(cfg, r, links))
                    if len(parts) == 2 and method == "GET":
                        return reply(200, public_report(cfg, r, links)) if r else reply(404, {"error": "There is no such report."})
                    if len(parts) == 2 and method == "DELETE":
                        if r is None:
                            return reply(404, {"error": "There is no such report."})
                        if r["by"].lower() != login.lower() and permission != "admin":
                            return reply(403, {"error": "Only who made the report can delete it."})
                        del store["reports"][parts[1]]
                        save_reports(cfg, store)
                        shutil.rmtree(os.path.join(cfg.uploads, f"report-{r['id']}"), ignore_errors=True)
                        return reply(200, {"deleted": r["id"]})
                return reply(405, {"error": "Not a method of reports."})
            if len(parts) == 3 and parts[0] == "jobs" and parts[2] == "cancel" and method == "POST":
                j = find(parts[1])
                if j is None:
                    return reply(404, {"error": "There is no such job."})
                return reply(200, public(cfg, j)) if q.cancel(j["id"], login) else reply(403, {"error": "That job cannot be cancelled by you."})
            if parts == ["nodes"] and method == "GET":
                return reply(200, {"nodes": [{"name": n["name"], "down": q.down(n["name"])} for n in cfg.nodes]})
            if len(parts) == 3 and parts[0] == "nodes" and parts[2] == "up" and method == "POST":
                if parts[1] not in [n["name"] for n in cfg.nodes]:
                    return reply(404, {"error": "There is no such machine."})
                q.mark_up(parts[1])
                return reply(200, {"name": parts[1], "down": None})
            if parts == ["pulls"] and method == "GET":
                return reply(200, {"pulls": q.open_pulls()})
            if len(parts) == 3 and parts[0] == "pulls" and parts[2] == "update" and method == "POST" and parts[1].isdigit():
                problem = q.update(int(parts[1]), login, bool(data.get("keep", True)))
                return reply(400, {"error": problem}) if problem else reply(200, {"jobs": [public(cfg, j) for j in q.jobs("waiting", "running") if j.get("pr") == int(parts[1]) and reads(j)]})
            return reply(404, {"error": "No such endpoint."})

        def report_page(self, path, login):
            member_of = lambda who: bool(who) and q.permission(who) in WRITE
            """A page or file of the reports. A report's own banner gets the links of the signed-in user."""
            if path in ("/", "/index.html"):
                return self.send(200, landing_page(cfg, login))
            base = urllib.parse.urlsplit(cfg.reports).path.rstrip("/")
            # a report by its long address: anyone with it may read it
            m = re.fullmatch(re.escape(base) + r"/r/([A-Za-z0-9_-]{20,64})(/.*)?", path)
            by_link = False
            name = links.name_of(m[1]) if m else None
            if name is not None:
                if not m[2]:
                    return self.redirect(path + "/")
                path, by_link = f"{base}/{name}{m[2]}", True
            elif path.startswith(base + "/r/"):
                # what a page under a long address refers to relatively (../style.css, ../<report>/):
                # the site's own files and reports, under the usual rules
                path = base + "/" + path[len(base) + 3:]
            rest = path[len(base):].strip("/")
            parts_ = rest.split("/") if rest else []
            # what is not public: the list of runs, and a report opened by its short address that was
            # not there before (its long one is shared instead)
            report = "/".join(parts_[:2]) if parts_[:1] == ["archive"] else (parts_[0] if parts_ and REPORT.fullmatch(parts_[0]) else None)
            listing = not parts_ or parts_ == ["index.html"]
            if links.path and not member_of(login) and not by_link and (listing or (report and not links.public(report))):
                return self.send(200 if not login else 403, signin(cfg, "" if not login else f"{login} has no write access to {cfg.repo}."))
            m = re.fullmatch(re.escape(urllib.parse.urlsplit(cfg.reports).path) + r"/(pr-\d+|master-[0-9a-f]{8}|run-[a-z0-9-]+)/workers\.html", path)
            if m and live_dir(cfg, m[1]) and os.path.isdir(live_dir(cfg, m[1])):
                return self.send(200, workers_page(cfg, login, m[1], q, urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query)))
            target = site_file(cfg, path)
            m = re.fullmatch(re.escape(urllib.parse.urlsplit(cfg.reports).path) + r"/pr-(\d+)/?", path)
            if target is None and m:
                # a pull request's page: its newest commit's report
                root = os.path.join(cfg.site, urllib.parse.urlsplit(cfg.reports).path.strip("/"))
                mine = [n for n in os.listdir(root) if re.fullmatch(rf"pr-{m[1]}-[0-9a-f]{{8}}", n)] if os.path.isdir(root) else []
                if mine:
                    newest = max(mine, key=lambda n: os.stat(os.path.join(root, n)).st_mtime)
                    return self.redirect(f"{cfg.reports}/{newest}/")
            if target is None:
                return self.send(404, "Not found", kind="text/plain")
            if os.path.isdir(os.path.realpath(os.path.join(cfg.site, urllib.parse.unquote(path).lstrip("/")))) and not path.endswith("/"):
                return self.redirect(path + "/")
            st = os.stat(target)
            kind = mimetypes.guess_type(target)[0] or "application/octet-stream"
            if kind.startswith("text/") or kind in ("application/javascript", "application/json"):
                kind += "; charset=utf-8"
            # a page differs by who is signed in, so its tag does too
            tag = '"%x-%x-%s"' % (st.st_mtime_ns, st.st_size, hashlib.sha256(f"{login}|{int(time.time() // 60)}".encode()).hexdigest()[:8] if target.endswith(".html") else "")
            if self.headers.get("If-None-Match") == tag:
                self.send_response(304)
                self.send_header("ETag", tag)
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            data = open(target, "rb").read()
            if target.endswith(".html"):
                data = data.replace(NAV.encode(), app_nav(cfg, login).encode(), 1)
                if (report and links.path and not links.public(report) and os.path.dirname(os.path.realpath(target))
                        == os.path.realpath(os.path.join(cfg.site, urllib.parse.urlsplit(cfg.reports).path.strip("/"), report))):
                    # a report's files (the solver logs, its raw data) by its long address, so that a
                    # link copied from the page opens for anyone it is given to, as the page does
                    share = f"{cfg.reports.rstrip('/')}/r/{links.token_of(report)}/"
                    data = data.replace(b'href="data/', f'href="{html.escape(share)}data/'.encode())
                if member_of(login) and os.path.realpath(target) == os.path.realpath(os.path.join(cfg.site, urllib.parse.urlsplit(cfg.reports).path.strip("/"), "index.html")):
                    # one dashboard: the jobs above the reports
                    # reports first (Sungho), then the queue, then the runs
                    # after the reports, before the past jobs (or at the end, where the page has none)
                    marker = b"<h2>Past jobs</h2>" if b"<h2>Past jobs</h2>" in data else b"</main>"
                    data = data.replace(marker, jobs_section(cfg, q, login).encode() + marker, 1)
                parts = path.strip("/").split("/")
                age = stalled(cfg, parts[1]) if len(parts) > 1 else None
                if age is not None:
                    member = bool(login) and q.permission(login) in WRITE
                    data = data.replace(b"</header>", b"</header>" + stall_note(cfg, login if member else None, parts[1], age).encode(), 1)
                if len(parts) > 1:
                    data = data.replace(b"</header>", b"</header>" + commits_panel(cfg, q, parts[1]).encode(), 1)
                    if len(parts) == 2 or parts[2] in ("", "index.html"):
                        # the job, in one line with the rest folded (Sungho): for anyone reading the
                        # report, its state, link and actions for members
                        panel = header_panel(cfg, q, login, parts[1], member_of(login), report, links)
                        data = data.replace(b"</header>", b"</header>" + panel.encode(), 1)
            self.send_response(200)
            self.send_header("Content-Type", kind)
            self.send_header("Content-Length", str(len(data)))
            self.send_header("ETag", tag)
            self.send_header("Last-Modified", email.utils.formatdate(st.st_mtime, usegmt=True))
            self.send_header("Cache-Control", "private, no-cache" if target.endswith(".html") else "no-cache")
            self.end_headers()
            self.wfile.write(data)

        def do_GET(self):
            path, _, query = self.path.partition("?")
            args = urllib.parse.parse_qs(query)
            own = self.site_of()
            if own:
                return self.site_page(own, path, args)
            m = re.fullmatch(r"/queue/api/jobs/(\d+)/spec", path)
            if m:
                return self.from_node(int(m[1]), "spec", b"")
            if path.startswith("/queue/api/"):
                return self.api("GET", path, b"")
            login = session(cfg, self.cookie("s"))
            member = bool(login) and q.permission(login) in WRITE
            if path == "/robots.txt":
                return self.send(200, "User-agent: *\nDisallow: /\n", kind="text/plain; charset=utf-8")
            if path == "/queue/run.sh":
                return self.send(200, run_script(cfg), kind="text/x-shellscript; charset=utf-8")
            if path == "/queue/madbench":
                # the command line tool (cli/madbench), and its one-line install (Sungho)
                with open(MADBENCH) as f:
                    return self.send(200, f.read(), kind="text/x-python; charset=utf-8")
            if path == "/queue/install.sh":
                return self.send(200, install_script(cfg), kind="text/x-shellscript; charset=utf-8")
            if path == "/queue/help":
                # for those who may use the site (Sungho), as every page of the app
                if not login:
                    return self.send(200, signin(cfg))
                if not member:
                    return self.send(403, shell(cfg, login, "No access", f"<p>{html.escape(login)} is not a member of {html.escape(cfg.repo.split('/')[0])} and has no write access to {html.escape(cfg.repo)}.</p>"))
                return self.send(200, help_page(cfg, login))
            if path == "/queue/version":
                # which code this app runs, to tell when a deploy has reached it
                return self.send(200, json.dumps({"commit": CODE_COMMIT}), kind="application/json")
            if path in ("/queue", "/queue/", "/queue/new") or path.startswith("/queue/job/"):
                # only the reports are public: every page of the app needs someone who may run jobs
                if not login:
                    return self.send(200, signin(cfg))
                if not member:
                    return self.send(403, shell(cfg, login, "No access", f"<p>{html.escape(login)} is not a member of {html.escape(cfg.repo.split('/')[0])} and has no write access to {html.escape(cfg.repo)}, so cannot see or start jobs.</p>"))
                if path == "/queue/new":
                    return self.send(200, new_page(cfg, q, login))
                if path.startswith("/queue/job/"):
                    job_id = path[len("/queue/job/"):]
                    j = next((j for j in q.data["jobs"] if job_id.isdigit() and j["id"] == int(job_id)), None)
                    if j and not q.reads(login, j.get("project")):
                        j = None
                    if j and is_side(j) and j.get("sha"):
                        return self.redirect(f"{reports_of(cfg, j)}/{folder(j)}/")
                    if j and j.get("sha") and site_file(cfg, f"{urllib.parse.urlsplit(cfg.reports).path}/{folder(j)}/"):
                        return self.redirect(f"{cfg.reports}/{folder(j)}/")
                    return self.send(200, job_page(cfg, q, login, j)) if j else self.send(404, jobs_page(cfg, q, login, "There is no such job."))
                return self.redirect(cfg.reports + "/") if cfg.site else self.send(200, jobs_page(cfg, q, login))
            if path == "/queue/site":
                # the sign-in of a package's own site: this one's, handed over by a ticket good for a minute
                side, to = SIDES.get(args.get("site", [""])[0]), args.get("to", ["/"])[0]
                if side is None or not side.host or not SITE_PATH.fullmatch(to):
                    return self.send(404, "Not found", kind="text/plain")
                if not login:
                    return self.send(200, signin(cfg, side=side), [("Set-Cookie", f"n={side.key}|{to}; Path=/queue; HttpOnly; Secure; SameSite=Lax; Max-Age=600")])
                if not q.reads(login, side.key):
                    return self.send(403, shell(cfg, login, "No access", f"<p>{html.escape(side.name)} is for members of {html.escape(side.repo.split('/')[0])}, and {html.escape(login)} is not one.</p>"))
                return self.redirect(f"https://{side.host}/_signin?t={site_ticket(cfg, side, 'sign_in', login, to, seconds=60)}")
            if path == "/queue/login":
                state = secrets.token_urlsafe(16)
                url = "https://github.com/login/oauth/authorize?" + urllib.parse.urlencode(
                    {"client_id": cfg.client_id, "redirect_uri": cfg.base + "/callback", "state": state, "allow_signup": "false"})
                return self.redirect(url, [("Set-Cookie", f"o={state}; Path=/queue; HttpOnly; Secure; SameSite=Lax; Max-Age=600")])
            if path == "/queue/callback":
                state = args.get("state", [""])[0]
                if not state or not hmac.compare_digest(state, self.cookie("o")):
                    return self.send(400, signin(cfg, "The sign-in did not match. Please try again."))
                try:
                    login = q.gh.user(args.get("code", [""])[0])
                except urllib.error.HTTPError:
                    login = None
                if not login:
                    return self.send(400, signin(cfg, "GitHub did not confirm the sign-in. Please try again."))
                key, _, to = self.cookie("n").partition("|")       # the site the sign-in was for, if another
                onward = f"{cfg.base}/site?" + urllib.parse.urlencode({"site": key, "to": to}) if key in SIDES else cfg.base + "/"
                return self.redirect(onward, [("Set-Cookie", "n=; Path=/queue; HttpOnly; Secure; SameSite=Lax; Max-Age=0"),
                                              ("Set-Cookie", f"s={new_session(cfg, login)}; Path=/; HttpOnly; Secure; SameSite=Lax; Max-Age={14 * 86400}")])
            if path == "/queue/runner/next":
                if not self.runner():
                    return self.send(401, "", kind="text/plain")
                q.wait(lambda: q.jobs("running") or q.jobs("waiting"), cfg.hold)
                job = q.take()
                if job is None:
                    return self.send(204, kind="text/plain")
                return self.send(200, json.dumps({k: job.get(k) for k in ("id", "kind", "pr", "sha")} | {"folder": folder(job), "keep": job.get("keep", True)}), kind="application/json")
            if path == "/queue/runner/cancel":
                if not self.runner():
                    return self.send(401, "", kind="text/plain")
                job_id = int(args.get("id", ["0"])[0] or 0)
                asked = lambda: any(j["id"] == job_id and j.get("cancel") for j in q.jobs("running")) or not any(j["id"] == job_id for j in q.jobs("running"))
                q.wait(asked, cfg.hold)
                return self.send(200, json.dumps({"cancel": asked()}), kind="application/json")
            for side in SIDES.values():
                if path == f"/{side.key}" or path.startswith(f"/{side.key}/"):
                    return self.side_page(side, path, login, member, args)
            return self.report_page(path, login)

        def side_page(self, side, path, login, member, args):
            """A package's benchmarks (exa.py, solver.py): its dashboard, a run's pages and a report's, for
            those who may use the site, as MadNLP's."""
            if path == f"/{side.key}":
                return self.redirect(path + "/")
            m = re.fullmatch(rf"/{side.key}(/(?:{'|'.join(DOCS_PARTS)})(?:/.*)?)", path)
            if side.host and m and SITE_PATH.fullmatch(m[1]):
                return self.redirect(f"https://{side.host}{m[1]}")          # where they are now, which asks who reads them
            if not login:
                return self.send(200, signin(cfg))
            if not member:
                return self.send(403, shell(cfg, login, "No access", f"<p>{html.escape(login)} is not a member of {html.escape(cfg.repo.split('/')[0])}.</p>"))
            if not q.reads(login, side.key):
                return self.send(403, shell(cfg, login, "No access", f"<p>{html.escape(side.name)} is for members of {html.escape(side.repo.split('/')[0])}, and {html.escape(login)} is not one.</p>"))
            parts = path[len(f"/{side.key}/"):].split("/")
            if parts[0] in DOCS_PARTS:
                return self.docs_page(side, parts[0], path, login) if len(parts) > 1 else self.redirect(path + "/")
            if parts in ([""], ["index.html"]):
                return self.send(200, side_dashboard(cfg, q, login, side))
            jobs = side_jobs(cfg, q, side)
            root_of = lambda j: os.path.join(cfg.uploads, folder(j)) if cfg.uploads else ""
            rm = re.fullmatch(r"report-(\d{1,6})", parts[0])
            report = load_reports(cfg)["reports"].get(rm[1]) if rm else None
            if report is not None and report.get("project") == side.key:
                jobs.update(guest_jobs(cfg, side, {c["job"] for c in report["runs"]} - set(jobs)))
                runs = [(c["label"], jobs.get(c["job"]), c.get("config")) for c in report["runs"]]
                if any(j is None for _, j, _ in runs):
                    return self.send(404, shell(cfg, login, "Not found", "<p>A run of this report is gone.</p>"))
                cols = side_columns(side, runs, root_of)
                j, crumb, subtitle = None, f"Report {report['id']}", report["title"]
                running = any(j_["state"] == "running" for _, j_, _ in runs)
                commit = ""
            else:
                ok = re.fullmatch(rf"{side.prefix}-x\d+-[a-z0-9-]{{0,40}}", parts[0])
                j = next((j for j in jobs.values() if folder(j) == parts[0]), None) if ok else None
                if j is None:
                    return self.send(404, shell(cfg, login, "Not found", "<p>There is no such run.</p>"))
                cols = side_columns(side, [(j.get("label") or f"job {j['id']}", j)], root_of, own=True)
                crumb, subtitle, running, commit = f"Job {j['id']}", display_name(j), j["state"] == "running", side_commit(side, j)
            if len(parts) == 1:
                return self.redirect(path + "/")
            page = "/".join(parts[1:]) or "index.html"
            if j is not None and page == "workers.html":
                return self.send(200, workers_page(cfg, login, parts[0], q, args))
            if j is not None and parts[1] == "data":
                return self.exa_data(path, login, j, root_of(j), "/".join(parts[2:]))
            if page.startswith("profiles/") and side.pages is solverpages:
                table = solverpages.profile_file(cols, page)
                return self.send(200 if table else 404, table or "Not found", kind="text/csv; charset=utf-8" if table else "text/plain")
            if page == "index.html":
                batches = solverpages.batch_section(dict.fromkeys(root_of(j_) for _, j_, *_ in (runs if j is None else [(None, j)]))) if side.pages is solverpages else ""
                content = ("" if batches and not cols.machines else side.pages.summary_page(cols)) + (f'<p class="m">{html.escape(side.remark)}</p>' if side.remark and cols.machines else "") + batches
            else:
                m = re.fullmatch(rf"({solverpages.SET_NAME})\.html", page)
                if not (m and m[1] in cols.sets):
                    return self.send(404, shell(cfg, login, "Not found", "<p>There is no such page.</p>"))
                content = side.pages.set_page(cols, m[1])
            stamp = side.pages.updated(sorted({root_of(j_) for _, j_, *_ in (runs if j is None else [(None, j)])}))
            line = (f'{origin_badge(subtitle)}<span class="subtitle">{html.escape(subtitle)}</span> {commit} '
                    f'<span class="state {"on" if running else "off"}">{"running" if running else "finished"}</span> '
                    f'<span class="m">updated <span class="ago" data-t="{stamp}">{stamp.replace("T", " ").rstrip("Z")} UTC</span></span>')
            menu = side.pages.tabs(cols, workers=j is not None and running, raw=j is not None)
            if j is not None:
                panel = f'<div class="jobbar">{job_details(cfg, j)} {"" if j.get("gone") else actions(cfg, q, login, j)}</div>'
            else:
                # a report's columns, to take away or add to, as on MadNLP's (Sungho)
                panel = (f'<div class="jobbar jobhead">{report_columns(cfg, q, login, parts[0])}'
                         f'<details class="more"><summary>Details</summary>{report_details(cfg, q, parts[0])}</details></div>')
            return self.send(200, side_shell(cfg, login, side, subtitle, crumb, line, menu, panel + content, running))

        def exa_data(self, path, login, j, root, rel):
            """A run's raw files: the result files, their metadata and summaries."""
            target = os.path.realpath(os.path.join(root, rel))
            if not (target == os.path.realpath(root) or target.startswith(os.path.realpath(root) + os.sep)):
                return self.send(404, "Not found", kind="text/plain")
            if os.path.isdir(target):
                if not path.endswith("/"):
                    return self.redirect(path + "/")
                items = sorted(os.listdir(target))
                rows = "".join(f'<li><a href="{html.escape(n)}{"/" if os.path.isdir(os.path.join(target, n)) else ""}">{html.escape(n)}</a></li>'
                               for n in items if not n.startswith(".") and (os.path.isdir(os.path.join(target, n)) or n.endswith(UPLOAD_KINDS + (".json",))))
                return self.send(200, shell(cfg, login, "Files", f'<h1 class="h4">Files of job {j["id"]}: /{html.escape(rel)}</h1><ul>{rows}</ul>'))
            if not os.path.isfile(target) or not target.endswith(UPLOAD_KINDS + (".json",)):
                return self.send(404, "Not found", kind="text/plain")
            with open(target, "rb") as f:
                return self.send(200, f.read().decode("utf-8", "replace"), kind="text/plain; charset=utf-8")

        def do_PATCH(self):
            if self.site_of():
                return self.send(405, "Method not allowed", kind="text/plain; charset=utf-8")
            body = self.rfile.read(min(int(self.headers.get("Content-Length", 0)), 1 << 20))
            if self.path.startswith("/queue/api/"):
                return self.api("PATCH", self.path.partition("?")[0], body)
            return self.send(405, "Method not allowed", kind="text/plain; charset=utf-8")

        def do_DELETE(self):
            if self.site_of():
                return self.send(405, "Method not allowed", kind="text/plain; charset=utf-8")
            m = re.fullmatch(r"/queue/api/docs/([a-z0-9]+)/(preview/[a-z0-9-]{1,20})", self.path.partition("?")[0])
            if m and m[1] in SIDES:
                return self.docs_upload(SIDES[m[1]], m[2], b"")
            if self.path.startswith("/queue/api/"):
                return self.api("DELETE", self.path.partition("?")[0], b"")
            return self.send(405, "Method not allowed", kind="text/plain; charset=utf-8")

        def do_POST(self):
            if self.site_of():
                return self.send(405, "Method not allowed", kind="text/plain; charset=utf-8")
            body = self.rfile.read(min(int(self.headers.get("Content-Length", 0)), 1 << 20))
            if self.path.startswith("/queue/api/results"):
                return self.upload(body)
            m = re.fullmatch(r"/queue/api/docs/([a-z0-9]+)(?:/(coverage|site|dev|preview/[a-z0-9-]{1,20}|v[A-Za-z0-9.+-]{1,40}))?", self.path.partition("?")[0])
            if m and m[1] in SIDES:
                return self.docs_upload(SIDES[m[1]], m[2] or "docs", body)
            m = re.fullmatch(r"/queue/api/jobs/(\d+)/(files|claim|retry|spec|stream)", self.path.partition("?")[0])
            if m:
                return self.from_node(int(m[1]), m[2], body)
            if self.path.startswith("/queue/api/"):
                return self.api("POST", self.path.partition("?")[0], body)
            if self.path == "/queue/hook":
                mac = "sha256=" + hmac.new(cfg.hook_secret, body, hashlib.sha256).hexdigest()
                if not cfg.hook_secret or not hmac.compare_digest(mac, self.headers.get("X-Hub-Signature-256", "")):
                    return self.send(401, "", kind="text/plain")
                event, data = self.headers.get("X-GitHub-Event"), json.loads(body or b"{}")
                if (data.get("repository") or {}).get("full_name") != cfg.repo:
                    return self.send(204, kind="text/plain")
                # a /benchmark comment no longer queues a run on the app's machine: jobs run where their
                # creator starts nodes (Sungho)
                if event == "push" and data.get("ref") == "refs/heads/master" and not data.get("deleted"):
                    if cfg.master_pushed:
                        try:
                            with open(cfg.master_pushed, "a"):
                                os.utime(cfg.master_pushed)
                        except OSError:
                            pass
                return self.send(204, kind="text/plain")
            if self.path == "/queue/runner/status":
                if not self.runner():
                    return self.send(401, "", kind="text/plain")
                msg = json.loads(body or b"{}")
                ok = q.report(int(msg.get("id", 0)), msg.get("state"))
                return self.send(204 if ok else 409, kind="text/plain")
            login = session(cfg, self.cookie("s"))
            form = urllib.parse.parse_qs(body.decode(errors="replace"))
            get = lambda k: form.get(k, [""])[0]
            if not login or not hmac.compare_digest(get("csrf"), sign(cfg, "csrf|" + login)):
                return self.send(403, signin(cfg, "Please sign in again."))
            if self.path == "/queue/logout":
                return self.redirect(cfg.base + "/", [("Set-Cookie", "s=; Path=/; HttpOnly; Secure; SameSite=Lax; Max-Age=0")])
            if q.permission(login) not in WRITE:
                return self.send(403, shell(cfg, login, "No access", "<p>Only people with write access to the repository can do that.</p>"))
            if self.path == "/queue/add":
                pr = get("pr").strip().lstrip("#")
                if not pr.isdigit() or len(pr) > 7:
                    return self.send(400, jobs_page(cfg, q, login, "Give the number of a pull request."))
                problem = q.add_pr(int(pr), login)
                return self.send(400, jobs_page(cfg, q, login, problem)) if problem else self.redirect(cfg.base + "/")
            if self.path == "/queue/new":
                what, keep = get("what"), get("keep") != "0"
                node = get("node")
                if node and node not in [n["name"] for n in cfg.nodes]:
                    return self.send(400, new_page(cfg, q, login, "Unknown machine."))
                settings = {k: get(k).strip() or DEFAULTS[k] for k in DEFAULTS}
                problem = settings_problem(cfg, settings)
                if problem:
                    return self.send(400, new_page(cfg, q, login, problem))
                if what == "master":
                    try:
                        q.place(q.add_master_now(login, settings, keep), node)
                    except ValueError as err:
                        return self.send(400, new_page(cfg, q, login, str(err)))
                    return self.redirect(cfg.base + "/")
                if what == "ref":
                    job, problem = q.add_ref(get("ref"), login, keep, settings)
                    if job:
                        q.place(job, node)
                    return self.send(400, new_page(cfg, q, login, problem)) if problem else self.redirect(cfg.base + "/")
                if not what.isdigit():
                    return self.send(400, new_page(cfg, q, login, "Choose what to benchmark."))
                problem = q.add_pr(int(what), login, keep, settings)
                if not problem:
                    q.place([j for j in q.jobs("waiting") if j.get("pr") == int(what)][-1], node)
                return self.send(400, new_page(cfg, q, login, problem)) if problem else self.redirect(cfg.base + "/")
            if self.path == "/queue/new-report":
                side, ticked = SIDES.get(get("project")), form.get("run", [])
                if side is None or not q.reads(login, side.key) or not all(re.fullmatch(r"\d{1,9}(:[A-Za-z0-9_.+-]{1,100})?", v) for v in ticked):
                    return self.send(400, shell(cfg, login, "Report", "<p>No such run.</p>"))
                rid, problem = add_report(cfg, q, side, get("title"), ticked_columns(cfg, q, side, ticked), login)
                if problem:
                    return self.send(400, shell(cfg, login, "Report", f"<p>{html.escape(problem)}</p>"))
                return self.redirect(f"{side_base(cfg, side)}/report-{rid}/")
            if self.path == "/queue/report-columns":
                rid = get("report")
                if not q.reads(login, (load_reports(cfg)["reports"].get(rid) or {}).get("project")):
                    rid = ""
                add, remove = get("add"), get("remove")
                column = lambda v: v if re.fullmatch(r"\d{1,9}(:[A-Za-z0-9_.+-]{1,100})?", v) else None
                problem = change_report(cfg, q, rid, add=column(add), label=get("name").strip(), remove=column(remove)) if rid.isdigit() else "No such report."
                if problem:
                    return self.send(400, shell(cfg, login, "Report", f"<p>{html.escape(problem)}</p>"))
                project = load_reports(cfg)["reports"][rid].get("project")
                return self.redirect(f"{side_base(cfg, project) if project in SIDES else cfg.reports}/report-{rid}/")
            if self.path == "/queue/update":
                pr = get("pr")
                if not pr.isdigit():
                    return self.send(400, jobs_page(cfg, q, login, "Give the number of a pull request."))
                problem = q.update(int(pr), login, get("keep") != "0")
                return self.send(400, jobs_page(cfg, q, login, problem)) if problem else self.redirect(cfg.base + "/")
            if self.path == "/queue/node-up":
                if get("node") in [n["name"] for n in cfg.nodes]:
                    q.mark_up(get("node"))
                return self.redirect(cfg.base + "/")
            if self.path == "/queue/cancel":
                job_id = get("id")
                if not job_id.isdigit() or any(j["id"] == int(job_id) and not q.reads(login, j.get("project")) for j in q.data["jobs"]) or not q.cancel(int(job_id), login):
                    return self.send(403, jobs_page(cfg, q, login, "That job cannot be cancelled by you."))
                return self.redirect(cfg.base + "/")
            return self.send(404, "Not found", kind="text/plain")

    return H


if __name__ == "__main__":
    cfg = Config()
    q = Queue(cfg, GitHub(cfg))
    # the app runs no jobs itself any more (Sungho, 2026-11-12): a job runs where its creator starts
    # nodes, so nobody's code runs on the app's machines
    if cfg.builder:
        threading.Thread(target=Builder(cfg).serve, daemon=True).start()
    backfill_by(cfg, q)
    server = http.server.ThreadingHTTPServer(("127.0.0.1", cfg.port), handler(cfg, q))
    server.daemon_threads = True
    server.serve_forever()
