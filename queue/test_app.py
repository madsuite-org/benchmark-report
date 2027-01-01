"""Tests of the run queue, with GitHub replaced by a fake.

    python3 -m unittest discover -s queue
"""

import hashlib, hmac, http.client, http.server, json, os, shutil, re, subprocess, sys, tempfile, threading, time, unittest, urllib.error, urllib.parse
from http.server import ThreadingHTTPServer

sys.path.insert(0, os.path.dirname(__file__))
import sys
import app

REPO = "o/r"


class FakeGitHub:
    def __init__(self):
        self.pulls = {}            # number => (state, head repo, sha, title)
        self.perms = {"alice": "write", "boss": "admin", "eve": "read", "olga": "write"}
        self.statuses = []
        self.users = {"code-alice": "alice", "code-eve": "eve"}
        self.branches = {"feature/x": "b" * 40}
        self.commits = {"c0ffee1": ("c0ffee1" + "0" * 33, "behind"), "f0f0f0f": ("f0f0f0f" + "0" * 33, "diverged")}

    def api(self, method, path, body=None):
        # ExaModels.jl, for its jobs: the same fake repository, with a main branch
        # the other packages' repositories, for their jobs: the same fake repository, with a main branch
        for other in (side.repo for side in app.SIDES.values()):
            if path.startswith(f"/repos/{other}/"):
                if path == f"/repos/{other}/commits/main":
                    return {"sha": "e" * 40}
                path = path.replace(f"/repos/{other}/", f"/repos/{REPO}/")
        if path.startswith(f"/repos/{REPO}/pulls/"):
            n = int(path.rsplit("/", 1)[1])
            if n not in self.pulls:
                raise urllib.error.HTTPError(path, 404, "", {}, None)
            state, head, sha, title = self.pulls[n]
            return {"state": state, "head": {"repo": {"full_name": head}, "sha": sha}, "title": title}
        if path.startswith(f"/repos/{REPO}/branches/"):
            name = urllib.parse.unquote(path.rsplit("/", 1)[1])
            if name not in self.branches:
                raise urllib.error.HTTPError(path, 404, "", {}, None)
            return {"commit": {"sha": self.branches[name]}}
        if path.startswith(f"/repos/{REPO}/compare/"):
            ref = path.split("/compare/")[1].split("...")[0]
            if ref not in self.commits:
                raise urllib.error.HTTPError(path, 404, "", {}, None)
            sha, status = self.commits[ref]
            return {"status": status, "base_commit": {"sha": sha}}
        if "/collaborators/" in path:
            return {"permission": self.perms.get(path.split("/")[-2], "none")}
        if "/members/" in path or "/public_members/" in path:
            # of the package's private organization alice is a member, and olga, who may write to MadNLP's repository, is not
            if path.rsplit("/", 1)[1] in getattr(self, "members", set()) or path == "/orgs/madsuite-org/members/alice":
                return {}
            raise urllib.error.HTTPError(path, 404, "", {}, None)
        if path.startswith(f"/repos/{REPO}/pulls?"):
            return getattr(self, "open", [])
        if path == f"/repos/{REPO}/commits/master":
            return {"sha": "9" * 40}
        if path.startswith(f"/repos/{REPO}/commits/"):
            ref = urllib.parse.unquote(path.rsplit("/commits/", 1)[1])
            if ref in self.branches:
                return {"sha": self.branches[ref]}
            if re.fullmatch(r"[0-9a-f]{40}", ref):
                return {"sha": ref}
            raise urllib.error.HTTPError(path, 404, "", {}, None)
        if "/statuses/" in path:
            self.statuses.append((path.rsplit("/", 1)[1], body["state"], body["target_url"]))
            return {}
        raise AssertionError(path)

    def user(self, code):
        return self.users.get(code)

    def login_of(self, token):
        if token not in {"tok-alice": 1, "tok-eve": 1, "tok-olga": 1}:
            raise urllib.error.HTTPError("/user", 401, "", {}, None)
        return token[4:]


class Base(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        env = {"QUEUE_REPO": REPO, "QUEUE_STATE": os.path.join(self.dir, "q.json"), "QUEUE_HOLD": "0.5",
               "QUEUE_BASE": "https://x/queue", "QUEUE_REPORTS": "https://x/benchmark"}
        for name, value in (("WEBHOOK_SECRET_FILE", "hooksecret"), ("RUNNER_TOKEN_HASH_FILE", hashlib.sha256(b"runtok").hexdigest()),
                            ("SESSION_KEY_FILE", "k" * 32)):
            path = os.path.join(self.dir, name)
            open(path, "w").write(value)
            env[name] = path
        self.cfg = app.Config(env)
        self.gh = FakeGitHub()
        self.gh.pulls = {7: ("open", REPO, "a" * 40, "Seven"), 8: ("open", "fork/r", "b" * 40, "Fork"), 9: ("closed", REPO, "c" * 40, "Shut")}
        self.q = app.Queue(self.cfg, self.gh)


class TestQueue(Base):
    def test_only_open_branch_pull_requests(self):
        self.assertIsNone(self.q.add_pr(7, "alice"))
        self.assertIn("branches", self.q.add_pr(8, "alice"))
        self.assertIn("not open", self.q.add_pr(9, "alice"))
        self.assertIn("no such", self.q.add_pr(99, "alice"))
        self.assertIn("already", self.q.add_pr(7, "alice"))

    def test_master_first_and_head_at_start(self):
        self.q.add_pr(7, "alice")
        self.q.add_master("d" * 40)
        self.q.add_master("e" * 40)       # the newest master replaces the waiting one
        self.assertEqual(len(self.q.jobs("waiting")), 2)
        job = self.q.take()
        self.assertEqual((job["kind"], job["sha"]), ("master", "e" * 40))
        self.assertIs(self.q.take(), job)  # one at a time: the running job again
        self.assertTrue(self.q.report(job["id"], "finished"))
        self.gh.pulls[7] = ("open", REPO, "f" * 40, "Seven")   # pushed while it waited
        job = self.q.take()
        self.assertEqual((job["pr"], job["sha"]), (7, "f" * 40))
        self.assertEqual(self.gh.statuses[-1], ("f" * 40, "pending", "https://x/benchmark/pr-7-ffffffff/"))

    def test_skips_a_pull_request_closed_while_waiting(self):
        self.q.add_pr(7, "alice")
        self.gh.pulls[7] = ("closed", REPO, "a" * 40, "Seven")
        self.assertIsNone(self.q.take())
        self.assertEqual(self.q.jobs("skipped")[0]["pr"], 7)

    def test_cancel(self):
        self.q.add_pr(7, "alice")
        job = self.q.jobs("waiting")[0]
        self.assertFalse(self.q.cancel(job["id"], "eve"))
        self.assertTrue(self.q.cancel(job["id"], "boss"))
        self.assertEqual(job["state"], "cancelled")
        self.assertEqual(job["cancelled_by"], "boss")
        self.q.add_master("d" * 40)
        running = self.q.take()
        self.assertTrue(self.q.cancel(running["id"], "boss"))
        self.assertEqual(running["state"], "running")   # the runner stops it
        self.assertTrue(running["cancel"])

    def test_update(self):
        self.q.add_master("d" * 40)
        self.q.add_pr(7, "alice")
        waiting = self.q.jobs("waiting")[1]
        self.assertIsNone(self.q.update(7, "alice", keep=False))      # waiting: only the choice changes
        self.assertEqual((len(self.q.jobs("waiting")), waiting["keep"]), (2, False))
        self.q.take()                                                 # master runs
        self.q.report(self.q.jobs("running")[0]["id"], "finished")
        running = self.q.take()
        self.assertEqual(running["pr"], 7)
        self.q.add_master("e" * 40)
        self.gh.pulls[7] = ("open", REPO, "f" * 40, "Seven")
        self.assertIsNone(self.q.update(7, "alice", keep=True))       # running: stopped, and the update goes first
        self.assertTrue(running["cancel"])
        self.q.report(running["id"], "cancelled")
        nxt = self.q.take()
        self.assertEqual((nxt["pr"], nxt["sha"], nxt["keep"]), (7, "f" * 40, True))
        self.assertIn("not open", self.q.update(9, "alice", keep=True))

    def test_recent_shows_a_pull_request_once(self):
        self.q.add_pr(7, "alice")
        first = self.q.take(); self.q.report(first["id"], "failed")
        self.q.add_pr(7, "alice")
        second = self.q.take(); self.q.report(second["id"], "finished")
        self.assertEqual([j["id"] for j in app.recent(self.q)], [second["id"]])
        self.q.add_pr(7, "alice")           # queued again: not in recent at all
        self.assertEqual(app.recent(self.q), [])

    def test_branches_and_commits(self):
        job, problem = self.q.add_ref("feature/x", "alice")
        self.assertIsNone(problem)
        self.assertEqual((job["kind"], job["sha"], app.folder(job)), ("branch", None, "run-feature-x"))
        self.assertIsNotNone(self.q.add_ref("feature/x", "alice")[1])        # already queued
        job2, problem = self.q.add_ref("c0ffee1", "alice")
        self.assertEqual((job2["kind"], job2["sha"][:7], app.folder(job2)), ("commit", "c0ffee1", "run-c0ffee10"))
        self.assertIn("master's history", self.q.add_ref("f0f0f0f", "alice")[1])   # e.g. from a fork
        for bad in ("no-such-branch", "../x", "a b", ""):
            self.assertIsNotNone(self.q.add_ref(bad, "alice")[1], bad)
        self.gh.branches["feature/x"] = "e" * 40                                # pushed while waiting
        started = self.q.take()
        self.assertEqual((started["kind"], started["sha"]), ("branch", "e" * 40))

    def test_settings(self):
        bad = [{"config": "a;b"}, {"devices": "gpu"}, {"harness": "../x"}, {"harness": "-x"}, {"options": "tol='1'"},
               {"options": "tol=1,tol=2"}, {"options": "tol"}, {"options": "x" * 1001}]
        for b in bad:
            self.assertIsNotNone(app.settings_problem(self.cfg, {**app.DEFAULTS, **b}), b)
        self.assertIsNone(app.settings_problem(self.cfg, {**app.DEFAULTS, "options": "tol=1e-6,max_iter=5", "harness": "exp/x", "devices": "cpu"}))
        # with the harness's list: configuration names checked; option names are the harness's to check
        path = os.path.join(self.dir, "configs.toml")
        open(path, "w").write('[configurations.cpu]\nnames = ["default", "ipopt"]\n[options]\nmadnlp = ["tol"]\n[options.linear_solver]\nMumpsSolver = ["mumps_pivtol"]\n')
        self.cfg.harness_configs = path
        self.assertIsNone(app.settings_problem(self.cfg, {**app.DEFAULTS, "config": "ipopt", "options": "tol=1e-6,mumps_pivtol=0.1"}))
        self.assertIn("no configuration", app.settings_problem(self.cfg, {**app.DEFAULTS, "config": "nope"}))
        self.assertIsNone(app.settings_problem(self.cfg, {**app.DEFAULTS, "options": "linear_solver=X"}))
        self.assertIsNone(app.settings_problem(self.cfg, {**app.DEFAULTS, "options": "linear_solver=X", "harness": "exp"}))
        # the copy follows the harness's main, and stays as it is when that cannot be read or is not a list
        main = os.path.join(self.dir, "main.toml")
        open(main, "w").write('[configurations.cpu]\nnames = ["default", "ipopt", "added"]\n')
        self.cfg.harness_url = "file://" + main
        self.assertIsNone(app.settings_problem(self.cfg, {**app.DEFAULTS, "config": "added"}))
        self.assertIn("added", open(path).read())
        for broken in ("not toml [", "x = 1\n", None):
            os.remove(main) if broken is None else open(main, "w").write(broken)
            app.HARNESS_ASKED.clear()
            self.assertEqual(app.known_configs(self.cfg), {"default", "ipopt", "added"}, broken)

    def test_jobs_with_settings_get_reports_of_their_own(self):
        self.q.add_pr(7, "alice")
        self.assertIsNone(self.q.add_pr(7, "alice", settings={"options": "tol=1e-6"}))   # another job, not a duplicate
        plain, custom = self.q.jobs("waiting")
        self.assertEqual(app.folder({**plain, "sha": "a" * 40}), "pr-7-aaaaaaaa")      # per commit
        f = app.folder({**custom, "sha": "a" * 40})
        self.assertTrue(re.fullmatch(r"run-custom-[0-9a-f]{6}-pr7", f), f)
        job, problem = self.q.add_ref("feature/x", "alice", settings={"harness": "shifted-cholmod-experiment", "devices": "cpu"})
        self.assertTrue(re.fullmatch(r"run-shifted-cholmod-[0-9a-f]{6}-feature-x", app.folder(job)), app.folder(job))
        self.assertEqual(app.name(self.cfg, job), "harness shifted-cholmod-experiment, CPU only on feature/x")
        # the devices alone keep a run in its standard report
        self.assertIsNone(self.q.add_pr(7, "alice", settings={"devices": "cpu"}))
        cpu = [j for j in self.q.jobs("waiting") if j.get("pr") == 7 and j.get("devices") == "cpu"][0]
        self.assertEqual(app.folder({**cpu, "sha": "a" * 40}), "pr-7-aaaaaaaa")
        self.assertFalse(self.q.add_master_now("alice", keep=False)["keep"])     # starting over is kept as asked
        self.q.cancel(self.q.jobs("waiting")[-1]["id"], "alice")
        mc = self.q.add_master_now("alice", {"devices": "cuda"})
        self.assertEqual((mc["kind"], mc["devices"]), ("master", "cuda"))
        m = self.q.add_master_now("alice", {"config": "ipopt", "devices": "cpu"})
        self.assertEqual((m["kind"], app.folder(m)[:4]), ("commit", "run-"))    # never taken for master's results
        with self.assertRaises(ValueError):
            self.q.add_master_now("alice", {"config": "a;b"})

    def test_machines_have_lanes(self):
        self.cfg.nodes = [{"name": "005", "remote": "local", "live": "/l"}, {"name": "001", "remote": "local", "live": "/l"}]
        self.gh.pulls[8] = ("open", REPO, "b" * 40, "Eight")
        self.q.add_pr(7, "alice"); self.q.place(self.q.jobs("waiting")[-1], "001")
        self.q.add_pr(8, "alice")
        a = self.q.take("005")
        self.assertEqual((a["pr"], a["node"]), (8, "005"))          # 7 waits for 001
        b = self.q.take("001")
        self.assertEqual((b["pr"], b["node"]), (7, "001"))
        self.assertIs(self.q.take("005"), a)                        # each machine's own running job
        # a job never starts while another writes the same report folder
        self.q.add_pr(8, "alice", settings={"devices": "cpu"})
        self.q.report(b["id"], "finished")
        self.assertIsNone(self.q.take("001"))
        self.q.report(a["id"], "finished")
        self.assertEqual(self.q.take("001")["pr"], 8)

    def test_drain(self):
        self.cfg.drain = os.path.join(self.dir, "drain")
        self.q.add_pr(7, "alice")
        open(self.cfg.drain, "w").close()
        self.assertIsNone(self.q.take())            # draining: nothing new starts
        os.remove(self.cfg.drain)
        job = self.q.take()
        self.assertEqual(job["pr"], 7)
        open(self.cfg.drain, "w").close()
        self.assertIs(self.q.take(), job)           # a running job carries on

    def test_state_survives_a_restart(self):
        self.q.add_pr(7, "alice")
        again = app.Queue(self.cfg, self.gh)
        self.assertEqual(again.jobs("waiting")[0]["pr"], 7)

    def test_session_expires(self):
        self.assertEqual(app.session(self.cfg, app.new_session(self.cfg, "alice")), "alice")
        self.assertIsNone(app.session(self.cfg, app.new_session(self.cfg, "alice", days=-1)))

    def test_app_token_is_signed_with_the_key(self):
        import base64, subprocess
        key, pub = os.path.join(self.dir, "key.pem"), os.path.join(self.dir, "pub.pem")
        subprocess.run(["openssl", "genrsa", "-out", key, "2048"], check=True, capture_output=True)
        subprocess.run(["openssl", "rsa", "-in", key, "-pubout", "-out", pub], check=True, capture_output=True)
        self.cfg.app_id, self.cfg.app_key = "123", key
        head, claims, sig = app.GitHub(self.cfg).jwt().split(".")
        pad = lambda s: base64.urlsafe_b64decode(s + "=" * (-len(s) % 4))
        self.assertEqual(json.loads(pad(claims))["iss"], "123")
        sigfile = os.path.join(self.dir, "sig")
        open(sigfile, "wb").write(pad(sig))
        check = subprocess.run(["openssl", "dgst", "-sha256", "-verify", pub, "-signature", sigfile], input=f"{head}.{claims}".encode(), capture_output=True)
        self.assertEqual(check.returncode, 0, check.stdout)

    def test_command(self):
        yes = ["@MadSuiteBenchmarkBot benchmark", "Looks good.\n@madsuitebenchmarkbot   benchmark\n", "@madsuite-benchmark benchmark",
               "@MadSuiteBenchmarkBot[bot] benchmark"]
        no = ["@MadSuiteBenchmarkBot benchmark please", "please @MadSuiteBenchmarkBot benchmark", "@someoneelse benchmark", "", None]
        for body in yes:
            self.assertTrue(app.command(self.cfg, body), body)
        for body in no:
            self.assertFalse(app.command(self.cfg, body), body)


class TestGitHubCall(unittest.TestCase):
    def test_json_bodies_say_so(self):
        seen = {}
        class H(http.server.BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass
            def do_POST(self):
                seen["type"] = self.headers.get("Content-Type")
                seen["body"] = self.rfile.read(int(self.headers["Content-Length"]))
                self.send_response(200); self.send_header("Content-Length", "2"); self.end_headers(); self.wfile.write(b"{}")
        server = ThreadingHTTPServer(("127.0.0.1", 0), H)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        try:
            gh = app.GitHub(app.Config({}))
            gh.call("POST", "", {"code": "x"}, url=f"http://127.0.0.1:{server.server_address[1]}/")
            self.assertEqual((seen["type"], json.loads(seen["body"])), ("application/json", {"code": "x"}))
        finally:
            server.shutdown()


class TestDispatcher(Base):
    def setUp(self):
        super().setUp()
        import stat
        self.log = os.path.join(self.dir, "log")
        def script(name, body):
            path = os.path.join(self.dir, name)
            open(path, "w").write("#!/bin/bash\n" + body)
            os.chmod(path, os.stat(path).st_mode | stat.S_IEXEC)
            return path
        self.cfg.remote, self.cfg.live = "local", "/live"
        self.cfg.remote_start = [script("start", f'echo "start $@" >> {self.log}; read -t 1 x; [ $? -gt 128 ] && echo stdin-open >> {self.log}; sleep "${{SLEEP:-0}}"; exit "${{RC:-0}}"\n')]
        self.cfg.remote_stop = [script("stop", f'echo "stop $@" >> {self.log}; pkill -f "{self.dir}/start" || true\n')]
        self.d = app.Dispatcher(self.cfg, self.q)

    def test_runs_a_job(self):
        self.q.add_pr(7, "alice", keep=False)
        self.assertEqual(self.d.run(self.q.take()), "finished")
        lines = open(self.log).read().splitlines()
        self.assertEqual(lines, [f"start benchjob-1 /live/pr-7-aaaaaaaa {'a' * 40} pr 7 fresh", "stdin-open"])
        self.assertEqual(self.q.jobs("finished")[0]["pr"], 7)

    def test_a_refusal_becomes_the_note(self):
        os.environ["RC"] = "2"
        try:
            self.q.add_pr(7, "alice")
            job = self.q.take()
            self.cfg.remote_start = ["sh", "-c", 'echo "benchjob-run: unknown configuration shifted" >&2; exit 2', "x"]
            self.assertEqual(self.d.run(job), "failed")
        finally:
            del os.environ["RC"]
        self.assertIn("exit 2: benchjob-run: unknown configuration shifted", job["note"])

    def test_failure_and_cancel(self):
        os.environ["RC"] = "3"
        try:
            self.q.add_master("d" * 40)
            self.assertEqual(self.d.run(self.q.take()), "failed")
        finally:
            del os.environ["RC"]
        os.environ["SLEEP"] = "30"
        try:
            self.q.add_master("e" * 40)
            job = self.q.take()
            threading.Timer(0.5, lambda: self.q.cancel(job["id"], "boss")).start()
            t = time.time()
            self.assertEqual(self.d.run(job), "cancelled")
            self.assertLess(time.time() - t, 15)
        finally:
            del os.environ["SLEEP"]
        self.assertIn("stop benchjob-2", open(self.log).read())

    def test_an_interrupted_job_resumes(self):
        os.environ["SLEEP"] = "30"
        try:
            self.q.add_pr(7, "alice", keep=False)
            job = self.q.take()
            t = threading.Thread(target=lambda: setattr(self, "state", self.d.run(job)))
            t.start()
            deadline = time.time() + 10
            while time.time() < deadline and "start benchjob" not in (open(self.log).read() if os.path.exists(self.log) else ""):
                time.sleep(0.1)
            subprocess.run(["pkill", "-TERM", "-f", f"{self.dir}/start"])     # as when the app's service stops
            t.join(10)
        finally:
            del os.environ["SLEEP"]
        self.assertEqual(self.state, "interrupted")
        self.assertEqual(job["state"], "running")
        self.assertIs(self.q.take(), job)
        self.assertEqual(self.d.run(job), "finished")
        starts = [l for l in open(self.log).read().splitlines() if l.startswith("start")]
        self.assertEqual([l.rsplit(" ", 1)[1] for l in starts], ["fresh", "keep"])   # fresh the first time only

    def test_a_job_with_settings_runs_as_its_branch(self):
        self.q.add_pr(7, "alice", settings={"options": "tol=1e-6", "devices": "cpu"})
        job = self.q.take()
        self.d.run(job)
        start = [l for l in open(self.log).read().splitlines() if l.startswith("start")][0]
        self.assertEqual(start, f"start benchjob-{job['id']} /live/{app.folder(job)} {'a' * 40} branch  keep default tol=1e-6  cpu")
        self.assertTrue(app.folder(job).startswith("run-custom-"))

    def test_busy_machine_is_not_a_failure(self):
        os.environ["RC"] = "75"
        try:
            self.q.add_pr(7, "alice")
            job = self.q.take()
            self.assertEqual(self.d.run(job), "busy")
        finally:
            del os.environ["RC"]
        self.assertEqual(job["state"], "running")
        self.assertEqual(self.d.run(self.q.take()), "finished")

    def test_jobs_outlive_the_app_with_a_wait_command(self):
        state = os.path.join(self.dir, "machine")
        os.makedirs(state)
        def script(name, body):
            path = os.path.join(self.dir, name)
            open(path, "w").write("#!/bin/bash\n" + body)
            os.chmod(path, 0o755)
            return [path]
        # start returns at once; the job "runs" until a file says it ended; wait blocks until then
        self.cfg.remote_start = script("start2", f'echo "start $@" >> {self.log}; touch {state}/$1.running\n')
        self.cfg.remote_wait = script("wait2", f'while [ ! -e {state}/$1.done ]; do sleep 0.2; done; exit $(cat {state}/$1.done)\n')
        self.q.add_pr(7, "alice")
        job = self.q.take()
        t = threading.Thread(target=lambda: setattr(self, "state", self.d.run(job)))
        t.start()
        deadline = time.time() + 10
        while time.time() < deadline and not os.path.exists(f"{state}/benchjob-{job['id']}.running"):
            time.sleep(0.1)
        time.sleep(0.5)
        subprocess.run(["pkill", "-TERM", "-f", f"{self.dir}/wait2"])        # the app goes away; the job does not
        t.join(10)
        self.assertEqual(self.state, "interrupted")
        self.assertTrue(job["started_on_machine"])
        open(f"{state}/benchjob-{job['id']}.done", "w").write("0")
        self.assertEqual(self.d.run(self.q.take()), "finished")              # waited on again, not started again
        self.assertEqual(sum(l.startswith("start") for l in open(self.log).read().splitlines()), 1)

    def remote(self, name="005"):
        # a machine reached over ssh, with the commands run here: an exit of 255 is then ssh's
        self.d.node = {"name": name, "remote": "fake", "live": "/live"}
        self.d.command = lambda words: words

    def test_an_unreachable_machine_keeps_its_jobs_waiting(self):
        self.remote()
        os.environ["RC"] = "255"
        start = self.cfg.remote_start
        self.cfg.remote_start = ["sh", "-c", 'echo "ssh: connect to host 005 port 22: No route to host" >&2; exit 255', "x"]
        try:
            self.q.add_pr(7, "alice", keep=False)
            job = self.q.take("005")
            self.assertEqual(job["node"], "005")
            self.assertEqual(self.d.run(job), "unreachable")
        finally:
            del os.environ["RC"]
        self.assertEqual(job["state"], "waiting")
        self.assertIsNone(job["node"])                  # placed as it was: any machine
        self.assertNotIn("folder", job)
        self.assertTrue(self.q.down("005"))
        self.assertIsNone(self.q.down("001"))
        self.cfg.remote_start = start
        # once it answers, the job runs there, from the start, and the machine is up again
        self.assertEqual(self.d.run(self.q.take("005")), "finished")
        self.assertIsNone(self.q.down("005"))
        self.assertTrue(all(l.endswith("fresh") for l in open(self.log).read().splitlines() if l.startswith("start")))

    def test_a_job_lost_with_its_machine_carries_on(self):
        self.remote()
        state = os.path.join(self.dir, "machine")
        os.makedirs(state)
        def script(name, body):
            path = os.path.join(self.dir, name)
            open(path, "w").write("#!/bin/bash\n" + body)
            os.chmod(path, 0o755)
            return [path]
        self.cfg.remote_start = script("start3", f'echo "start $@" >> {self.log}\n')
        # the first wait loses the connection; then the machine has restarted and knows nothing of the job
        self.cfg.remote_wait = script("wait3", f'n=$(cat {state}/n 2>/dev/null || echo 0); echo $((n+1)) > {state}/n\n'
                                      f'[ $n = 0 ] && {{ echo "Timeout, server not responding." >&2; exit 255; }}\n'
                                      f'[ $n = 1 ] && {{ echo "no status for $1" >&2; exit 1; }}\nexit 0\n')
        self.q.add_pr(7, "alice", keep=False)
        job = self.q.take("005")
        self.assertEqual(self.d.run(job), "unreachable")
        self.assertEqual(job["state"], "running")
        self.assertTrue(job["lost"])
        self.assertIn("not responding", self.q.down("005")["reason"])
        self.assertEqual(self.d.run(self.q.take("005")), "interrupted")      # back, but the job is gone there
        self.assertIsNone(self.q.down("005"))
        self.assertEqual(self.d.run(self.q.take("005")), "finished")         # started again, keeping its results
        starts = [l for l in open(self.log).read().splitlines() if l.startswith("start")]
        self.assertEqual([l.rsplit(" ", 1)[1] for l in starts], ["fresh", "keep"])
        self.assertNotIn("lost", job)

    def test_down_machines_on_the_dashboard_and_the_api(self):
        self.q.mark_down("005", "ssh: connect to host 005 port 22: No route to host")
        page = app.jobs_section(self.cfg, self.q, "alice")
        self.assertNotIn("could not be reached", page)     # no warning on the dashboard (Sungho); the API has it
        self.q.mark_up("005")
        self.assertNotIn("could not be reached", app.jobs_section(self.cfg, self.q, "alice"))

    def test_ssh_quotes_each_word(self):
        self.d.node["remote"] = "node"
        cmd = self.d.command(["sudo", "-n", "x", "a b", "$(rm -rf /)"])
        self.assertEqual(cmd[:-1], ["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=30", "-o", "ServerAliveInterval=60", "node"])
        import shlex
        self.assertEqual(shlex.split(cmd[-1]), ["sudo", "-n", "x", "a b", "$(rm -rf /)"])


class TestServer(Base):
    def setUp(self):
        super().setUp()
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), app.handler(self.cfg, self.q))
        self.server.daemon_threads = True
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.port = self.server.server_address[1]

    def tearDown(self):
        self.server.shutdown()

    def request(self, method, path, body=b"", headers=None):
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        c.request(method, path, body, headers or {})
        r = c.getresponse()
        data = r.read()
        c.close()
        return r.status, dict(r.getheaders()), data

    def hook(self, event, payload, secret=b"hooksecret"):
        body = json.dumps(payload).encode()
        sig = "sha256=" + hmac.new(secret, body, hashlib.sha256).hexdigest()
        return self.request("POST", "/queue/hook", body, {"X-GitHub-Event": event, "X-Hub-Signature-256": sig, "Content-Length": str(len(body))})

    def comment(self, login, body, number=7, repo=REPO):
        return {"action": "created", "repository": {"full_name": repo}, "issue": {"number": number, "pull_request": {}},
                "comment": {"body": body, "user": {"login": login}}}

    def test_hook_signature(self):
        self.assertEqual(self.hook("ping", {}, secret=b"wrong")[0], 401)
        self.assertEqual(self.hook("ping", {"repository": {"full_name": REPO}})[0], 204)

    def test_comment_queues_only_for_write_access(self):
        self.hook("issue_comment", self.comment("eve", "@MadSuiteBenchmarkBot benchmark"))
        self.assertEqual(self.q.jobs("waiting"), [])
        self.hook("issue_comment", self.comment("alice", "@MadSuiteBenchmarkBot benchmark", repo="other/r"))
        self.assertEqual(self.q.jobs("waiting"), [])
        self.hook("issue_comment", self.comment("alice", "@MadSuiteBenchmarkBot benchmark", number=8))
        self.assertEqual(self.q.jobs("waiting"), [])      # a fork
        self.hook("issue_comment", self.comment("alice", "@MadSuiteBenchmarkBot benchmark"))
        self.assertEqual(self.q.jobs("waiting"), [])      # no comment queues a run on the app's machine any more

    def test_push_to_master(self):
        self.hook("push", {"ref": "refs/heads/master", "after": "c" * 40, "repository": {"full_name": REPO}})
        self.assertEqual(self.q.jobs("waiting"), [])        # by default master runs only when queued by hand
        self.cfg.auto_master = True
        self.hook("push", {"ref": "refs/heads/master", "after": "d" * 40, "repository": {"full_name": REPO}})
        self.hook("push", {"ref": "refs/heads/other", "after": "e" * 40, "repository": {"full_name": REPO}})
        self.assertEqual(self.q.jobs("waiting"), [])        # nor a push to master

    def test_runner(self):
        auth = {"Authorization": "Bearer runtok"}
        self.assertEqual(self.request("GET", "/queue/runner/next", headers={"Authorization": "Bearer nope"})[0], 401)
        self.assertEqual(self.request("GET", "/queue/runner/next", headers=auth)[0], 204)   # held, then nothing
        # a job queued while the runner waits is handed over at once
        threading.Timer(0.2, lambda: self.q.add_master("d" * 40)).start()
        t = time.time()
        code, _, data = self.request("GET", "/queue/runner/next", headers={**auth})
        self.assertEqual(code, 200)
        self.assertLess(time.time() - t, 0.45)
        job = json.loads(data)
        self.assertEqual((job["kind"], job["folder"]), ("master", "master-dddddddd"))
        self.assertEqual(json.loads(self.request("GET", f"/queue/runner/cancel?id={job['id']}", headers=auth)[2]), {"cancel": False})
        self.q.cancel(job["id"], "boss")
        self.assertEqual(json.loads(self.request("GET", f"/queue/runner/cancel?id={job['id']}", headers=auth)[2]), {"cancel": True})
        body = json.dumps({"id": job["id"], "state": "cancelled"}).encode()
        self.assertEqual(self.request("POST", "/queue/runner/status", body, {**auth, "Content-Length": str(len(body))})[0], 204)
        self.assertEqual(self.q.jobs("cancelled")[0]["id"], job["id"])
        self.assertEqual(self.gh.statuses[-1][1], "error")

    def test_web_add_needs_session_csrf_and_write_access(self):
        def post(path, login, fields):
            cookie = f"s={app.new_session(self.cfg, login)}" if login else ""
            body = "&".join(f"{k}={v}" for k, v in fields.items()).encode()
            return self.request("POST", path, body, {"Cookie": cookie, "Content-Length": str(len(body)), "Content-Type": "application/x-www-form-urlencoded"})
        self.assertEqual(post("/queue/add", None, {"pr": "7"})[0], 403)
        self.assertEqual(post("/queue/add", "alice", {"pr": "7", "csrf": "bad"})[0], 403)
        self.assertEqual(post("/queue/add", "eve", {"pr": "7", "csrf": app.sign(self.cfg, "csrf|eve")})[0], 403)
        self.assertEqual(post("/queue/add", "alice", {"pr": "7", "csrf": app.sign(self.cfg, "csrf|alice")})[0], 303)
        self.assertEqual([j["pr"] for j in self.q.jobs("waiting")], [7])
        # a forged session is no session
        real = app.new_session(self.cfg, "alice")
        forged = real[:-1] + ("1" if real[-1] == "0" else "0")   # always a different signature
        self.assertIsNone(app.session(self.cfg, forged))

    def get(self, path, login=None):
        headers = {"Cookie": f"s={app.new_session(self.cfg, login)}"} if login else {}
        code, _, data = self.request("GET", path, headers=headers)
        return code, data.decode()

    def test_only_members_see_the_app(self):
        self.gh.pulls[7] = ("open", REPO, "a" * 40, "<script>x</script>")
        self.q.add_pr(7, "alice")
        for path in ("/queue/", "/queue/new", "/queue/job/1"):
            code, page = self.get(path)
            self.assertEqual(code, 200)
            self.assertIn("Sign in with GitHub", page)
            self.assertNotIn("script&gt;x", page)        # nothing of the queue before signing in
            self.assertEqual(self.get(path, "eve")[0], 403)
        code, page = self.get("/queue/", "alice")
        self.assertIn("&lt;script&gt;", page)
        self.assertNotIn("<script>x", page)
        self.assertNotIn("New job", page)                   # jobs start through the API
        self.assertIn("<h2>Current jobs</h2>", page)
        self.assertNotIn("How to start a job", page)          # on the help page (Sungho)
        code, page = self.get("/queue/job/1", "alice")
        self.assertIn("Update, start over", page)
        self.assertEqual(self.get("/queue/job/99", "alice")[0], 404)

    def test_new_job(self):
        self.gh.open = [{"number": 7, "title": "Seven", "head": {"ref": "b7", "repo": {"full_name": REPO}}},
                        {"number": 8, "title": "Fork", "head": {"ref": "b8", "repo": {"full_name": "fork/r"}}}]
        page = self.get("/queue/new", "alice")[1]
        self.assertIn("#7 Seven (b7)", page)
        self.assertNotIn("Fork", page)
        def post(fields):
            fields = {"csrf": app.sign(self.cfg, "csrf|alice"), **fields}
            body = "&".join(f"{k}={v}" for k, v in fields.items()).encode()
            return self.request("POST", "/queue/new", body, {"Cookie": f"s={app.new_session(self.cfg, 'alice')}", "Content-Length": str(len(body))})
        self.assertEqual(post({"what": "7", "keep": "0"})[0], 303)
        self.assertEqual(post({"what": "master"})[0], 303)
        self.assertEqual(post({"what": "8"})[0], 400)
        jobs = self.q.jobs("waiting")
        self.assertEqual([(j["kind"], j.get("pr"), j["keep"] if j["kind"] == "pr" else None, j["by"]) for j in jobs],
                         [("pr", 7, False, "alice"), ("master", None, None, "alice")])
        self.assertEqual(jobs[1]["sha"], "9" * 40)

    def call_api(self, method, path, data=None, token=None, kind="application/json"):
        body = b"" if data is None else json.dumps(data).encode()
        headers = {"Content-Length": str(len(body)), "Content-Type": kind}
        if token:
            headers["Authorization"] = "Bearer " + token
        code, _, out = self.request(method, path, body, headers)
        return code, json.loads(out)

    def test_api(self):
        self.assertEqual(self.call_api("GET", "/queue/api/jobs")[0], 401)
        self.assertEqual(self.call_api("GET", "/queue/api/jobs", token="forged")[0], 401)
        self.assertEqual(self.call_api("GET", "/queue/api/me", token="tok-eve")[1], {"login": "eve", "permission": "read", "can_run": False})
        # a member of the organization may use it too (Sungho)
        self.gh.members = {"eve"}; self.q.perms.clear()
        self.assertEqual(self.call_api("GET", "/queue/api/me", token="tok-eve")[1], {"login": "eve", "permission": "member", "can_run": True})
        self.gh.members = set(); self.q.perms.clear()
        self.assertEqual(self.call_api("GET", "/queue/api/jobs", token="tok-eve")[0], 403)
        self.assertEqual(self.call_api("POST", "/queue/api/jobs", {"pr": 7}, token="tok-alice", kind="text/plain")[0], 415)
        # jobs run where their creator starts nodes: the app runs none itself (Sungho)
        self.cfg.uploads = os.path.join(self.dir, "up"); os.makedirs(self.cfg.uploads)
        code, out = self.call_api("POST", "/queue/api/jobs", {"pr": 7, "keep": False}, token="tok-alice")
        self.assertEqual(code, 400); self.assertIn("external", out["error"])
        self.assertEqual(self.call_api("POST", "/queue/api/jobs", {"master": True}, token="tok-alice")[0], 400)
        self.assertIn("Unknown fields: harnes", self.call_api("POST", "/queue/api/jobs", {"external": True, "pr": 7, "harnes": "x"}, token="tok-alice")[1]["error"])
        code, job = self.call_api("POST", "/queue/api/jobs", {"external": True, "pr": 7}, token="tok-alice")
        self.assertEqual((code, job["pr"], job["state"], job["by"]), (201, 7, "running", "alice"))
        self.assertEqual(self.call_api("GET", f"/queue/api/jobs/{job['id']}", token="tok-alice")[1]["title"], "Seven")
        self.assertEqual(self.call_api("GET", "/queue/api/jobs/99", token="tok-alice")[0], 404)
        self.assertEqual(self.call_api("POST", f"/queue/api/jobs/{job['id']}/cancel", {}, token="tok-alice")[1]["state"], "cancelled")
        self.assertEqual(self.call_api("GET", "/queue/api/nothing", token="tok-alice")[0], 404)
        # the session of the app works too
        headers = {"Cookie": f"s={app.new_session(self.cfg, 'alice')}"}
        code, _, out = self.request("GET", "/queue/api/me", headers=headers)
        self.assertEqual(json.loads(out)["login"], "alice")

    def make_tar(self, files, links=()):
        import io, tarfile
        buf = io.BytesIO()
        with tarfile.open(fileobj=buf, mode="w:gz") as tar:
            for name, data in files.items():
                info = tarfile.TarInfo(name); data = data.encode(); info.size = len(data)
                tar.addfile(info, io.BytesIO(data))
            for name, target in links:
                info = tarfile.TarInfo(name); info.type = tarfile.SYMTYPE; info.linkname = target
                tar.addfile(info)
        return buf.getvalue()

    def post_upload(self, body, name, token="tok-alice"):
        code, _, out = self.request("POST", f"/queue/api/results?name={name}", body,
                                    {"Authorization": "Bearer " + token, "Content-Length": str(len(body)), "Content-Type": "application/gzip"})
        return code, json.loads(out)

    def test_upload(self):
        self.cfg.uploads = os.path.join(self.dir, "live"); os.makedirs(self.cfg.uploads)
        good = {"Some_CPU/acopf_default.csv": "case,status\nx,1\n",
                "Some_CPU/acopf_default.csv.meta.toml": f'device = "cpu"\nmadnlp_commit = "{"a" * 40}"\n',
                "Some_CPU/logs/acopf/x__default.txt": "log", "Some_CPU/summary.md": "ok"}
        self.assertEqual(self.post_upload(self.make_tar(good), "try-1", token="tok-eve")[0], 403)
        code, out = self.post_upload(self.make_tar(good), "try-1")
        self.assertEqual((code, out["folder"]), (201, "run-up-try-1"), out)
        folder = os.path.join(self.cfg.uploads, "run-up-try-1")
        doc = json.load(open(os.path.join(folder, "run.json")))
        self.assertEqual((doc["commit"], doc["uploaded_by"], doc["state"]), ("a" * 40, "alice", "finished"))
        self.assertTrue(os.path.exists(os.path.join(folder, "Some_CPU", "logs", "acopf", "x__default.txt")))
        inode = os.stat(folder).st_ino
        good2 = {**good, "Some_CPU/acopf_default.csv": "case,status\nx,1\ny,1\n"}
        self.assertEqual(self.post_upload(self.make_tar(good2), "try-1&state=running")[0], 201)
        self.assertEqual(os.stat(folder).st_ino, inode)      # the same folder, which the builder watches
        self.assertIn("y,1", open(os.path.join(folder, "Some_CPU", "acopf_default.csv")).read())
        self.assertEqual(json.load(open(os.path.join(folder, "run.json")))["state"], "running")
        self.assertEqual(self.post_upload(self.make_tar(good), "try-1&state=bogus")[0], 400)
        self.assertEqual([f for f in os.listdir(self.cfg.uploads) if f.startswith(".")], [])          # nothing left behind
        for bad, why in ((self.make_tar({**good, "../x.csv": "a"}), "Not allowed"), (self.make_tar({**good, "run.sh": "rm -rf /"}), "Not allowed"),
                         (self.make_tar(good, links=[("Some_CPU/l.txt", "/etc/passwd")]), "Not allowed"),
                         (self.make_tar({"Some_CPU/acopf_default.csv": "case,status\n"}), "No result files"), (b"not a tar", "not a .tar.gz")):
            code, out = self.post_upload(bad, "try-2")
            self.assertEqual(code, 400); self.assertIn(why, out["error"])
        self.assertFalse(os.path.exists(os.path.join(self.cfg.uploads, "run-up-try-2")))
        self.assertIn("lowercase", self.post_upload(self.make_tar(good), "Bad_Name")[1]["error"])
        self.gh.perms["carol"] = "write"
        self.gh_tokens = None
        self.cfg.upload_limit = 10
        self.assertEqual(self.post_upload(self.make_tar(good), "try-3")[0], 413)

    def test_a_private_package_is_for_members_alone(self):
        """Write access to MadNLP's repository opens nothing of it: no page, no file, no list, no action."""
        self.cfg.uploads = os.path.join(self.dir, "up"); os.makedirs(self.cfg.uploads)
        new = lambda project, who: self.call_api("POST", "/queue/api/jobs", {"project": project, "external": True, "master": True, "note": "hush" if who == "alice" else "mine"}, token="tok-" + who)
        code, job = new("madfuse", "alice"); self.assertEqual(code, 201, job)
        self.assertEqual(new("madfuse", "olga")[0], 400)
        code, open_ = new("examodels", "olga"); self.assertEqual(code, 201, open_)
        i, folder = job["id"], app.folder(next(j for j in self.q.data["jobs"] if j["id"] == job["id"]))
        body = self.make_tar({"G/cops_madfuse_condensed.csv": "case,status,iters\nx,1,2\n", "G/cops_madfuse_condensed.csv.meta.toml": 'device = "cuda"\n'})
        self.assertEqual(self.request("POST", f"/queue/api/jobs/{i}/files?node=a&state=running&host=h", body, {"Authorization": "Bearer " + job["token"], "Content-Length": str(len(body))})[0], 200)
        code, rep = self.call_api("POST", "/queue/api/reports", {"project": "madfuse", "title": "hush", "runs": [{"job": i, "config": "madfuse_condensed", "label": "a"}]}, token="tok-alice")
        self.assertEqual(code, 201, rep)
        for page in ("/madfuse/", f"/madfuse/{folder}/", f"/madfuse/{folder}/cops.html", f"/madfuse/{folder}/workers.html", f"/madfuse/{folder}/data/G/cops_madfuse_condensed.csv", f"/madfuse/report-{rep['id']}/"):
            self.assertEqual(self.get(page, "alice")[0], 200, page)
            code, text = self.get(page, "olga"); self.assertEqual(code, 403, page); self.assertIn("for members of madsuite-org", text); self.assertNotIn("hush", text)
        self.assertEqual((self.get(f"/queue/job/{i}", "alice")[0], self.get(f"/queue/job/{i}", "olga")[0]), (303, 404))
        api = lambda method, path, who, data=None: self.call_api(method, "/queue/api/" + path, data, token="tok-" + who)
        for path, key in (("jobs", "jobs"), ("jobs?project=madfuse", "jobs"), ("reports", "reports"), ("packages", "packages")):
            mine, theirs = json.dumps(api("GET", path, "alice")[1]), json.dumps(api("GET", path, "olga")[1])
            self.assertIn("madfuse", mine, path); self.assertNotIn("madfuse", theirs, path); self.assertNotIn("hush", theirs, path)
        self.assertIn("examodels", json.dumps(api("GET", "jobs", "olga")[1]))
        for method, path, data in (("GET", f"jobs/{i}", None), ("GET", f"reports/{rep['id']}", None), ("PATCH", f"reports/{rep['id']}", {"title": "x"}), ("DELETE", f"reports/{rep['id']}", None),
                                   ("POST", f"jobs/{i}/label", {"label": "x"}), ("POST", f"jobs/{i}/note", {"note": "x"}), ("POST", f"jobs/{i}/token", {}), ("POST", f"jobs/{i}/cancel", {}), ("POST", "docs/madfuse/token", {})):
            code, out = api(method, path, "olga", data); self.assertEqual(code, 404, path); self.assertNotIn("hush", json.dumps(out))
        self.assertEqual(api("GET", f"jobs/{i}", "alice")[0], 200)
        # GitHub not answering lets nobody in
        self.q.perms.clear(); was = self.gh.api
        def down(method, path, body=None):
            if "/orgs/madsuite-org/" in path:
                raise urllib.error.HTTPError(path, 502, "", {}, None)
            return was(method, path, body)
        self.gh.api = down; self.addCleanup(setattr, self.gh, "api", was)
        self.assertEqual(self.get("/madfuse/", "alice")[0], 403)

    def test_documentation_of_a_package(self):
        """Uploaded by a workflow with a token of its own, read by members alone, replaced as a whole."""
        side = app.SIDES["madfuse"]; self.addCleanup(setattr, side, "host", side.host); side.host = ""     # as for a package without a site of its own
        self.cfg.uploads = os.path.join(self.dir, "up"); os.makedirs(self.cfg.uploads)
        def send(body, token):
            code, _, out = self.request("POST", "/queue/api/docs/madfuse", body, {"Authorization": "Bearer " + token, "Content-Length": str(len(body))})
            return code, json.loads(out)
        site = {"./index.html": "<h1>Firstpage</h1>", "./usage/index.html": "use it", "./js/a.js": "let x", "./old.html": "old", "./.nojekyll": ""}
        self.assertEqual(self.get("/madfuse/docs/", "alice")[0], 404)                                  # none yet
        self.assertNotIn('href="docs/"', self.get("/madfuse/", "alice")[1])
        self.assertEqual(send(self.make_tar(site), "")[0], 401)
        self.assertEqual(send(self.make_tar(site), "tok-alice")[0], 401)                               # a GitHub token is not it
        self.assertEqual(self.call_api("POST", "/queue/api/docs/madfuse/token", {}, token="tok-eve")[0], 403)
        self.assertEqual(self.call_api("POST", "/queue/api/docs/other/token", {}, token="tok-alice")[0], 404)
        code, given = self.call_api("POST", "/queue/api/docs/madfuse/token", {}, token="tok-alice"); self.assertEqual(code, 201)
        self.assertNotIn(given["token"], open(self.cfg.state).read())
        code, out = send(self.make_tar(site), given["token"]); self.assertEqual(code, 201, out)
        self.assertTrue(out["url"].endswith("/madfuse/docs/"))
        for path, want in (("", "Firstpage"), ("index.html", "Firstpage"), ("usage/", "use it"), ("js/a.js", "let x")):
            code, page = self.get("/madfuse/docs/" + path, "alice"); self.assertEqual(code, 200, path); self.assertIn(want, page)
            for who in (None, "eve"):
                self.assertNotIn(want, self.get("/madfuse/docs/" + path, who)[1])
        self.assertEqual(self.get("/madfuse/docs/", "eve")[0], 403)
        self.assertEqual([self.get("/madfuse/" + p, "alice")[0] for p in ("docs", "docs/usage")], [303, 303])
        cookie = {"Cookie": f"s={app.new_session(self.cfg, 'alice')}"}
        self.assertIn("form-action 'none'", self.request("GET", "/madfuse/docs/", headers=cookie)[1]["Content-Security-Policy"])
        with open(os.path.join(self.cfg.uploads, "secret.html"), "w") as f:
            f.write("secret")
        for path in ("../secret.html", "%2e%2e/secret.html", "..%2fsecret.html", "nothing.html"):
            code, page = self.get("/madfuse/docs/" + path, "alice"); self.assertEqual(code, 404, path); self.assertNotIn("<h1>Firstpage", page); self.assertNotIn("secret", page.replace(path, ""))
        self.assertIn('href="docs/"', self.get("/madfuse/", "alice")[1])
        # what is refused leaves the pages as they were
        for bad, why in ((self.make_tar({"a.html": "a"}), "index.html"), (self.make_tar({**site, "x.sh": "a"}), "Not allowed"), (self.make_tar({**site, "../x.html": "a"}), "Not allowed"),
                         (self.make_tar(site, links=[("l.html", "/etc/passwd")]), "Not allowed"), (b"no tar", "not a .tar.gz")):
            code, out = send(bad, given["token"]); self.assertEqual(code, 400); self.assertIn(why, out["error"])
        self.assertIn("Firstpage", self.get("/madfuse/docs/", "alice")[1])
        site.pop("./old.html"); site["./index.html"] = "<h1>Second</h1>" + "x" * 3_000_000               # more than the first piece read
        self.assertEqual(send(self.make_tar(site), given["token"])[0], 201)
        self.assertIn("Second", self.get("/madfuse/docs/", "alice")[1]); self.assertEqual(self.get("/madfuse/docs/old.html", "alice")[0], 404)
        self.assertEqual([f for f in os.listdir(self.cfg.uploads) if f.startswith(".")], [])
        # the coverage report, beside it: the same token, and neither upload touches the other
        self.assertEqual(self.get("/madfuse/coverage/", "alice")[0], 404)
        body = self.make_tar({"index.html": "<h1>Covered</h1>", "src/a.hpp.gcov.html": "lines"}); auth = {"Authorization": "Bearer " + given["token"], "Content-Length": str(len(body))}
        self.assertEqual(self.request("POST", "/queue/api/docs/madfuse/coverage", body, {**auth, "Authorization": "Bearer no"})[0], 401)
        code, _, out = self.request("POST", "/queue/api/docs/madfuse/coverage", body, auth); self.assertEqual(code, 201, out)
        self.assertTrue(json.loads(out)["url"].endswith("/madfuse/coverage/"))
        self.assertEqual(self.get("/madfuse/coverage/src/a.hpp.gcov.html", "alice"), (200, "lines"))
        self.assertEqual([self.get("/madfuse/coverage/", who)[0] for who in ("eve", "olga")], [403, 403]); self.assertNotIn("Covered", self.get("/madfuse/coverage/")[1])
        self.assertIn("Second", self.get("/madfuse/docs/", "alice")[1])
        self.assertEqual(send(self.make_tar(site), given["token"])[0], 201); self.assertIn("Covered", self.get("/madfuse/coverage/", "alice")[1])
        self.assertEqual(self.request("POST", "/queue/api/docs/madfuse/other", body, auth)[0], 401)
        self.call_api("POST", "/queue/api/docs/madfuse/token", {}, token="tok-alice")
        self.assertEqual(send(self.make_tar(site), given["token"])[0], 401)                            # the one before has ended

    def test_a_package_has_a_site_of_its_own(self):
        """madfuse.madsuite.org: the introduction at /, the documentation at /docs/, for members, each to be opened by itself."""
        self.cfg.uploads = os.path.join(self.dir, "up"); os.makedirs(self.cfg.uploads)
        side = app.SIDES["madfuse"]; H = side.host
        token = self.call_api("POST", "/queue/api/docs/madfuse/token", {}, token="tok-alice")[1]["token"]
        for part, text in (("", "The docs"), ("/coverage", "Covered"), ("/site", "The intro")):
            body = self.make_tar({"index.html": text, "a.css": "x{}"})
            code, _, out = self.request("POST", "/queue/api/docs/madfuse" + part, body, {"Authorization": "Bearer " + token, "Content-Length": str(len(body))}); self.assertEqual(code, 201, out)
        self.assertEqual(json.loads(out)["url"], f"https://{H}/")
        def ask(path, cookie="", host=H, method="GET"):
            code, headers, out = self.request(method, path, headers={"Host": host, **({"Cookie": cookie} if cookie else {})})
            return code, headers.get("Location", ""), out.decode(), headers
        # who is not signed in there is sent to the benchmark site, which hands its sign-in over
        code, to, out, _ = ask("/docs/a.css"); self.assertEqual((code, to, out), (303, "https://x/queue/site?site=madfuse&to=%2Fdocs%2Fa.css", ""))
        there = to.removeprefix("https://x")
        s = lambda who: f"s={app.new_session(self.cfg, who)}"
        code, _, page, headers = ask(there, host="x"); self.assertIn("Sign in with GitHub", page); self.assertIn("for members of madsuite-org", page); self.assertIn("n=madfuse|/docs/a.css;", headers["Set-Cookie"])
        self.assertEqual([ask(there, s(who), "x")[0] for who in ("eve", "olga")], [403, 403])
        code, to, *_ = ask(there, s("alice"), "x"); self.assertEqual(code, 303); self.assertTrue(to.startswith(f"https://{H}/_signin?t="))
        code, back, _, headers = ask(to.removeprefix(f"https://{H}")); self.assertEqual((code, back), (303, "/docs/a.css"))
        mine = headers["Set-Cookie"].partition(";")[0]
        self.assertEqual([ask(p, mine)[2] for p in ("/", "/docs/dev/", "/docs/dev/a.css", "/a.css", "/coverage/", "/coverage/a.css")], ["The intro", "The docs", "x{}", "x{}", "Covered", "x{}"])
        self.assertEqual(ask("/coverage", mine)[:2], (303, "/coverage/")); self.assertEqual(ask("/coverage/")[0], 303); self.assertIn(f"script-src https://{H}/coverage/ ", ask("/coverage/", mine)[3]["Content-Security-Policy"])
        self.assertIn(f"script-src https://{H}/docs/ ", ask("/docs/dev/", mine)[3]["Content-Security-Policy"])
        self.assertEqual(ask("/docs", mine)[:2], (303, "/docs/")); self.assertEqual([ask(p, mine)[0] for p in ("/nothing", "/..%2fdocs-madfuse/index.html", "/coveragex/", "/madnlp/")], [404] * 4)
        # nothing of the app is on that host, and neither site's session is the other's; a ticket is for its host and use
        self.assertEqual([ask("/queue/api/jobs", mine, method=m)[0] for m in ("GET", "POST", "PATCH", "DELETE")], [404, 405, 405, 405])
        value = mine.partition("=")[2]
        self.assertEqual(ask("/", "r=" + s("alice")[2:])[0], 303); self.assertNotIn("The docs", ask("/madfuse/docs/", "s=" + value, "x")[2])
        self.assertEqual([ask("/_signin?t=" + t)[0] for t in (value, "", "a.b", app.site_ticket(self.cfg, side, "sign_in", "alice", "//evil.org", seconds=60), app.site_ticket(self.cfg, side, "sign_in", "alice", "/", seconds=-1))], [400] * 5)
        self.assertEqual(ask("/queue/site?site=madfuse&to=//evil.org", s("alice"), "x")[0], 404); self.assertEqual(ask("/queue/site?site=madipm&to=/", s("alice"), "x")[0], 404)
        for who in ("eve", "olga"):          # a session outlives a membership: asked at every page
            self.assertEqual(ask("/", "r=" + app.site_ticket(self.cfg, side, "session", who, seconds=60))[0], 403)
        # after signing in with GitHub, on to where it was asked for
        code, headers, _ = self.request("GET", "/queue/callback?code=code-alice&state=q", headers={"Cookie": "o=q; n=madfuse|/docs/a.css"})
        self.assertEqual((code, headers["Location"]), (303, "https://x/queue/site?site=madfuse&to=%2Fdocs%2Fa.css"))
        # the addresses they had on the benchmark site lead here
        self.assertEqual([ask("/madfuse" + p, host="x")[:2] for p in ("/docs", "/docs/", "/docs/a.css", "/coverage/")], [(303, f"https://{H}{p}") for p in ("/docs", "/docs/", "/docs/a.css", "/coverage/")])
        self.assertIn("Sign in with GitHub", ask("/madfuse/", host="x")[2]); self.assertEqual(ask("/madfuse/docsx/", s("alice"), "x")[0], 404)
        # each part opens by itself
        self.addCleanup(setattr, side, "open", side.open)
        side.open = ("site",); self.assertEqual((ask("/")[2], ask("/docs/")[0], ask("/coverage/")[0]), ("The intro", 303, 303))
        side.open = ("docs",); self.assertEqual((ask("/")[0], ask("/docs/dev/")[2]), (303, "The docs"))
        side.open = ()
        # its documentation by version: dev alone at first
        go = lambda p: ask(p, mine)[:2]; read = lambda p: ask(p, mine)[2]
        def send(version, text, want=201):
            body = self.make_tar({"index.html": text, "usage.html": "use " + text})
            code, _, out = self.request("POST", "/queue/api/docs/madfuse" + version, body, {"Authorization": "Bearer " + token, "Content-Length": str(len(body))})
            self.assertEqual(code, want, out); return json.loads(out)
        self.assertEqual([go(p) for p in ("/docs/", "/docs/usage.html", "/docs/dev")], [(303, "/docs/dev/"), (303, "/docs/dev/usage.html"), (303, "/docs/dev/")])
        self.assertEqual([go(p)[0] for p in ("/docs/stable/", "/docs/v0.1/")], [404, 404]); self.assertEqual(json.loads(read("/docs/versions.json")), {"stable": None, "versions": [], "dev": True})
        self.assertEqual(send("/v0.9.1", "nine")["url"], f"https://{H}/docs/v0.9/"); self.assertEqual(send("/v0.10", "ten")["url"], f"https://{H}/docs/v0.10/"); self.assertEqual(send("/dev", "main")["url"], f"https://{H}/docs/dev/")
        self.assertEqual([read(f"/docs/{v}/usage.html") for v in ("dev", "stable", "v0.10", "v0.9")], ["use main", "use ten", "use ten", "use nine"])       # v0.10 is after v0.9
        send("/v0.9.2", "nine again"); self.assertEqual([read(f"/docs/{v}/") for v in ("stable", "v0.9", "dev")], ["ten", "nine again", "main"])
        self.assertEqual([go(p) for p in ("/docs/", "/docs/usage.html", "/docs/stable")], [(303, "/docs/stable/"), (303, "/docs/stable/usage.html"), (303, "/docs/stable/")])
        self.assertEqual(json.loads(read("/docs/versions.json")), {"stable": "v0.10", "versions": ["v0.10", "v0.9"], "dev": True})
        for bad in ("/v1.0.0-rc1", "/v1", "/vx.y", "/v1.2.3.4"):
            self.assertIn("prerelease", send(bad, "x", 400)["error"])
        self.assertEqual([ask(p)[0] for p in ("/docs/v0.9/", "/docs/stable/", "/docs/versions.json")], [303] * 3)      # members alone, as before
        self.assertEqual([go(p)[0] for p in ("/docs/stable/..%2f..%2fdocs-madfuse/index.html", "/docs/v0.9/nothing.html")], [404, 404])
        self.assertEqual((read("/"), read("/coverage/")), ("The intro", "Covered"))
        # previews of a pull request: the whole site in one archive, for members whatever is open, in no list of versions
        def preview(method, name, files=None, tok=token):
            body = self.make_tar(files) if files else b""
            code, _, out = self.request(method, f"/queue/api/docs/madfuse/preview/{name}", body, {"Authorization": "Bearer " + tok, "Content-Length": str(len(body))}); return code, json.loads(out)
        new = {"index.html": "New intro", "figures/a.svg": "<svg/>", "docs/index.html": "New docs", "docs/usage.html": "new use"}
        listed = read("/docs/versions.json")
        self.assertEqual(preview("POST", "pr-36", new), (201, {"url": f"https://{H}/preview/pr-36/"}))
        self.assertEqual([read(f"/preview/pr-36/{p}") for p in ("", "docs/", "docs/usage.html", "figures/a.svg")], ["New intro", "New docs", "new use", "<svg/>"])
        self.assertEqual([go(p) for p in ("/preview/pr-36", "/preview/pr-36/docs")], [(303, "/preview/pr-36/"), (303, "/preview/pr-36/docs/")])
        self.assertIn(f"script-src https://{H}/preview/pr-36/ ", ask("/preview/pr-36/", mine)[3]["Content-Security-Policy"])
        self.assertEqual([go(p)[0] for p in ("/preview/", "/preview/pr-37/", "/preview/pr-36/versions.json", "/docs/pr-36/usage.html", "/preview/../docs/dev/", "/preview/pr-36/..%2f..%2fdocs-madfuse/index.html")], [404, 404, 404, 303, 404, 404])
        self.assertEqual((read("/docs/versions.json"), read("/"), read("/docs/stable/")), (listed, "The intro", "ten"))
        side.open = ("site", "docs", "coverage"); self.assertEqual((ask("/docs/stable/")[0], ask("/preview/pr-36/")[0]), (200, 303)); side.open = ()
        self.assertEqual(preview("POST", "pr-36", {"index.html": "Newer"})[0], 201); self.assertEqual((read("/preview/pr-36/"), go("/preview/pr-36/docs/")[0]), ("Newer", 404))      # all of it replaced
        self.assertEqual([preview("POST", n, new)[0] for n in ("pr-0", "main", "pr-1234567")], [400] * 3); self.assertEqual([preview(m, "pr-36", new, "no")[0] for m in ("POST", "DELETE")], [401, 401])
        self.assertEqual(self.request("DELETE", "/queue/api/docs/madfuse/v0.9", b"", {"Authorization": "Bearer " + token})[0] // 100, 4); self.assertEqual(read("/docs/v0.9/"), "nine again")
        self.assertEqual([preview("DELETE", "pr-36")[0] for _ in "12"], [200, 200]); self.assertEqual(go("/preview/pr-36/")[0], 404)
        preview("POST", "pr-38", new); preview("POST", "pr-39", new); os.utime(app.docs_dir(self.cfg, side, "preview-pr-38"), (1, time.time() - 15 * 86400))
        self.assertEqual([go(f"/preview/pr-{n}/")[0] for n in (39, 38)], [200, 404]); self.assertFalse(os.path.exists(app.docs_dir(self.cfg, side, "preview-pr-38")))
        self.assertEqual([n for n in os.listdir(self.cfg.uploads) if n.startswith(".docs-")], [])

    def test_a_job_can_allow_more_failures_in_a_row(self):
        self.cfg.uploads = os.path.join(self.dir, "up"); os.makedirs(self.cfg.uploads)
        code, job = self.call_api("POST", "/queue/api/jobs", {"external": True, "master": True, "devices": "cuda"}, token="tok-alice")
        ask = lambda n: self.call_api("POST", f"/queue/api/jobs/{job['id']}/failures", {"failures": n}, token="tok-alice")
        self.assertEqual([ask(n)[0] for n in (2, 51, "9", True, None)], [400] * 5)
        code, out = ask(5); self.assertEqual((code, out["failures"]), (200, 5))
        self.assertIn("after 5 machine failures", app.job_details(self.cfg, next(x for x in self.q.data["jobs"] if x["id"] == job["id"])))
        def send(n):
            body = self.make_tar({"G/acopf_default.csv": "case,status,iters\n" + "".join(f"x{i},-101,0\n" for i in range(n)), "G/acopf_default.csv.meta.toml": 'device = "cuda"\n'})
            return json.loads(self.request("POST", f"/queue/api/jobs/{job['id']}/files?node=a&state=running&host=h", body,
                                           {"Authorization": "Bearer " + job["token"], "Content-Length": str(len(body))})[2])["quarantined"]
        self.assertEqual([send(n) for n in (3, 4, 5)], [False, False, True])

    def test_a_bad_node_is_put_aside_and_its_results_rerun(self):
        self.cfg.uploads = os.path.join(self.dir, "up"); os.makedirs(self.cfg.uploads)
        code, job = self.call_api("POST", "/queue/api/jobs", {"external": True, "master": True, "devices": "cuda"}, token="tok-alice")
        jid, tok = job["id"], job["token"]
        j = next(x for x in self.q.data["jobs"] if x["id"] == jid)
        root = os.path.join(self.cfg.uploads, app.folder(j))
        head, meta = "case,status,iters\n", 'device = "cuda"\n'
        def send(node, csv, state="running"):
            body = self.make_tar({"G/acopf_default.csv": head + csv, "G/acopf_default.csv.meta.toml": meta})
            code, _, data = self.request("POST", f"/queue/api/jobs/{jid}/files?node={node}&state={state}&host=h{node}", body,
                                         {"Authorization": "Bearer " + tok, "Content-Length": str(len(body))})
            return json.loads(data)
        def ask(what, body):
            raw = json.dumps(body).encode()
            return json.loads(self.request("POST", f"/queue/api/jobs/{jid}/{what}", raw, {"Authorization": "Bearer " + tok, "Content-Length": str(len(raw))})[2])
        # an instance that cannot be built fails in every configuration: one failure, not three
        files = {f"G/cops_{c}.csv{x}": t for c in ("default", "tuned", "madnlp") for x, t in (("", head + "u,-101,0\n"), (".meta.toml", meta))}
        body = self.make_tar(files)
        out = json.loads(self.request("POST", f"/queue/api/jobs/{jid}/files?node=fine&state=running&host=hfine", body,
                                      {"Authorization": "Bearer " + tok, "Content-Length": str(len(body))})[2])
        self.assertFalse(out["quarantined"]); self.assertEqual(j["failing"]["fine"], ["cops/u"])
        send("good", "ok1,1,5\n")
        send("bad", "w,1,9\n")                                                    # fine at first
        out = send("bad", "w,1,9\nx,-101,0\ny,-101,0\n")
        self.assertFalse(out["quarantined"])
        out = send("bad", "w,1,9\nx,-101,0\ny,-101,0\nz,-100,0\n")              # the third in a row
        self.assertTrue(out["quarantined"] and out["cancel"])
        self.assertEqual(j["nodes"]["bad"]["state"], "quarantined")
        rows = open(os.path.join(root, "G", "acopf_default.csv")).read()
        self.assertIn("w,1,9", rows); self.assertNotIn("x,", rows); self.assertNotIn("z,", rows)   # since its first failure, gone
        self.assertEqual(sorted(j["requeue"]), ["cuda/acopf/x/default", "cuda/acopf/y/default", "cuda/acopf/z/default"])
        self.assertEqual(ask("claim", {"node": "bad", "device": "cuda", "set": "acopf", "case": "q", "configs": ["default"]})["todo"], [])
        send("bad", "w,1,9\nx,-101,0\nq,1,1\n")                                  # sends nothing more
        self.assertNotIn("q,", open(os.path.join(root, "G", "acopf_default.csv")).read())
        got = ask("retry", {"node": "good", "device": "cuda"})
        self.assertEqual((got["case"], got["configs"]), ("x", ["default"]))      # handed out again, first
        send("good", "ok1,1,5\nx,1,12\n")
        self.assertNotIn("cuda/acopf/x/default", j["requeue"])
        prov = app.load_provenance(self.cfg, j)
        self.assertEqual(prov["cuda/acopf/x/default"][:2], ["good", "hgood"])     # who sent each result
        self.assertIn("put aside", app.nodes_table(j))
        # a rerun by hand: the row thrown away, not taken again from the same node's file
        code, out = self.call_api("POST", f"/queue/api/jobs/{jid}/rerun", {"instances": ["ok1"]}, token="tok-alice")
        self.assertEqual((code, out["rerun"]), (200, 1))
        send("good", "ok1,1,5\nx,1,12\n")
        self.assertNotIn("ok1,", open(os.path.join(root, "G", "acopf_default.csv")).read())
        send("good", "ok1,1,6\nx,1,12\n")                                         # its new result is taken
        self.assertIn("ok1,1,6", open(os.path.join(root, "G", "acopf_default.csv")).read())
        self.assertEqual(self.call_api("POST", f"/queue/api/jobs/{jid}/rerun", {"instances": ["nothing"]}, token="tok-alice")[0], 400)

    def test_local_code_and_forks_are_marked(self):
        self.cfg.uploads = os.path.join(self.dir, "up"); os.makedirs(self.cfg.uploads)
        sha, diff = "a" * 40, "b" * 40
        code, job = self.call_api("POST", "/queue/api/jobs", {"external": True, "local": {"commit": sha, "changes": diff, "name": "my-idea"}, "label": "try"}, token="tok-alice")
        self.assertEqual(code, 201, job)
        j = next(x for x in self.q.data["jobs"] if x["id"] == job["id"])
        self.assertTrue(app.folder(j).startswith(f"run-x{job['id']}-local-aaaaaaaa"))
        doc = json.load(open(os.path.join(self.cfg.uploads, app.folder(j), "run.json")))
        self.assertEqual((doc["local"], doc["title"]), (True, f"Job {job['id']}: Local: try"))      # marked, even with a label
        self.assertIn("local code", app.job_details(self.cfg, j)); self.assertNotIn("/commit/", app.job_details(self.cfg, j))
        code, _, spec = self.request("GET", f"/queue/api/jobs/{job['id']}/spec", headers={"Authorization": "Bearer " + job["token"]})
        self.assertEqual((json.loads(spec)["local"], json.loads(spec)["changes"]), ("true", diff))
        for bad in ({"commit": "x"}, {"commit": sha, "changes": "zz"}, "abc"):
            self.assertEqual(self.call_api("POST", "/queue/api/jobs", {"external": True, "local": bad}, token="tok-alice")[0], 400, bad)
        # a fork's pull request: allowed, fetched by its number, marked
        code, fj = self.call_api("POST", "/queue/api/jobs", {"external": True, "pr": 8}, token="tok-alice")
        self.assertEqual(code, 201, fj)
        f = next(x for x in self.q.data["jobs"] if x["id"] == fj["id"])
        self.assertTrue(f["fork"] and f["title"].startswith("Fork:"))
        self.assertIn("from the fork", app.job_details(self.cfg, f))
        code, _, spec = self.request("GET", f"/queue/api/jobs/{fj['id']}/spec", headers={"Authorization": "Bearer " + fj["token"]})
        self.assertEqual(json.loads(spec)["pull"], "8")

    def test_result_files_take_added_columns(self):
        path = os.path.join(self.dir, "r.csv")
        self.assertTrue(app.merge_rows(path, ["case,status", "a,1"]))
        self.assertTrue(app.merge_rows(path, ["case,status,t_symbolic", "b,1,0.5"]))        # a later harness
        self.assertEqual(open(path).read(), "case,status,t_symbolic\na,1,NaN\nb,1,0.5\n")
        self.assertTrue(app.merge_rows(path, ["case,status", "c,6"]))                    # an earlier one
        self.assertIn("c,6,NaN", open(path).read())
        self.assertFalse(app.merge_rows(path, ["case,iters", "d,1"]))                    # anything else

    def test_usual_suspects(self):
        self.cfg.uploads = os.path.join(self.dir, "up"); os.makedirs(self.cfg.uploads)
        head = "case,status,iters\n"
        # eight finished runs, run i failing instance f<i> for i < 4 (the best solve all but one),
        # the worst four failing more; and a running one, which does not count
        for i in range(9):
            d = os.path.join(self.cfg.uploads, f"run-x{i}-aaaaaaaa", "GPU")
            os.makedirs(d)
            json.dump({"state": "finished" if i < 8 else "running"}, open(os.path.join(d, "..", "run.json"), "w"))
            fails = {f"f{i}"} if i < 4 else {f"f{i}", "g", "h"}
            rows = "".join(f"{c},{-1 if c in fails else 1},10\n" for c in [f"f{k}" for k in range(9)] + ["g", "h", "ok"])
            open(os.path.join(d, "acopf_default.csv"), "w").write(head + rows)
            open(os.path.join(d, "acopf_default.csv.meta.toml"), "w").write('device = "cuda"\n')
        found = app.usual_suspects(self.cfg, "cuda")
        self.assertEqual(sorted(found), ["acopf/f0", "acopf/f1"])     # the best quarter: 2 of 8 configurations
        self.assertEqual(found["acopf/f0"], (1, 2))
        self.assertEqual(app.usual_suspects(self.cfg, "cpu"), {})
        code, out = self.call_api("GET", "/queue/api/suspects?device=cuda", token="tok-alice")
        self.assertEqual((code, len(out["suspects"])), (200, 2))

    def test_reports_are_made_of_runs(self):
        self.cfg.uploads = os.path.join(self.dir, "up"); os.makedirs(self.cfg.uploads)
        code, a = self.call_api("POST", "/queue/api/jobs", {"external": True, "master": True, "devices": "cpu", "label": "GMRES"}, token="tok-alice")
        self.assertEqual((code, a["label"]), (201, "GMRES"), a)
        code, b = self.call_api("POST", "/queue/api/jobs", {"external": True, "master": True, "devices": "cpu", "options": "tol=1e-6"}, token="tok-alice")
        self.assertEqual(code, 201, b)
        self.assertEqual(self.call_api("POST", "/queue/api/jobs", {"external": True, "master": True, "against": [a["id"]]}, token="tok-alice")[0], 400)   # no more
        fa, fb = (app.folder(next(j for j in self.q.data["jobs"] if j["id"] == x["id"])) for x in (a, b))
        code, r = self.call_api("POST", "/queue/api/reports", {"title": "CG vs GMRES", "runs": [a["id"], {"job": b["id"], "label": "CG"}]}, token="tok-alice")
        self.assertEqual(code, 201, r)
        self.assertEqual([(c["folder"], c["label"]) for c in r["runs"]], [(fa, "GMRES"), (fb, "CG")])   # a run's own label by default
        self.assertTrue(r["url"].endswith(f"/report-{r['id']}/"))
        spec = open(os.path.join(self.cfg.uploads, f"report-{r['id']}", "report.toml")).read()
        self.assertIn(f'runs = ["{fa}", "{fb}"]', spec); self.assertIn('labels = ["GMRES", "CG"]', spec)
        # changed: a column renamed
        code, r2 = self.call_api("PATCH", f"/queue/api/reports/{r['id']}", {"runs": [{"job": a["id"], "label": "GMRES (base)"}, b["id"]]}, token="tok-alice")
        self.assertEqual((code, [c["label"] for c in r2["runs"]], r2["title"]), (200, ["GMRES (base)", f"job {b['id']}"], "CG vs GMRES"))
        self.assertEqual([x["id"] for x in self.call_api("GET", "/queue/api/reports", token="tok-alice")[1]["reports"]], [r["id"]])
        # columns added and taken away on the report's page
        self.assertIsNone(app.change_report(self.cfg, self.q, r["id"], remove=b["id"]))
        self.assertIsNotNone(app.change_report(self.cfg, self.q, r["id"], remove=a["id"]))          # one column is kept
        self.assertIsNone(app.change_report(self.cfg, self.q, r["id"], add=b["id"], label="CG again"))
        self.assertIsNotNone(app.change_report(self.cfg, self.q, r["id"], add=b["id"]))             # already a column
        self.assertIn('labels = ["GMRES (base)", "CG again"]', open(os.path.join(self.cfg.uploads, f"report-{r['id']}", "report.toml")).read())
        panel = app.report_columns(self.cfg, self.q, "alice", f"report-{r['id']}")
        self.assertIn("CG again ×", panel); self.assertIn("Add column", panel)
        for bad in ({"title": "x", "runs": [999]}, {"title": "x", "runs": []}, {"runs": [a["id"]]}, {"title": "x", "runs": [a["id"], a["id"]]},
                    {"title": "x", "runs": [{"job": a["id"], "label": "x;rm"}]}, {"title": "x", "runs": [a["id"]], "with": 1}):
            self.assertEqual(self.call_api("POST", "/queue/api/reports", bad, token="tok-alice")[0], 400, bad)
        # a job no longer in the queue's list, by its run folder
        os.makedirs(os.path.join(self.cfg.uploads, "run-x777-0123abcd"))
        open(os.path.join(self.cfg.uploads, "run-x777-0123abcd", "run.json"), "w").write("{}")
        code, r3 = self.call_api("POST", "/queue/api/reports", {"title": "with an old run", "runs": [a["id"], {"job": 777, "label": "old"}]}, token="tok-alice")
        self.assertEqual((code, [c["folder"] for c in r3["runs"]]), (201, [fa, "run-x777-0123abcd"]), r3)
        self.assertEqual(self.call_api("DELETE", f"/queue/api/reports/{r3['id']}", token="tok-alice")[0], 200)
        self.assertEqual(self.call_api("DELETE", f"/queue/api/reports/{r['id']}", token="tok-alice")[0], 200)
        self.assertFalse(os.path.exists(os.path.join(self.cfg.uploads, f"report-{r['id']}")))
        # a run's label
        self.assertEqual(self.call_api("POST", f"/queue/api/jobs/{b['id']}/label", {"label": "CG"}, token="tok-alice")[1]["label"], "CG")
        self.assertEqual(self.call_api("POST", f"/queue/api/jobs/{b['id']}/label", {"label": "x;rm"}, token="tok-alice")[0], 400)

    def test_a_job_run_elsewhere_on_two_nodes(self):
        self.cfg.uploads = os.path.join(self.dir, "up"); os.makedirs(self.cfg.uploads)
        code, out = self.call_api("POST", "/queue/api/jobs", {"external": True, "master": True, "devices": "cuda", "options": "tol=1e-6"}, token="tok-alice")
        self.assertEqual(code, 201, out)
        job, token = out["id"], out["token"]
        self.assertEqual((out["state"], out["sha"], out["devices"], out["options"]), ("running", "9" * 40, "cuda", "tol=1e-6"))
        self.assertNotIn("token_hash", json.dumps(self.call_api("GET", f"/queue/api/jobs/{job}", token="tok-alice")[1]))
        code, _, data = self.request("GET", f"/queue/api/jobs/{job}/spec", headers={"Authorization": "Bearer " + token})
        spec = json.loads(data)
        self.assertEqual((code, spec["sha"], spec["devices"], spec["options"], spec["sets"]), (200, "9" * 40, "cuda", "tol=1e-6", "acopf,cops,mittelmann,cutest"))
        self.assertEqual(self.request("GET", f"/queue/api/jobs/{job}/spec", headers={"Authorization": "Bearer x"})[0], 401)
        self.assertEqual(self.call_api("POST", "/queue/api/jobs", {"external": True, "master": True}, token="tok-eve")[0], 403)
        folder = app.folder(self.q.data["jobs"][-1])
        self.assertTrue(folder.startswith(f"run-x{job}-"), folder)
        the_job = [job]
        self.assertEqual(json.load(open(os.path.join(self.cfg.uploads, folder, "run.json")))["state"], "running")   # a report from the start
        def claim(node, case, tok=token):
            body = json.dumps({"node": node, "device": "cuda", "set": "acopf", "case": case, "configs": ["default"]}).encode()
            code, _, data = self.request("POST", f"/queue/api/jobs/{the_job[0]}/claim", body, {"Authorization": "Bearer " + tok, "Content-Length": str(len(body))})
            return code, json.loads(data)
        def send(node, files, state="running", host="n1", tok=token):
            body = self.make_tar(files)
            code, _, data = self.request("POST", f"/queue/api/jobs/{the_job[0]}/files?node={node}&state={state}&host={host}", body,
                                         {"Authorization": "Bearer " + tok, "Content-Length": str(len(body))})
            return code, json.loads(data)
        self.assertEqual(claim("a", "x", tok="nope")[0], 401)
        # a node says it is setting up before it solves anything: the job's health shows it
        self.assertEqual(send("s", {"job.log": "precompiling"}, state="setup", host="n9")[0], 200)
        nodes = self.call_api("GET", f"/queue/api/jobs/{job}", token="tok-alice")[1]["nodes"]
        self.assertEqual((nodes["s"]["host"], nodes["s"]["state"]), ("n9", "setup"))
        self.assertLess(nodes["s"]["quiet"], 5)
        table = app.nodes_table(self.q.data["jobs"][-1])
        self.assertIn("setting up", table); self.assertIn("n9", table)
        self.q.data["jobs"][-1]["nodes"]["s"]["seen"] -= 3600
        self.assertNotIn("n9", app.nodes_table(self.q.data["jobs"][-1]))             # a node gone silent is released
        self.assertEqual(send("s", {}, state="bogus")[0], 400)
        self.q.data["jobs"][-1]["nodes"]["s"]["state"] = "finished"
        table = app.nodes_table(self.q.data["jobs"][-1])
        self.assertNotIn("n9", table); self.assertIn("1 node finished or released", table)   # finished nodes are not listed
        self.q.beats[(job, "s")] = 0; self.q.data["jobs"][-1]["nodes"].pop("s")
        # a node's metadata before its first row
        send("c", {"Other/acopf_default.csv.meta.toml": 'device = "cuda"\n'})
        self.assertEqual(claim("a", "x")[1]["todo"], ["default"])
        self.assertEqual(claim("b", "x")[1]["todo"], [])
        self.assertEqual(claim("b", "x")[1]["todo"], [])          # node a holds it
        self.assertEqual(claim("a", "x")[1]["todo"], ["default"])  # a, back after preemption, keeps it
        meta = 'device = "cuda"\n'
        head = "case,status,iters\n"
        code, out = send("a", {"H200/acopf_default.csv": head + "x,1,10\n", "H200/acopf_default.csv.meta.toml": meta,
                                "H200/summary.md": "```\nworker 1 solving x\n```\n", "publish.log": "a's log"})
        self.assertEqual((code, out["cancel"]), (200, False), out)
        self.assertEqual(claim("b", "x")[1]["todo"], [])          # solved now
        self.assertEqual(claim("b", "y")[1]["todo"], ["default"])
        # another kind of node: its rows in a folder of its own
        send("b", {"L40S/acopf_default.csv": head + "y,1,12\n", "L40S/acopf_default.csv.meta.toml": meta,
                   "L40S/summary.md": "```\nworker 1 solving y\n```\n"}, host="n2")
        # a again: its rows merged, one per instance
        send("a", {"H200/acopf_default.csv": head + "x,1,11\nz,2,30\n"})
        root = os.path.join(self.cfg.uploads, folder)
        self.assertEqual(open(os.path.join(root, "H200", "acopf_default.csv")).read(), head + "x,1,11\nz,2,30\n")
        self.assertIn("node n1 (a):", open(os.path.join(root, "H200", "summary.md")).read())
        self.assertEqual(open(os.path.join(root, "job.log")).read(), "a's log")
        self.assertEqual(open(os.path.join(root, "nodes", "a.log")).read(), "a's log")    # each node's own log too
        send("a", {"H200/logs/acopf/x__default.txt": "iter  objective  inf_pr"})
        page = app.workers_page(self.cfg, "alice", folder, self.q, {"node": ["a"]})
        self.assertIn("the log of node n1", page); self.assertIn("a&#x27;s log", page)
        page = app.workers_page(self.cfg, "alice", folder, self.q, {"log": ["H200|acopf/x"]})
        self.assertIn("the solver log of acopf/x", page); self.assertIn("iter  objective", page)
        # streamed as it is written, every few seconds, newer than the upload
        def stream(node, files):
            body = self.make_tar(files)
            code, _, data = self.request("POST", f"/queue/api/jobs/{the_job[0]}/stream?node={node}", body, {"Authorization": "Bearer " + token, "Content-Length": str(len(body))})
            return code
        time.sleep(0.01)
        self.assertEqual(stream("a", {"H200/logs/acopf/x__default.txt": "iter  objective  inf_pr\n  12  live line", "job.log": "a's live log"}), 200)
        self.assertIn("12  live line", app.workers_page(self.cfg, "alice", folder, self.q, {"log": ["H200|acopf/x"]}))
        self.assertIn("a&#x27;s live log", app.workers_page(self.cfg, "alice", folder, self.q, {"node": ["a"]}))
        self.assertEqual(stream("a", {"../evil.txt": "x"}), 400)
        self.assertEqual(stream("a", {"H200/results.csv": "x"}), 400)               # logs only
        page = app.workers_page(self.cfg, "alice", folder, self.q, {"log": ["../..|acopf/x"]})
        self.assertNotIn("the solver log", page)                                          # nothing outside the run
        send("a", {"H200/summary.md": "```\nworker 1: solving acopf/x for 5 s, 1.0 GB\n```\n"})
        self.assertIn('href="?log=H200%7Cacopf/x', app.workers_page(self.cfg, "alice", folder, self.q))
        doc = json.load(open(os.path.join(root, "run.json")))
        self.assertEqual((doc["state"], doc["commit"], doc["job"]), ("running", "9" * 40, job))
        self.assertEqual(doc["title"], f"Job {job}: master 99999999")         # short; the rest is in its details
        code, out = self.call_api("POST", f"/queue/api/jobs/{job}/note", {"note": "baseline for  the fallback"}, token="tok-alice")
        self.assertEqual((code, out["purpose"]), (200, "baseline for the fallback"))
        self.assertNotIn("baseline", json.load(open(os.path.join(root, "run.json")))["title"])
        self.assertEqual(self.call_api("POST", f"/queue/api/jobs/{job}/note", {"note": "x" * 201}, token="tok-alice")[0], 400)
        details = app.job_details(self.cfg, self.q.data["jobs"][-1])
        for want in ("baseline for the fallback", "<code>99999999</code>", "GPU", "tol=1e-6", "started by"):
            self.assertIn(want, details)
        # a node gone silent (preempted) loses its claims
        self.assertEqual(claim("b", "w")[1]["todo"], ["default"])
        self.assertEqual(claim("a", "w")[1]["todo"], [])
        self.q.beats[(job, "b")] = 0
        self.assertEqual(claim("a", "w")[1]["todo"], ["default"])
        # an instance that failed for a machine reason is tried again, on another node while there is one
        def retry(node, tok=token):
            body = json.dumps({"node": node, "device": "cuda"}).encode()
            code, _, data = self.request("POST", f"/queue/api/jobs/{the_job[0]}/retry", body, {"Authorization": "Bearer " + tok, "Content-Length": str(len(body))})
            return code, json.loads(data)
        self.assertEqual(retry("a")[1], {"cancel": False})                          # nothing failed yet
        send("a", {"H200/acopf_default.csv": head + "x,1,11\nz,2,30\nq,-101,0\n"})
        self.assertEqual(retry("a")[1], {"cancel": False})                          # not to the node it failed on
        self.assertEqual(retry("b")[1], {"cancel": False, "set": "acopf", "case": "q", "configs": ["default"]})
        self.assertEqual(retry("c")[1], {"cancel": False})                          # b holds the retry
        self.assertEqual(retry("b")[1], {"cancel": False})                          # nor again to b before its row arrives (job 412)
        send("b", {"L40S/acopf_default.csv": head + "y,1,12\nq,1,40\n"}, host="n2")
        self.assertNotIn("q,", open(os.path.join(root, "H200", "acopf_default.csv")).read())   # the failure is replaced
        self.assertIn("q,1,40", open(os.path.join(root, "L40S", "acopf_default.csv")).read())
        self.assertEqual(retry("c")[1], {"cancel": False})
        # one that keeps failing stops after RETRIES more tries
        send("a", {"H200/acopf_default.csv": head + "x,1,11\nz,2,30\nk,-100,0\n"})
        for n in range(app.RETRIES):
            got = retry(f"r{n}")[1]
            self.assertEqual(got.get("case"), "k", (n, got))
            send(f"r{n}", {"H200/acopf_default.csv": head + "k,-100,0\n"}, host=f"m{n}")
        self.assertEqual(retry("r9")[1], {"cancel": False})
        self.assertIn("k,-100", open(os.path.join(root, "H200", "acopf_default.csv")).read())   # still shown as failed
        for n in range(app.RETRIES):
            self.q.beats[(job, f"r{n}")] = 0
        self.q.data["jobs"][-1]["nodes"] = {k: v for k, v in self.q.data["jobs"][-1]["nodes"].items() if not k.startswith("r")}
        # a node that has finished leaves the workers' status
        send("b", {}, state="finished", host="n2")
        self.assertNotIn("node n2", open(os.path.join(root, "L40S", "summary.md")).read())
        self.assertIn("node n1", open(os.path.join(root, "H200", "summary.md")).read())
        self.assertEqual(self.call_api("POST", f"/queue/api/jobs/{job}/reopen", {}, token="tok-alice")[0], 400)   # running
        # a node that fails (its machine could not set up) does not end the job
        send("f", {}, state="failed", host="n1")
        self.assertEqual(self.q.data["jobs"][-1]["state"], "running")
        self.q.beats[(job, "f")] = 0
        # the job ends when every node still there has finished (c went quiet)
        self.q.beats[(job, "c")] = 0
        send("a", {}, state="finished")
        self.assertEqual(self.q.data["jobs"][-1]["state"], "finished")
        self.cfg.site = os.path.join(self.dir, "site")
        reports = os.path.join(self.cfg.site, urllib.parse.urlsplit(self.cfg.reports).path.strip("/"))
        os.makedirs(reports, exist_ok=True)
        json.dump({folder: {"state": "running", "done": 123, "total": 1582}}, open(os.path.join(reports, "status.json"), "w"))
        self.assertEqual(app.progress_of(self.cfg, {**self.q.data["jobs"][-1], "state": "running"}), "123/1582")
        self.assertEqual(app.progress_of(self.cfg, self.q.data["jobs"][-1]), "")       # only while running
        self.assertIn("external: n1, n2", app.machine_of(self.q.data["jobs"][-1]))
        # a second job of the same commit, another report: both listed among recent jobs
        code, out = self.call_api("POST", "/queue/api/jobs", {"external": True, "master": True, "devices": "cpu"}, token="tok-alice")
        self.q.cancel(out["id"], "alice")
        listed = [j["id"] for j in app.recent(self.q)]
        self.assertIn(out["id"], listed); self.assertIn(job, listed)
        # a cancelled job tells its nodes on their next upload
        self.assertEqual(self.call_api("POST", "/queue/api/jobs", {"external": True, "pr": 99}, token="tok-alice")[0], 400)   # no such pull request
        code, out = self.call_api("POST", "/queue/api/jobs", {"external": True, "branch": "feature/x"}, token="tok-alice")
        job, token = out["id"], out["token"]
        the_job[0] = job
        self.assertEqual(out["sha"], "b" * 40)
        self.assertTrue(self.q.cancel(job, "alice"))
        self.assertTrue(send("a", {}, tok=token)[1]["cancel"])
        self.assertEqual(claim("a", "x", tok=token)[1], {"todo": [], "cancel": True})
        self.assertEqual(self.call_api("POST", "/queue/api/jobs", {"external": True}, token="tok-alice")[0], 400)

    def test_examodels_jobs_and_pages(self):
        self.cfg.uploads = os.path.join(self.dir, "up"); os.makedirs(self.cfg.uploads)
        post = lambda data: self.call_api("POST", "/queue/api/jobs", data, token="tok-alice")
        # what an ExaModels job takes, and what it does not
        self.assertEqual(post({"project": "other", "external": True, "master": True})[0], 400)
        self.assertEqual(post({"project": "examodels", "external": True, "master": True, "options": "tol=1"})[0], 400)
        self.assertEqual(post({"project": "examodels", "external": True, "master": True, "sets": "acopf,nope"})[0], 400)
        self.assertEqual(post({"project": "examodels", "master": True})[0], 400)
        head = "case,status,nvar,ncon,nnzj,nnzh,t_create,t_obj,t_cons,t_grad,t_jac,t_hess,t_hprod,t_jprod,t_jtprod,bt_n,bt_spread\n"
        meta = 'device = "cpu"\nhost = "n1"\ncpu_model = "Xeon"\n'
        def run(data, rows):
            code, job = post({"project": "examodels", "external": True, "devices": "cpu"} | data)
            self.assertEqual(code, 201, job)
            body = self.make_tar({"X/cops_default.csv": head + rows, "X/cops_default.csv.meta.toml": meta})
            code, _, out = self.request("POST", f"/queue/api/jobs/{job['id']}/files?node=n&state=finished&host=n1", body,
                                        {"Authorization": "Bearer " + job["token"], "Content-Length": str(len(body))})
            self.assertEqual(code, 200, out)
            return job
        ref = run({"master": True}, "a,1,10,5,20,30,1e-3,1e-6,1e-5,1e-6,2e-5,4e-5,4e-5,2e-5,2e-5,0,0.0\nb,1,10,5,20,30,1e-3,1e-6,1e-5,1e-6,2e-5,4e-5,4e-5,2e-5,2e-5,0,0.0\n")
        new = run({"pr": 7}, "a,1,10,5,20,30,1e-3,1e-6,1e-5,1e-6,1e-5,4e-5,4e-5,2e-5,2e-5,0,0.0\nc,-101,0,0,0,0,NaN,NaN,NaN,NaN,NaN,NaN,NaN,NaN,NaN,0,NaN\n")
        j = next(x for x in self.q.data["jobs"] if x["id"] == new["id"])
        ref_job = next(x for x in self.q.data["jobs"] if x["id"] == ref["id"])
        self.assertTrue(app.folder(j).startswith("exa-x"))             # out of the MadNLP builder's way
        self.assertTrue(new["report"].startswith("http") and "/examodels/exa-x" in new["report"])
        spec = json.loads(self.request("GET", f"/queue/api/jobs/{new['id']}/spec", headers={"Authorization": "Bearer " + new["token"]})[2])
        self.assertEqual((spec["repository"], spec["sets"]), (app.exa.REPO, app.exa.DEFAULT_SETS))
        self.assertEqual(json.load(open(os.path.join(self.cfg.uploads, app.folder(j), "run.json")))["project"], "examodels")
        self.assertIn("main eeeeeeee", ref["title"])
        # the pages: for members only
        self.assertIn("Sign in", self.get("/examodels/")[1])
        self.assertEqual(self.get("/examodels/", "eve")[0], 403)
        # the dashboard: reports, current jobs, past jobs, with MadNLP's table and search
        code, page = self.get("/examodels/", "alice")
        self.assertEqual(code, 200)
        for part in ("<h2>Reports</h2>", "<h2>Current jobs</h2>", "<h2>Past jobs</h2>", 'id="runsearch"', 'class="tag cpu"', "per=10", app.folder(j), '<td class="l">alice</td>'):
            self.assertIn(part, page)
        # a run's pages: MadNLP's shell, the run alone
        code, page = self.get(f"/examodels/{app.folder(j)}/", "alice")
        self.assertEqual(code, 200)
        for part in ('class="bar"', 'class="tabs"', 'href="cops.html"', "report.js", 'class="table table-sm summary"', "1/2"):
            self.assertIn(part, page)
        code, page = self.get(f"/examodels/{app.folder(j)}/cops.html", "alice")
        self.assertEqual(code, 200)
        self.assertIn('class="table table-sm table-hover cases"', page); self.assertIn('id="filter"', page); self.assertIn("fail", page)
        code, page = self.get(f"/examodels/{app.folder(j)}/data/X/cops_default.csv", "alice")
        self.assertEqual(code, 200); self.assertTrue(page.startswith("case,status"))
        self.assertEqual(self.get(f"/examodels/{app.folder(j)}/data/../../../etc/passwd", "alice")[0], 404)
        self.assertEqual(self.get(f"/examodels/{app.folder(j)}/nope.html", "alice")[0], 404)
        self.assertEqual(self.get("/examodels/run-x1-a/", "alice")[0], 404)
        # a report, through MadNLP's reports API: of one package's runs only
        rep_ = lambda data: self.call_api("POST", "/queue/api/reports", data, token="tok-alice")
        self.assertEqual(rep_({"title": "x", "runs": [new["id"], ref["id"]]})[0], 400)                   # not MadNLP's
        self.assertEqual(rep_({"title": "x", "project": "nope", "runs": [new["id"]]})[0], 400)
        code, made = rep_({"title": "PR vs main", "project": "examodels", "runs": [{"job": new["id"], "label": "PR"}, {"job": ref["id"], "label": "main"}]})
        self.assertEqual(code, 201, made)
        self.assertTrue(made["url"].endswith(f"/examodels/report-{made['id']}/"))
        self.assertFalse(os.path.exists(os.path.join(self.cfg.uploads, f"report-{made['id']}")))   # not the builder's
        listed = self.call_api("GET", "/queue/api/reports?project=examodels", token="tok-alice")[1]["reports"]
        self.assertEqual([x["id"] for x in listed], [made["id"]])
        self.assertIn("PR vs main", self.get("/examodels/", "alice")[1])
        code, page = self.get(f"/examodels/report-{made['id']}/", "alice")
        self.assertEqual(code, 200)
        self.assertIn("PR vs main", page); self.assertIn("Report", page)
        self.assertIn("2.00×", page)                        # jac: main twice the PR's, over the one instance both timed
        self.assertIn("1000", page)                         # create, 1 ms, in microseconds without an exponent
        code, page = self.get(f"/examodels/report-{made['id']}/cops.html", "alice")
        self.assertIn("2.00×", page)
        self.assertEqual(self.call_api("DELETE", f"/queue/api/reports/{made['id']}", token="tok-alice")[0], 200)
        # the projects apart: MadNLP's dashboard and API list leave ExaModels' jobs out
        self.assertNotIn(f"Job {new['id']}:", app.jobs_section(self.cfg, self.q, "alice"))
        listed = self.call_api("GET", "/queue/api/jobs?project=madnlp", token="tok-alice")[1]["jobs"]
        self.assertFalse(any(x["id"] == new["id"] for x in listed))
        listed = self.call_api("GET", "/queue/api/jobs?project=examodels", token="tok-alice")[1]["jobs"]
        self.assertEqual(sorted(x["id"] for x in listed), sorted([ref["id"], new["id"]]))
        # its job page leads to its pages
        self.assertEqual(self.request("GET", f"/queue/job/{new['id']}", headers={"Cookie": f"s={app.new_session(self.cfg, 'alice')}"})[1]["Location"],
                         new["report"])

    def test_an_instance_that_fails_on_every_host_is_its_own_failure(self):
        """Papaya, job 244: a solve that throws for an instance throws on every host. After a second
        host, it is the instance's failure: not tried again, nor held against the nodes."""
        self.cfg.uploads = os.path.join(self.dir, "up"); os.makedirs(self.cfg.uploads)
        code, job = self.call_api("POST", "/queue/api/jobs", {"external": True, "master": True, "devices": "cpu"}, token="tok-alice")
        jid, tok = job["id"], job["token"]
        j = next(x for x in self.q.data["jobs"] if x["id"] == jid)
        head, meta = "case,status,iters\n", 'device = "cpu"\n'
        def send(node, csv):
            body = self.make_tar({"C/cutest_default.csv": head + csv, "C/cutest_default.csv.meta.toml": meta})
            return json.loads(self.request("POST", f"/queue/api/jobs/{jid}/files?node={node}&state=running&host=h{node}", body,
                                           {"Authorization": "Bearer " + tok, "Content-Length": str(len(body))})[2])
        ask = lambda body: json.loads(self.request("POST", f"/queue/api/jobs/{jid}/retry", json.dumps(body).encode(),
                                                   {"Authorization": "Bearer " + tok, "Content-Length": str(len(json.dumps(body)))})[2])
        send("a", "ok1,1,5\nY1,-101,0\nY2,-101,0\n")
        self.assertEqual(ask({"node": "b", "device": "cpu"}).get("case"), "Y1")             # tried again elsewhere
        send("b", "Y1,-101,0\n")
        self.assertIn("cpu/cutest/Y1/default", j["instance_failures"])                      # the same on a second host
        self.assertEqual(ask({"node": "c", "device": "cpu"}).get("case"), "Y2")             # Y1 is not handed out again
        send("c", "Y2,-101,0\n")
        for n in "abc":
            self.assertNotEqual(j["nodes"][n].get("state"), "quarantined")
        self.assertEqual(j["failing"].get("b", []) + j["failing"].get("c", []), [])              # nor held against b and c
        self.assertNotIn("case", ask({"node": "d", "device": "cpu"}))                          # nothing left to try

    def test_madbench(self):
        """The command line tool: served with its one-line install (Sungho), and working against the API."""
        self.cfg.uploads = os.path.join(self.dir, "up"); os.makedirs(self.cfg.uploads)
        code, headers, body = self.request("GET", "/queue/install.sh")
        self.assertEqual(code, 200)
        self.assertIn(b"/queue/madbench", body)
        path = os.path.join(self.dir, "install.sh"); open(path, "wb").write(body)
        self.assertEqual(subprocess.run(["sh", "-n", path]).returncode, 0)
        code, _, tool = self.request("GET", "/queue/madbench")
        self.assertEqual(code, 200); self.assertTrue(tool.startswith(b"#!/usr/bin/env python3"))
        page = self.request("GET", "/queue/help", headers={"Cookie": f"s={app.new_session(self.cfg, 'alice')}"})[2].decode()
        self.assertIn("/queue/install.sh | sh", page); self.assertIn(">Copy</button>", page)
        listed = self.call_api("GET", "/queue/api/packages", token="tok-alice")[1]["packages"]
        self.assertEqual([p["key"] for p in listed], ["madnlp", "examodels", "madipm", "madfuse"])
        # the tool itself, against this server
        exe = os.path.join(self.dir, "madbench"); open(exe, "wb").write(tool); os.chmod(exe, 0o755)
        env = dict(os.environ, BENCHMARK_SITE=f"http://127.0.0.1:{self.port}", BENCHMARK_TOKEN="tok-alice",
                   XDG_CONFIG_HOME=os.path.join(self.dir, "cfg"), XDG_CACHE_HOME=os.path.join(self.dir, "cache"))
        run = lambda *a: subprocess.run([sys.executable, exe, *a], env=env, capture_output=True, text=True, timeout=60)
        out = run("packages"); self.assertEqual(out.returncode, 0, out.stderr); self.assertIn("madipm", out.stdout)
        self.assertNotEqual(run("new", "madipm", "main").returncode, 0)                  # a note is required
        out = run("new", "madipm", "main", "--note=a test", "--devices=cpu")
        self.assertEqual(out.returncode, 0, out.stderr)
        jid = int(re.search(r"job (\d+)", out.stdout)[1])
        self.assertTrue(os.path.exists(os.path.join(self.dir, "cfg", "madbench", f"job-{jid}")))      # the job file
        j = next(x for x in self.q.data["jobs"] if x["id"] == jid)
        self.assertEqual((j["project"], j["config"], j["purpose"]), ("madipm", "default,highs", "a test"))
        out = run("status", str(jid)); self.assertIn(f"job {jid} (madipm): running", out.stdout)
        # a package on GPUs alone gets its device by default, and its nodes are its own repository's to start
        out = run("new", "madfuse", "main", "--note=a test"); self.assertEqual(out.returncode, 0, out.stderr)
        fuse = re.search(r"job (\d+)", out.stdout)[1]
        self.assertEqual(next(x for x in self.q.data["jobs"] if x["id"] == int(fuse))["devices"], "cuda")
        # a token that leaked is replaced: the old one opens nothing, the new job file works
        file = os.path.join(self.dir, "cfg", "madbench", f"job-{fuse}"); old = open(file).read().split()[2]
        spec = lambda t: self.request("GET", f"/queue/api/jobs/{fuse}/spec", headers={"Authorization": "Bearer " + t})[0]
        self.assertEqual(spec(old), 200)
        out = run("token", fuse); self.assertEqual(out.returncode, 0, out.stderr)
        new = open(file).read().split()[2]
        self.assertNotIn(new, out.stdout); self.assertEqual((spec(old), spec(new)), (401, 200)); self.assertEqual(os.stat(file).st_mode & 0o777, 0o600)
        self.assertEqual(self.call_api("POST", f"/queue/api/jobs/{fuse}/token", {}, token="tok-eve")[0], 403)
        out = run("up", fuse); self.assertNotEqual(out.returncode, 0); self.assertIn("private repository", out.stderr + out.stdout)
        out = run("jobs", "madipm"); self.assertIn(f"{jid:5} madipm", out.stdout)
        out = run("report", "madipm", "first", f"{jid}:main"); self.assertEqual(out.returncode, 0, out.stderr)
        self.assertIn("/madipm/report-", out.stdout)
        out = run("cancel", str(jid)); self.assertIn("cancelled", out.stdout)
        # results made by hand, uploaded as a run of their own
        res = os.path.join(self.dir, "res", "Some_CPU"); os.makedirs(res)
        open(os.path.join(res, "acopf_default.csv"), "w").write("case,status\nx,1\n")
        open(os.path.join(res, "acopf_default.csv.meta.toml"), "w").write(f'device = "cpu"\nmadnlp_commit = "{"a" * 40}"\n')
        out = run("upload", os.path.join(self.dir, "res"), "by-hand"); self.assertEqual(out.returncode, 0, out.stderr)
        self.assertIn("run-up-by-hand", out.stdout)
        self.assertTrue(os.path.exists(os.path.join(self.cfg.uploads, "run-up-by-hand", "Some_CPU", "acopf_default.csv")))
        self.assertNotEqual(run("frobnicate").returncode, 0)

    def test_madbench_replaces_batch_nodes(self):
        """madbench up --slurm: a node unfit for the job is replaced elsewhere, one that failed or reached its
        time limit as the same node after it, one preempted is left to Slurm, at most five times in a row."""
        import importlib.machinery, importlib.util, types
        fake = os.path.join(self.dir, "fakebin"); os.makedirs(fake)
        log = os.path.join(self.dir, "sbatch.log")
        open(os.path.join(fake, "sbatch"), "w").write(f'#!/bin/sh\necho "$@ GEN=$MADBENCH_GENERATION WORK=${{MADBENCH_WORK:-}}" >> {log}\necho 777\n')
        open(os.path.join(fake, "squeue"), "w").write('#!/bin/sh\necho "${LEFT:-0:30}"\n')
        for f in ("sbatch", "squeue"):
            os.chmod(os.path.join(fake, f), 0o755)
        env = {"PATH": fake + ":" + os.environ["PATH"], "SLURM_JOB_ID": "42", "XDG_CONFIG_HOME": os.path.join(self.dir, "c"),
               "XDG_CACHE_HOME": os.path.join(self.dir, "k"), "MADBENCH_SBATCH": "--partition=p --gres=gpu:1"}
        old = dict(os.environ)
        try:
            os.environ.update(env)
            loader = importlib.machinery.SourceFileLoader("madbench", os.path.join(os.path.dirname(__file__), "..", "cli", "madbench"))
            mb = types.ModuleType("madbench"); loader.exec_module(mb)
            os.makedirs(mb.CONFIG)
            self.assertEqual(mb.replace(9, 0, "/w"), 0)                               # done: nothing
            self.assertFalse(os.path.exists(log))
            mb.replace(9, 75, "/w")                                                   # unfit: elsewhere, a new node
            line = open(log).read().splitlines()[-1]
            self.assertIn("--exclude=", line); self.assertIn("--partition=p --gres=gpu:1", line); self.assertIn("GEN=1 WORK=", line)
            self.assertNotIn("WORK=/w", line)
            mb.replace(9, 4, "/w")                                                    # failed: the same node, after this one
            line = open(log).read().splitlines()[-1]
            self.assertIn("--dependency=afterany:42", line); self.assertIn("WORK=/w", line)
            os.environ["LEFT"] = "2:00:00"
            n = len(open(log).read().splitlines())
            self.assertEqual(mb.replace(9, 143, "/w"), 143)                           # preempted: Slurm requeues it
            self.assertEqual(len(open(log).read().splitlines()), n)
            os.environ["LEFT"] = "0:30"; os.environ["MADBENCH_GENERATION"] = "5"
            mb.replace(9, 4, "/w")                                                    # five in a row: no more
            self.assertEqual(len(open(log).read().splitlines()), n)
            self.assertEqual(open(mb.slurmfile(9)).read().split(), ["777", "777"])  # the ids, for madbench down
        finally:
            os.environ.clear(); os.environ.update(old)

    def test_madipm_jobs_and_pages(self):
        """MadIPM's benchmark, a package the app renders itself: its jobs run MadIPM and HiGHS on the host,
        and its pages are MadNLP's, with HiGHS as a column."""
        self.cfg.uploads = os.path.join(self.dir, "up"); os.makedirs(self.cfg.uploads)
        post = lambda data: self.call_api("POST", "/queue/api/jobs", data, token="tok-alice")
        self.assertEqual(post({"project": "madipm", "external": True, "master": True, "config": "nope"})[0], 400)
        self.assertEqual(post({"project": "madipm", "external": True, "master": True, "sets": "cutest"})[0], 400)
        code, job = post({"project": "madipm", "external": True, "master": True, "devices": "cpu"})
        self.assertEqual(code, 201, job)
        j = next(x for x in self.q.data["jobs"] if x["id"] == job["id"])
        self.assertEqual(j["config"], "default,highs")                             # its reference beside it on the host
        self.assertTrue(app.folder(j).startswith("ipm-x"))
        spec = json.loads(self.request("GET", f"/queue/api/jobs/{job['id']}/spec", headers={"Authorization": "Bearer " + job["token"]})[2])
        self.assertEqual((spec["repository"], spec["sets"], spec["config"]), ("madsuite-org/MadIPM.jl", "netlib,mm,miplib", "default,highs"))
        self.assertEqual(spec["harness_url"], "https://github.com/madsuite-org/MadIPMBenchmark.jl")   # a node needs only the job file
        head = "case,status,iters,nvar,ncon,nnzj,nnzh,obj,primal_feas,dual_feas,t_total\n"
        meta = 'device = "cpu"\nhost = "n1"\ncpu_model = "EPYC"\n'
        body = self.make_tar({"C/netlib_default.csv": head + "AFIRO,1,7,32,27,83,0,-464.75,1e-9,1e-9,0.002\nBLEND,1,11,83,74,491,0,-30.81,1e-9,1e-9,0.009\n",
                              "C/netlib_highs.csv": head + "AFIRO,1,10,32,27,83,0,-464.75,1e-9,1e-9,0.004\nBLEND,6,99,83,74,491,0,NaN,NaN,NaN,0.5\n",
                              "C/netlib_default.csv.meta.toml": meta, "C/netlib_highs.csv.meta.toml": meta})
        code, _, out = self.request("POST", f"/queue/api/jobs/{job['id']}/files?node=n&state=finished&host=n1", body,
                                    {"Authorization": "Bearer " + job["token"], "Content-Length": str(len(body))})
        self.assertEqual(code, 200, out)
        code, page = self.get("/madipm/", "alice")
        self.assertEqual(code, 200)
        self.assertIn(app.folder(j), page); self.assertIn("MadIPM benchmarks", page)
        code, page = self.get(f"/madipm/{app.folder(j)}/", "alice")
        self.assertEqual(code, 200)
        for part in ('class="table table-sm summary"', ">MadIPM</th>", ">HiGHS</th>", 'href="netlib.html"', "report.js"):
            self.assertIn(part, page)
        code, page = self.get(f"/madipm/{app.folder(j)}/netlib.html", "alice")
        self.assertEqual(code, 200)
        self.assertIn('<template class="caserows">', page); self.assertIn("BLEND", page); self.assertIn(">i</td>", page)
        self.assertIn("<h1>Workers</h1>", self.get(f"/madipm/{app.folder(j)}/workers.html", "alice")[1])
        code, made = self.call_api("POST", "/queue/api/reports", {"title": "MadIPM main", "project": "madipm", "runs": [job["id"]]}, token="tok-alice")
        self.assertEqual(code, 201, made)
        self.assertTrue(made["url"].endswith(f"/madipm/report-{made['id']}/"))
        code, page = self.get(f"/madipm/report-{made['id']}/", "alice")
        self.assertEqual(code, 200); self.assertIn(">HiGHS</th>", page)
        self.assertIn("/madipm/", self.request("GET", "/")[2].decode())                # on the landing page

    def test_madfuse_batches(self):
        """A job of batches: its table of times, whatever the columns, in place of a summary of instances."""
        self.cfg.uploads = os.path.join(self.dir, "up"); os.makedirs(self.cfg.uploads)
        code, job = self.call_api("POST", "/queue/api/jobs", {"project": "madfuse", "external": True, "master": True, "sets": "batch", "config": "madfuse_condensed,madfuse_shifted"}, token="tok-alice")
        self.assertEqual(code, 201, job)
        j = next(x for x in self.q.data["jobs"] if x["id"] == job["id"]); url = f"/madfuse/{app.folder(j)}/"
        def send(files, state="running"):
            body = self.make_tar(files)
            return self.request("POST", f"/queue/api/jobs/{job['id']}/files?node=n&state={state}&host=n1", body, {"Authorization": "Bearer " + job["token"], "Content-Length": str(len(body))})[0]
        self.assertEqual(send({"job.log": "x\n"}), 200)
        self.assertIn("No results yet", self.get(url, "alice")[1])
        self.assertEqual(send({"GPU_A/batch.csv": "case,instances,ms_per_instance\n<b>118,64,0.5\n1354,1024,9.25\n", "GPU_A/batch.txt": "raw\n",
                               "GPU_A/batch.csv.meta.toml": 'device = "cuda"\nhost = "n1"\ngpu_name = "GPU A"\ncuda_runtime = "12.9"\n'}, "finished"), 200)
        code, page = self.get(url, "alice")
        self.assertEqual(code, 200)
        for text in ("Batches: GPU A", "GPU A, CUDA 12.9", ">ms per instance</th>", "<td>9.25</td>", "&lt;b&gt;118"):
            self.assertIn(text, page)
        self.assertNotIn("No results yet", page); self.assertNotIn("<b>118", page)
        self.assertEqual(self.get(url + "data/GPU_A/batch.txt", "alice")[0], 200)
        self.assertNotIn("9.25", self.get(url)[1])                                  # signed out
        code, made = self.call_api("POST", "/queue/api/reports", {"title": "t", "project": "madfuse", "runs": [{"job": job["id"], "config": "madfuse_condensed", "label": "main"}]}, token="tok-alice")
        self.assertEqual(code, 201, made); self.assertIn("<td>9.25</td>", self.get(f"/madfuse/report-{made['id']}/", "alice")[1])

    def test_one_table_over_devices(self):
        """A report whose columns ran on different machines has one table of them; MadFuse's only, and not if a column has two machines."""
        def run(name, machines, config, t, **meta):
            root = os.path.join(self.dir, name)
            for m in machines:
                os.makedirs(os.path.join(root, m)); base = os.path.join(root, m, f"cops_{config}.csv")
                open(base, "w").write("case,status,iters,nvar,ncon,nnzj,nnzh,obj,primal_feas,t_total\n" + "".join(f"{c},1,9,2,1,3,3,1.0,1e-9,{t}\n" for c in "ab"))
                open(base + ".meta.toml", "w").write("".join(f"{k} = {json.dumps(v)}\n" for k, v in meta.items()))
            return root
        cpu = run("c", ["CPU_A"], "custom-1", 20.0, device="cpu", cpu_model="CPU A", threads=1, workers=16, host="n1")
        gpu = run("g", ["GPU_B"], "madfuse_shifted", 5.0, device="cuda", cpu_model="CPU B", gpu_name="GPU B", cuda_runtime="12.9", workers=1, host="n2")
        two = run("t", ["GPU_B", "GPU_C"], "madfuse_shifted", 5.0, device="cuda", gpu_name="GPU B", host="n3")
        page = lambda roots, together=True: app.solverpages.summary_page(made(roots, together))
        made = lambda roots, together=True: app.solverpages.Columns(roots, (), app.SIDES["madfuse"].apart, {"custom-1": "madfuse_shifted_1"}, True, ("condensed", "shifted"), (), 1 << 18, together)
        both = [("1 thread", cpu, "custom-1"), ("GPU", gpu, "madfuse_shifted")]
        one = page(both)
        self.assertEqual(one.count('<table class="table table-sm summary">'), 1); self.assertEqual(one.count("<h2>"), 1)
        for text in ("<h2>All devices</h2>", "1 thread: n1, CPU A, 1 thread a solve, 16 problems at a time", "GPU: n2, CPU B, GPU B, CUDA 12.9", "<td>20.00</td><td>1.00</td>", "<td>5.00</td><td>0.25</td>", "1 thread of CPU A"):
            self.assertIn(text, one)
        self.assertEqual(page(both, False).count("<h2>"), 2)                            # other packages: a table for each machine
        self.assertEqual(made([both[0], ("T", two, "madfuse_shifted")]).machines, ["CPU_A", "GPU_B", "GPU_C"])
        self.assertIn(">1 thread<", app.solverpages.set_page(made(both), "cops"))
        self.assertIn("\n4.0,1.000000,1.000000", app.solverpages.profile_file(made(both), "profiles/All_devices/all/time-all.csv"))
        self.assertIsNone(app.solverpages.profile_file(made(both), "profiles/CPU_A/all/time-all.csv"))
        self.assertEqual(made([both[1], ("new", os.path.join(self.dir, "none"), "madfuse_shifted")]).machines, ["GPU_B"])
        many = made([(f"c{i}", gpu, "madfuse_shifted") for i in range(6)])
        self.assertEqual(len(set(app.solverpages.lines_of(many, list(range(6))).values())), 6)      # each curve can be told apart
        self.assertFalse({c for c, _ in app.solverpages.lines_of(many, list(range(6))).values()} & {"var(--s1)", "var(--s2)", "var(--s6)"})     # the blue, orange and green of the solvers
        self.assertTrue(app.SIDES["madfuse"].together); self.assertFalse(app.SIDES["madipm"].together)

    def test_curves_are_named_for_the_readers_colors(self):
        """Each curve and legend entry carries its column's name, by which report.js keeps the reader's color; a name is escaped."""
        root = os.path.join(self.dir, "r", "GPU"); os.makedirs(root)
        for config in ("madfuse_condensed", "madfuse_shifted"):
            open(os.path.join(root, f"cops_{config}.csv"), "w").write("case,status,iters,nvar,ncon,nnzj,nnzh,obj,primal_feas,t_total\na,1,9,2,1,3,3,1.0,1e-9,2.0\n")
        run = os.path.dirname(root)
        cols = app.solverpages.Columns([('"><x>', run, "madfuse_condensed"), ("other", run, "madfuse_shifted")])
        page = app.solverpages.summary_page(cols)
        name = 'data-col="&quot;&gt;&lt;x&gt;"'
        self.assertIn('<span class="key" ' + name, page)
        self.assertEqual(page.count(name), 1 + page.count("<svg viewBox=\"0 0 460"))       # the legend, and its curve in every plot
        self.assertNotIn("<x>", page)
        self.assertEqual({c for c, _ in app.solverpages.lines_of(cols, [0, 1]).values()}, {"#2a78d6"})       # the default stays one color a solver

    def test_madfuse_jobs_and_pages(self):
        """MadFuse's benchmark: on GPUs alone, several configurations of the solver with MadNLP beside them,
        refusals marked and not tried again, and nothing but the name where anyone may read."""
        self.cfg.uploads = os.path.join(self.dir, "up"); os.makedirs(self.cfg.uploads)
        post = lambda data: self.call_api("POST", "/queue/api/jobs", {"project": "madfuse", "external": True, "master": True} | data, token="tok-alice")
        for bad in ({"devices": "cpu,cuda"}, {"devices": "cuda,amdgpu"}, {"config": "highs"}, {"sets": "netlib"}, {"options": "tol"}, {"options": "tol=1,tol=2"}, {"config": "tuned"}):
            self.assertEqual(post(bad)[0], 400, bad)
        code, host = post({"devices": "cpu", "sets": "mittelmann", "options": "system=augmented,threads=1"}); self.assertEqual(code, 201, host)     # when asked
        self.assertEqual(next(x for x in self.q.data["jobs"] if x["id"] == host["id"])["devices"], "cpu")
        code, new = post({}); self.assertEqual(code, 201, new)
        first = next(x for x in self.q.data["jobs"] if x["id"] == new["id"])
        self.assertEqual(first["devices"], "cuda")
        self.assertEqual((first["config"], first["sets"], app.repo_of(self.cfg, first)), ("madfuse_condensed", "acopf,cops,mittelmann,cutest", "madsuite-org/madfuse"))
        # configurations of older jobs, which no new job can have, and the repository they were of
        side = app.SIDES["madfuse"]; was = side.configs; self.addCleanup(setattr, side, "configs", was)
        self.assertEqual([post({"config": c})[0] for c in ("madnlp", "madnlp_condensed_preset", "madfuse_condensed,madnlp")], [400] * 3)
        self.assertEqual(post({"sets": "quick", "config": "madfuse_condensed,madfuse_shifted"})[0], 201)
        side.configs = was | {"default", "tuned", "shifted", "condensed", "madnlp", "madnlp_condensed", "madnlp_condensed_preset", "madnlp_shifted"}
        code, named = post({"sets": "mittelmann"}); self.assertEqual(code, 201, named)          # a set run only when named
        self.assertEqual(next(x for x in self.q.data["jobs"] if x["id"] == named["id"])["sets"], "mittelmann")
        self.assertEqual(post({"sets": "cutest"})[0], 201)
        self.assertEqual(post({"config": "default,condensed,shifted,madnlp"})[0], 201)
        code, job = post({"config": "default,tuned,madnlp,condensed", "options": "", "devices": "cuda", "sets": "acopf,cops"})
        self.assertEqual(code, 201, job)
        j = next(x for x in self.q.data["jobs"] if x["id"] == job["id"])
        self.assertEqual((j["devices"], j["sets"], j["config"]), ("cuda", "acopf,cops", "default,tuned,madnlp,condensed"))
        j.pop("repo"); self.assertEqual(app.repo_of(self.cfg, j), "madsuite-org/MadFuse.jl")
        self.assertIn("madsuite-org/MadFuse.jl/commit/", app.job_details(self.cfg, j))
        self.assertTrue(app.folder(j).startswith("fuse-x"))
        # its workers page, from the start and with a node setting up
        self.assertIn("<h1>Workers</h1>", self.get(f"/madfuse/{app.folder(j)}/workers.html", "alice")[1])
        body = self.make_tar({"job.log": "setting up\n", "nodes/n.log": "setting up\n"})
        self.request("POST", f"/queue/api/jobs/{job['id']}/files?node=n&state=setup&host=node7", body,
                     {"Authorization": "Bearer " + job["token"], "Content-Length": str(len(body))})
        page = self.get(f"/madfuse/{app.folder(j)}/workers.html", "alice")[1]
        self.assertIn("node7", page); self.assertIn("setting up", page)
        head = "case,status,iters,nvar,ncon,nnzj,nnzh,obj,primal_feas,dual_feas,t_total\n"
        files = {}
        for config, row in (("default", "henon_10,-102,0,81,0,0,900,NaN,NaN,NaN,NaN"), ("tuned", "henon_10,1,9,81,0,0,900,7.2,1e-9,1e-9,0.1"),
                            ("madnlp", "henon_10,1,9,81,0,0,900,7.2,1e-9,1e-9,0.2"), ("condensed", "henon_10,1,9,81,0,0,900,7.2,1e-9,1e-9,0.15")):
            files[f"G/cops_{config}.csv"] = head + row + "\n"
            files[f"G/cops_{config}.csv.meta.toml"] = 'device = "cuda"\nhost = "n1"\ngpu_name = "GPU"\n'
        body = self.make_tar(files)
        code, _, out = self.request("POST", f"/queue/api/jobs/{job['id']}/files?node=n&state=running&host=n1", body,
                                    {"Authorization": "Bearer " + job["token"], "Content-Length": str(len(body))})
        self.assertEqual(code, 200, out)
        self.assertFalse(j.get("failed_on"))                                       # a refusal is no machine's failure
        page = self.get(f"/madfuse/{app.folder(j)}/", "alice")[1]
        for name in ("MadFuse", "MadFuse (tuned)", "MadNLP", "MadNLP (condensed)"):
            self.assertIn(f">{name}</th>", page)
        page = self.get(f"/madfuse/{app.folder(j)}/cops.html", "alice")[1]
        self.assertIn('<td class="l fail" title="status -102">r</td>', page); self.assertIn("r refused", page)
        code, made = self.call_api("POST", "/queue/api/reports", {"title": "t", "project": "madfuse", "runs": [{"job": job["id"], "label": "main"}, {"job": job["id"], "label": "again"}]}, token="tok-alice")
        self.assertEqual(code, 201, made)
        page = self.get(f"/madfuse/report-{made['id']}/", "alice")[1]
        for name in ("main", "main (tuned)", "again", "again (tuned)", "MadNLP", "MadNLP (condensed)"):   # each reference once
            self.assertEqual(page.count(f">{name}</th>"), 1, name)
        # all of a page's columns are one table, as MadNLP's (Sungho)
        for path in ("", "cops.html"):
            tables = self.get(f"/madfuse/{app.folder(j)}/{path}", "alice")[1].replace('<table class="table table-sm curves"', "").split("<table")[1:]
            self.assertEqual([[n for n in ("MadFuse", "MadFuse (tuned)", "MadNLP", "MadNLP (condensed)") if f">{n}</th>" in t] for t in tables],
                             [["MadFuse", "MadFuse (tuned)", "MadNLP", "MadNLP (condensed)"]], path)
        # a column is one configuration of a run, chosen when the report is made or on its page
        report = lambda runs: self.call_api("POST", "/queue/api/reports", {"title": "t", "project": "madfuse", "runs": runs}, token="tok-alice")
        self.assertEqual(report([{"job": job["id"], "config": "nope"}])[0], 400)
        self.assertEqual(report([{"job": job["id"], "config": "tuned"}, {"job": job["id"], "config": "tuned"}])[0], 400)    # one label twice
        code, one = report([{"job": job["id"], "config": "tuned", "label": "new"}, {"job": job["id"], "config": "madnlp"}])
        self.assertEqual((code, [(c["config"], c["label"]) for c in one["runs"]]), (201, [("tuned", "new"), ("madnlp", "MadNLP")]), one)
        url = f"/madfuse/report-{one['id']}/"
        heads = lambda: re.findall(r">([^<>]+)</th>", self.get(url, "alice")[1])
        page = self.get(url, "alice")[1]
        self.assertIn(">new</th>", page); self.assertIn(">MadNLP</th>", page); self.assertNotIn("MadNLP (condensed)</th>", page)
        self.assertIn("Add column", page)
        self.assertIn(f'<option value="{job["id"]}:condensed">', page); self.assertNotIn(f'<option value="{job["id"]}:tuned">', page)
        def change(**form):
            token = app.sign(self.cfg, "csrf|alice")
            body = urllib.parse.urlencode({"csrf": token, "report": one["id"], **form}).encode()
            return self.request("POST", "/queue/report-columns", body, {"Cookie": f"s={app.new_session(self.cfg, 'alice')}",
                                "Content-Type": "application/x-www-form-urlencoded", "Content-Length": str(len(body))})
        code, headers, _ = change(add=f"{job['id']}:condensed")
        self.assertEqual((code, dict(headers).get("Location")), (303, "https://x" + url))
        self.assertIn("MadNLP (condensed)", heads())
        self.assertEqual(change(add=f"{job['id']}:condensed")[0], 400)              # there already
        self.assertEqual(change(remove=f"{job['id']}:madnlp")[0], 303)
        self.assertNotIn("MadNLP", heads()); self.assertIn("new", heads())
        # a benchmark run as two jobs is one table, a row for each set of both (Sungho)
        code, other = post({"config": "default,tuned,madnlp,condensed", "sets": "cutest"}); self.assertEqual(code, 201, other)
        files = {f"G/cutest_{c}.csv{x}": t for c in ("default", "tuned", "madnlp", "condensed")
                 for x, t in (("", head + "HS6,1,9,2,1,0,900,0,1e-9,1e-9,0.1\n"), (".meta.toml", 'device = "cuda"\nhost = "n2"\n'))}
        body = self.make_tar(files)
        self.assertEqual(self.request("POST", f"/queue/api/jobs/{other['id']}/files?node=n&state=running&host=n2", body,
                                      {"Authorization": "Bearer " + other["token"], "Content-Length": str(len(body))})[0], 200)
        self.assertEqual(report([{"job": job["id"], "config": "tuned", "label": "x"}, {"job": other["id"], "config": "default", "label": "x"}])[0], 400)
        code, both = report([{"job": job["id"], "label": "all"}, {"job": other["id"], "label": "all"}]); self.assertEqual(code, 201, both)
        page = self.get(f"/madfuse/report-{both['id']}/", "alice")[1]
        for name in ("all", "all (tuned)", "MadNLP", "MadNLP (condensed)"):
            self.assertEqual(page.count(f">{name}</th>"), 1, name)
        self.assertEqual([re.findall(r'<tr><td><a href="([a-z]+)\.html">', t) for t in page.replace('<table class="table table-sm curves"', "").split("<table")[1:]], [["cops", "cutest"]])
        self.assertEqual(page.count("Take this column away"), 4)
        self.assertIn("HS6", self.get(f"/madfuse/report-{both['id']}/cutest.html", "alice")[1])
        one_, one = one, both
        self.assertEqual(change(remove=f"{job['id']}:tuned")[0], 303)               # with both runs of it
        one = one_
        self.assertNotIn("all (tuned)", self.get(f"/madfuse/report-{both['id']}/", "alice")[1])
        # configurations named by solver and KKT system are the same as those of the former names
        names = ["madfuse_condensed", "madfuse_shifted", "madfuse_shifted_b", "madnlp_condensed", "madnlp_shifted"]
        code, new = post({"config": ",".join(names), "sets": "mittelmann"}); self.assertEqual(code, 201, new)
        files = {f"G/mittelmann_{c}.csv{x}": t for c in names
                 for x, t in (("", head + "arki0003,1,9,2,1,0,900,0,1e-9,1e-9,0.1\n"), (".meta.toml", 'device = "cuda"\nhost = "n2"\n'))}
        body = self.make_tar(files)
        self.assertEqual(self.request("POST", f"/queue/api/jobs/{new['id']}/files?node=n&state=running&host=n2", body,
                                      {"Authorization": "Bearer " + new["token"], "Content-Length": str(len(body))})[0], 200)
        heads_of = lambda page: [[h for h in re.findall(r">([^<>]+)</th>", t) if h.startswith(("Mad", "x", "ref"))] for t in page.split("<table")[1:] if "curves" not in t[:60]]
        folder_ = app.folder(next(x for x in self.q.data["jobs"] if x["id"] == new["id"]))
        self.assertEqual(heads_of(self.get(f"/madfuse/{folder_}/", "alice")[1]),
                         [["MadFuse (condensed)", "MadFuse (shifted)", "MadFuse (shifted b)", "MadNLP (condensed)", "MadNLP (shifted)"]])
        # another version of the solver is in the tables of its KKT systems
        code, other = post({"config": "madfuseb_condensed,madfuseb_shifted", "sets": "mittelmann"}); self.assertEqual(code, 201, other)
        body = self.make_tar({k.replace("madfuse_", "madfuseb_"): t for k, t in files.items() if "madfuse_" in k and "shifted_b" not in k})
        self.assertEqual(self.request("POST", f"/queue/api/jobs/{other['id']}/files?node=n&state=running&host=n2", body,
                                      {"Authorization": "Bearer " + other["token"], "Content-Length": str(len(body))})[0], 200)
        folder_ = app.folder(next(x for x in self.q.data["jobs"] if x["id"] == other["id"]))
        self.assertEqual(heads_of(self.get(f"/madfuse/{folder_}/", "alice")[1]), [["MadFuse (b condensed)", "MadFuse (b shifted)"]])
        code, mixed = report([{"job": other["id"], "config": f"madfuseb_{c}", "label": f"x ({c})"} for c in ("condensed", "shifted")] +
                             [{"job": new["id"], "config": f"madnlp_{c}", "label": f"ref ({c})"} for c in ("condensed", "shifted")])
        self.assertEqual(code, 201, mixed)
        self.assertEqual([re.findall(r">((?:x|ref) \([^<]+)</th>", t) for t in self.get(f"/madfuse/report-{mixed['id']}/", "alice")[1].replace('<table class="table table-sm curves"', "").split("<table")[1:]],
                         [["x (condensed)", "x (shifted)", "ref (condensed)", "ref (shifted)"]])
        # each ratio is to the first column of the same KKT system, never across them (Sungho)
        cols_ = app.solverpages.Columns([(c, "", c) for c in ("madfuseb_condensed", "madfuseb_shifted", "madnlp_condensed", "madnlp_shifted", "other")], (), app.SIDES["madfuse"].apart)
        self.assertEqual([cols_.group(i) for i in range(5)], [0, 1, 0, 1, -1])
        slow = lambda t: {"P": {"status": "1", "t_total": str(t)}}
        cols_.sets, cols_.res = ["cops"], {"": {"G": {("cops", c): slow(t) for (_, _, c), t in zip(cols_.cols, (1, 10, 2, 30, 5))}}}
        self.assertEqual(re.findall(r"<td>([0-9.]+)</td>(?=<td class=.g|</tr>)", app.solverpages.summary_table(cols_, "G")), ["1.00", "1.00", "2.00", "3.00", "1.00"])
        # the last row is over all sets, of the instances every column has (Sungho judges on the count solved)
        cols_.sets, G = ["cops", "cutest", "lone"], cols_.res[""]["G"]
        for n, (_, _, c) in enumerate(cols_.cols):
            G[("cutest", c)] = {"Q": {"status": "1", "t_total": "0"}, "R": {"status": "4" if n == 1 else "2", "t_total": "0"}, **({"only": {"status": "1", "t_total": "0"}} if n == 0 else {})}
        G[("lone", "other")] = {"Z": {"status": "1", "t_total": "1"}}
        last = lambda: re.findall(r"<tr[^>]*>.*?</tr>", app.solverpages.summary_table(cols_, "G"))[-1]
        self.assertNotIn("<td>all</td>", last()); cols_.total = True
        self.assertIn("<td>all</td><td>3/4</td>", last()); self.assertEqual(re.findall(r'class="g">(\d+)', last()), ["3", "2", "3", "3", "3"])
        self.assertIn('<td class="g">3</td><td>0.32</td><td>1.00</td>', last())       # (11 * 10 * 10)^(1/3) - 10
        self.assertIn("<td>all</td>", self.get(f"/madfuse/report-{both['id']}/", "alice")[1])
        # performance profiles (Sungho): of each KKT system and of all, over the instances every column has
        S = app.solverpages; row = lambda st, t, it: {"status": str(st), "t_total": str(t), "iters": str(it)}
        prof = S.Columns([(f"c{k}", "", c) for k, c in enumerate(("madfuse_condensed", "madnlp_condensed", "madfuse_shifted", "madnlp_shifted"))], (), app.SIDES["madfuse"].apart, kinds=("condensed", "shifted"))
        prof.sets, prof.machines = ["cops"], ["G"]
        prof.res = {"": {"G": {("cops", "madfuse_condensed"): {"a": row(1, 1, 10), "b": row(2, 4, 0), "c": row(5, 1, 1), "d": row(6, 1, 1), "extra": row(1, 1, 1)},
                               ("cops", "madnlp_condensed"): {"a": row(1, 3, 10), "b": row(1, 2, 3), "c": row(1, 9, 5), "d": row(-1, 1, 1)},
                               ("cops", "madfuse_shifted"): {k: row(1, 1, 1) for k in "abcd"}, ("cops", "madnlp_shifted"): {k: row(1, 1.5, 1) for k in "abcd"}}}}
        n, found = S.profiles(prof, "G", ["cops"]); got = {k: r for k, _, _, r, _ in found}
        self.assertEqual((n, list(got)), (4, ["time-condensed", "iterations-condensed", "time-shifted", "iterations-shifted", "time-all", "iterations-all"]))
        self.assertEqual(got["time-condensed"], [[1, 2], [1, 1, 3]])                 # c by one alone, d by none: still of the 4
        self.assertEqual(got["iterations-condensed"], [[1, 1], [1, 1, 3]])           # a tie is best for both, no iteration counts as one
        self.assertEqual(got["time-all"][0], [1, 4])                                 # the best of all four
        self.assertEqual(S.profile_file(prof, "profiles/G/all/time-condensed.csv"), "tau,c0,c1\n1.0,0.250000,0.500000\n2.0,0.500000,0.500000\n3.0,0.500000,0.750000\n")
        self.assertEqual([S.profile_file(prof, p) for p in ("profiles/H/all/time-all.csv", "profiles/G/cutest/time-all.csv", "profiles/G/all/time-x.csv", "profiles/../all/time-all.csv")], [None] * 4)
        # a reference that ran on another machine (Sungho): beside the others on theirs, in every plot, without a ratio, and not on other instances
        both_ = os.path.join(self.dir, "both"); ours, ipopt = os.path.join(both_, "fuse"), os.path.join(both_, "ip")
        def results_(root, machine, config, meta, **rows):
            os.makedirs(os.path.join(root, machine), exist_ok=True)
            with open(os.path.join(root, machine, f"cops_{config}.csv"), "w") as f:
                f.write("case,status,iters,nvar,ncon,nnzj,nnzh,t_total\n" + "".join(",".join([k, *map(str, r)]) + "\n" for k, r in rows.items()))
            open(os.path.join(root, machine, f"cops_{config}.csv.meta.toml"), "w").write("".join(f'{k} = "{v}"\n' for k, v in meta.items()))
        gpu = {"gpu_name": "NVIDIA RTX PRO 6000 Blackwell Server Edition", "blas_threads": "1", "hsl_version": "none"}
        results_(ours, "G", "madfuse_shifted", {**gpu, "config": "madfuse_shifted", "instances_commit": "7f8fe85bb8ad"}, a=(1, 5, 2, 1, 3, 3, 1), b=(1, 5, 9, 1, 90, 20, 2), c=(1, 5, 2, 1, 3, 3, 1))
        results_(ours, "G", "madnlp", {**gpu, "config": "madnlp", "pkg_ExaModels": "0.15.1"}, a=(1, 5, 2, 1, 3, 3, 4), b=(6, 5, 9, 1, 90, 20, 2), c=(1, 5, 2, 1, 3, 3, 1))
        os.makedirs(os.path.join(ours, "G", "logs", "cops")); open(os.path.join(ours, "G", "logs", "cops", "a__madnlp.txt"), "w").write("This is MadNLP version v0.12.1, running with cuDSS v1.0.0 (scaled)\n")
        results_(ipopt, "C", "ipopt", {"cpu_model": "AMD EPYC 9575F 64-Core Processor", "blas_threads": "1", "hsl_version": "2025.7.21", "ipopt_version": "3.14.19", "pkg_CNLPLib": "0.4.0", "config": "ipopt"},
                 a=(1, 5, 2, 1, 4, 4, 0.5), b=(1, 5, 9, 1, 90, 20, 8), c=(1, 5, 3, 1, 3, 3, 1))
        fuse = app.SIDES["madfuse"]
        C_ = S.Columns([("F (shifted)", ours, "madfuse_shifted"), ("N (shifted)", ours, "madnlp"), ("Ipopt", ipopt, "ipopt")], (), fuse.apart, fuse.renamed, kinds=fuse.kinds, refs=fuse.refs, large=100)
        self.assertEqual((C_.machines, C_.common("G", "cops"), C_.left_out), (["G"], ["a", "b"], {"cops": {"c"}}))
        got = {k: (r, n) for k, _, _, r, n in S.profiles(C_, "G", ["cops"])[1]}
        self.assertEqual(got, {"time-all": ([[1, 2], [8], [1, 4]], 2), "time-large-all": ([[1], [], [4]], 1), "iterations-all": ([[1, 1], [1], [1, 1]], 2)})
        self.assertEqual([S.description(S.describe(C_, i, "G")) for i in range(3)], ["MadFuse models 7f8fe85b + F (shifted) + its own LDLᵀ, RTX PRO 6000", "ExaModels 0.15.1 + N (shifted) + cuDSS 1.0.0, RTX PRO 6000",
                         "ExaModels, compiled (CNLPLib 0.4.0) + Ipopt 3.14.19 + MA57 (HSL 2025.7.21), 1 thread of AMD EPYC 9575F"])
        self.assertTrue(S.profile_file(C_, "profiles/G/all/time-large-all.csv").startswith('tau,"MadFuse models'))
        text = S.summary_page(C_); self.assertEqual(text.count("<th>×</th>"), 2); self.assertIn("c (cops)", text); self.assertIn("a reference for every column", text)
        alone = S.Columns([("Ipopt", ipopt, "ipopt")], (), refs=("ipopt",)); self.assertEqual((alone.machines, alone.refs), (["C"], []))
        # a report takes it from a job of MadNLP's, which is no run of MadFuse's
        shutil.copytree(ipopt, os.path.join(self.cfg.uploads, "run-x77-abc")); os.makedirs(os.path.join(self.cfg.uploads, "run-x78-abc"))
        withref, why = app.add_report(self.cfg, self.q, fuse, "with Ipopt", [{"job": new["id"], "config": "madfuse_shifted", "label": "x"}, {"job": 77, "label": "Ipopt"}], "alice"); self.assertIsNone(why)
        self.assertIn("Ipopt", self.get(f"/madfuse/report-{withref}/", "alice")[1]); self.assertIn('href="/madnlp/run-x77-abc/">job 77', self.get(f"/madfuse/report-{withref}/", "alice")[1].replace(self.cfg.reports, "/madnlp"))
        self.assertIsNotNone(app.add_report(self.cfg, self.q, fuse, "no", [{"job": 78}], "alice")[1]); self.assertEqual(self.get("/madfuse/run-x77-abc/", "alice")[0], 404)
        self.assertIn('value="77"', self.get("/madfuse/", "alice")[1]); self.assertNotIn(77, app.side_jobs(self.cfg, self.q, fuse))
        one_ = S.Columns([("only", "", "madfuse_condensed")], ()); one_.res, one_.sets = prof.res, ["cops"]; self.assertEqual(S.profiles_section(one_, "G", ["cops"], "all"), "")
        page = self.get(f"/madfuse/{folder_}/", "alice")[1]; self.assertIn("Performance profiles", page)
        link = re.search(r'href="(profiles/G/all/time-all\.csv)"', page)[1]
        self.assertTrue(self.get(f"/madfuse/{folder_}/{link}", "alice")[1].startswith("tau,MadFuse (b condensed) + its own Cholesky"))
        self.assertEqual(self.get(f"/madfuse/{folder_}/{link}", "olga")[0], 403); self.assertEqual(self.get(f"/madfuse/{folder_}/{link}x", "alice")[0], 404)
        self.assertIn("profiles/G/mittelmann/time-all.csv", self.get(f"/madfuse/{folder_}/mittelmann.html", "alice")[1])
        # a report made on the dashboard from the runs ticked there: any number of them
        self.assertIn(f'name="run" style="width:auto;margin:0" value="{new["id"]}:madfuse_shifted"', self.get("/madfuse/", "alice")[1])
        def ticked(user, title, *runs):
            body = urllib.parse.urlencode([("csrf", app.sign(self.cfg, "csrf|" + user)), ("project", "madfuse"), ("title", title), *(("run", r) for r in runs)]).encode()
            code, headers, _ = self.request("POST", "/queue/new-report", body, {"Cookie": f"s={app.new_session(self.cfg, user)}",
                                            "Content-Type": "application/x-www-form-urlencoded", "Content-Length": str(len(body))})
            return code, dict(headers).get("Location", "")
        every = [f"{new['id']}:{c}" for c in names] + [f"{other['id']}:madfuseb_condensed"]
        code, where = ticked("alice", "several", *every)
        self.assertEqual(code, 303, where)
        self.assertEqual(len(heads_of(self.get(where.removeprefix("https://x"), "alice")[1])), 1)
        made_ = app.load_reports(self.cfg)["reports"][where.rstrip("/").rsplit("-", 1)[1]]
        self.assertEqual([c["config"] for c in made_["runs"]], names[:3] + ["madfuseb_condensed"] + names[3:])       # MadNLP's last
        self.assertEqual([ticked("alice", "several")[0], ticked("alice", "", *every)[0], ticked("alice", "x", "9999999:nope")[0], ticked("alice", "x", "nope")[0], ticked("olga", "x", *every)[0]], [400] * 5)
        code, mixed = report([{"job": new["id"], "config": "madfuse_condensed", "label": "x"}, {"job": job["id"], "config": "default", "label": "x"},
                              {"job": job["id"], "config": "condensed", "label": "ref"}, {"job": new["id"], "config": "madnlp_condensed", "label": "ref"}])
        self.assertEqual(code, 201, mixed)
        page = self.get(f"/madfuse/report-{mixed['id']}/", "alice")[1]
        self.assertEqual(heads_of(page), [["x", "ref"]])                            # one table, a row for each set of either
        self.assertEqual(re.findall(r'<tr><td><a href="([a-z]+)\.html">.*?</td><td>(\d+/\d+)</td><td class="g">(\d)</td>.*?<td class="g">(\d)</td>', page),
                         [("cops", "1/1", "0", "1"), ("mittelmann", "1/1", "1", "1")])
        self.assertEqual(report([{"job": new["id"], "config": "madfuse_condensed", "label": "x"}, {"job": job["id"], "config": "madnlp", "label": "x"}])[0], 400)
        self.assertEqual([post({"config": c})[0] for c in ("madfuse", "other_shifted", "madfuse_shifted_B", "madfuseb_other", "xmadfuse_shifted")], [400] * 5)
        # solver options: a configuration named by a hash of them, in the tables of their system; a set whose name has another's in it
        code, own = post({"options": "system=augmented,mu_init=0.01", "sets": "acopf_api,acopf"}); self.assertEqual(code, 201, own)
        j_ = next(x for x in self.q.data["jobs"] if x["id"] == own["id"])
        self.assertEqual((j_["config"], app.options_config("mu_init=0.01, system=augmented".replace(" ", ""))), ("custom-" + hashlib.sha1(b"mu_init=0.01,system=augmented").hexdigest()[:8],) * 2)
        meta_ = 'device = "cuda"\nhost = "n2"\n'
        body = self.make_tar({f"G/{s_}_{j_['config']}.csv{x}": t for s_ in ("acopf", "acopf_api") for x, t in (("", head + f"{s_}_1,1,9,2,1,0,900,0,1e-9,1e-9,0.1\n"), (".meta.toml", meta_))})
        self.assertEqual(self.request("POST", f"/queue/api/jobs/{own['id']}/files?node=n&state=running&host=n2", body,
                                      {"Authorization": "Bearer " + own["token"], "Content-Length": str(len(body))})[0], 200)
        page = self.get(f"/madfuse/{app.folder(j_)}/", "alice")[1]
        self.assertEqual(sorted(re.findall(r'<tr><td><a href="([a-z_]+)\.html">.*?</td><td>(\d+/\d+)</td>', page)), [("acopf", "1/1"), ("acopf_api", "1/1")])
        self.assertIn("acopf_api_1", self.get(f"/madfuse/{app.folder(j_)}/acopf_api.html", "alice")[1])
        code, mixed = report([{"job": own["id"], "label": "opts"}, {"job": new["id"], "config": "madnlp_shifted", "label": "ref"}, {"job": new["id"], "config": "madnlp_condensed", "label": "cond"}])
        self.assertEqual(code, 201, mixed)
        self.assertEqual([re.findall(r">(opts|ref|cond)[^<]*</th>", t) for t in self.get(f"/madfuse/report-{mixed['id']}/", "alice")[1].replace('<table class="table table-sm curves"', "").split("<table")[1:]], [["opts", "ref", "cond"]])
        # a run on another card, in a report: beside the others, its card named under the heading
        code, amd = post({"config": "madfuse_condensed", "sets": "mittelmann", "devices": "amdgpu"}); self.assertEqual(code, 201, amd)
        j_ = next(x for x in self.q.data["jobs"] if x["id"] == amd["id"]); self.assertEqual(j_["devices"], "amdgpu")
        body = self.make_tar({"R/mittelmann_madfuse_condensed.csv": files["G/mittelmann_madfuse_condensed.csv"],
                              "R/mittelmann_madfuse_condensed.csv.meta.toml": 'device = "amdgpu"\nhost = "n3"\ngpu_name = "Card"\nrocm_runtime = "6.0"\ninstances_commit = "0123456789abcdef0123456789abcdef01234567"\n'})
        self.assertEqual(self.request("POST", f"/queue/api/jobs/{amd['id']}/files?node=n&state=running&host=n3", body,
                                      {"Authorization": "Bearer " + amd["token"], "Content-Length": str(len(body))})[0], 200)
        # its nodes are handed instances as any others
        for what, more in (("claim", {"set": "mittelmann", "case": "qap15", "configs": ["madfuse_condensed"]}), ("retry", {})):
            raw = json.dumps({"node": "n", "device": "amdgpu"} | more).encode()
            code, _, data = self.request("POST", f"/queue/api/jobs/{amd['id']}/{what}", raw, {"Authorization": "Bearer " + amd["token"], "Content-Length": str(len(raw))})
            self.assertEqual(code, 200, data)
            self.assertEqual(json.loads(data).get("todo", ["madfuse_condensed"]), ["madfuse_condensed"])
        code, mixed = report([{"job": new["id"], "config": "madfuse_condensed", "label": "x"}, {"job": amd["id"], "config": "madfuse_condensed", "label": "y"}]); self.assertEqual(code, 201, mixed)
        page = self.get(f"/madfuse/report-{mixed['id']}/", "alice")[1]
        self.assertIn("both solvers use the augmented system", page)
        self.assertRegex(page, r"y: [^<]*Card, ROCm 6\.0, instances 01234567"); self.assertNotRegex(page, r"y: [^<]*CUDA")
        self.assertEqual([re.findall(r">(x|y)</th>", t) for t in page.split("<h2>")[1:2]], [["x", "y"]])
        self.assertIn("AMD GPU", app.job_details(self.cfg, j_))
        # a run of a single configuration shares a column too
        code, single = post({"config": "madfuse_condensed", "sets": "mittelmann"}); self.assertEqual(code, 201, single)
        body = self.make_tar({k: t for k, t in files.items() if "madfuse_condensed" in k})
        self.assertEqual(self.request("POST", f"/queue/api/jobs/{single['id']}/files?node=n&state=running&host=n2", body,
                                      {"Authorization": "Bearer " + single["token"], "Content-Length": str(len(body))})[0], 200)
        code, mixed = report([{"job": single["id"], "config": "madfuse_condensed", "label": "x"}, {"job": job["id"], "config": "default", "label": "x"}]); self.assertEqual(code, 201, mixed)
        self.assertEqual(heads_of(self.get(f"/madfuse/report-{mixed['id']}/", "alice")[1]), [["x"]])
        # a run that has left the queue's list still opens, alone and in reports, and can be a column
        kept, name = list(self.q.data["jobs"]), app.folder(j)
        self.q.data["jobs"] = [x for x in kept if x["id"] != job["id"]]
        for path in (url, f"/madfuse/report-{made['id']}/", f"/madfuse/{name}/", f"/madfuse/{name}/cops.html"):
            code, page = self.get(path, "alice")
            self.assertEqual(code, 200, path); self.assertIn("MadNLP (condensed)", page)
        self.assertEqual(change(add=f"{job['id']}:default", name="old")[0], 303)
        self.assertIn("old", heads())
        self.assertIn(name, self.get("/madfuse/", "alice")[1])
        self.q.data["jobs"] = kept
        self.assertIn("MadFuse benchmarks", self.get("/madfuse/", "alice")[1])
        # its repository is private: anyone may read its name, and no page of it
        for page in (self.request("GET", "/")[2].decode(), self.get("/queue/help", "alice")[1]):
            self.assertIn("/madfuse/", page); self.assertNotIn("MadFuse.jl", page)
        for path in ("/madfuse/", f"/madfuse/{app.folder(j)}/", f"/madfuse/{app.folder(j)}/data/", f"/madfuse/report-{made['id']}/"):
            page = self.request("GET", path)[2].decode()
            self.assertIn("Sign in with GitHub", page); self.assertNotIn(app.folder(j), page); self.assertNotIn("MadFuse.jl", page)

    def test_ended_jobs_and_unfinished_instances(self):
        """Papaya, jobs 230-234: a job ends when its work is done though a node never said so; its nodes
        are not left working; an instance a gone node took is handed out again, and recorded if none is left."""
        self.cfg.uploads = os.path.join(self.dir, "up"); os.makedirs(self.cfg.uploads)
        self.q.STARTED = 0                                  # past the grace after a start
        code, job = self.call_api("POST", "/queue/api/jobs", {"external": True, "master": True, "devices": "cuda"}, token="tok-alice")
        jid, tok = job["id"], job["token"]
        j = next(x for x in self.q.data["jobs"] if x["id"] == jid)
        root = os.path.join(self.cfg.uploads, app.folder(j))
        head, meta = "case,status,iters,nvar,t_total\n", 'device = "cuda"\n'
        def send(node, csv, state="running"):
            body = self.make_tar({"G/acopf_default.csv": head + csv, "G/acopf_default.csv.meta.toml": meta})
            return json.loads(self.request("POST", f"/queue/api/jobs/{jid}/files?node={node}&state={state}&host=h{node}", body,
                                           {"Authorization": "Bearer " + tok, "Content-Length": str(len(body))})[2])
        def ask(what, body):
            raw = json.dumps(body).encode()
            return json.loads(self.request("POST", f"/queue/api/jobs/{jid}/{what}", raw, {"Authorization": "Bearer " + tok, "Content-Length": str(len(raw))})[2])
        claim = lambda node, case: ask("claim", {"node": node, "device": "cuda", "set": "acopf", "case": case, "configs": ["default"]})["todo"]
        self.assertEqual(claim("a", "x"), ["default"]); self.assertEqual(claim("b", "y"), ["default"]); self.assertEqual(claim("b", "z"), ["default"])
        send("a", "x,1,5,9,1.0\n"); send("b", "y,1,5,9,1.0\n")
        self.assertEqual(j["claimed"], {"cuda/acopf/x": "a", "cuda/acopf/y": "b", "cuda/acopf/z": "b"})
        # b goes quiet holding z: a, done with its share, is handed z again
        self.q.beats[(jid, "b")] = time.time() - 700; j["nodes"]["b"]["seen"] = int(time.time()) - 700
        got = ask("retry", {"node": "a", "device": "cuda"})
        self.assertEqual((got.get("case"), got.get("configs")), ("z", ["default"]))
        # a finishes without sending it: the job ends, b is gone, and z is recorded as unfinished
        send("a", "x,1,5,9,1.0\n", state="finished")
        self.assertEqual(j["state"], "finished")
        self.assertEqual(j["nodes"]["b"]["state"], "gone")
        rows = open(os.path.join(root, "G", "acopf_default.csv")).read().splitlines()
        self.assertIn("z,-100,0,0,NaN", rows)
        self.assertEqual(len(rows), 4)
        # a node that names another device than its job's: the claims are of the job's, and no row it sent is replaced, also
        # with claims from before
        code, other = self.call_api("POST", "/queue/api/jobs", {"external": True, "master": True, "devices": "cpu"}, token="tok-alice")
        j3 = next(x for x in self.q.data["jobs"] if x["id"] == other["id"]); auth = {"Authorization": "Bearer " + other["token"]}
        raw = json.dumps({"node": "d", "device": "cuda", "set": "acopf", "case": "x", "configs": ["default"]}).encode()
        self.assertEqual(json.loads(self.request("POST", f"/queue/api/jobs/{other['id']}/claim", raw, auth | {"Content-Length": str(len(raw))})[2])["todo"], ["default"])
        self.assertEqual(j3["claimed"], {"cpu/acopf/x": "d"}); j3["claimed"]["cuda/acopf/w"] = "d"
        send3 = lambda csv, state: self.request("POST", f"/queue/api/jobs/{other['id']}/files?node=d&state={state}&host=hd", csv, auth | {"Content-Length": str(len(csv))})
        send3(self.make_tar({"G/acopf_default.csv": head + "x,1,5,9,1.0\nw,1,5,9,1.0\n", "G/acopf_default.csv.meta.toml": 'device = "cpu"\n'}), "running")
        send3(self.make_tar({"G/acopf_default.csv.meta.toml": 'device = "cpu"\n'}), "finished")
        self.assertEqual(j3["state"], "finished")
        self.assertEqual(open(os.path.join(self.cfg.uploads, app.folder(j3), "G", "acopf_default.csv")).read().splitlines()[1:], ["x,1,5,9,1.0", "w,1,5,9,1.0"])
        # a cancelled job leaves no node working
        code, job2 = self.call_api("POST", "/queue/api/jobs", {"external": True, "master": True, "devices": "cuda"}, token="tok-alice")
        j2 = next(x for x in self.q.data["jobs"] if x["id"] == job2["id"])
        body = self.make_tar({"G/acopf_default.csv": head, "G/acopf_default.csv.meta.toml": meta})
        self.request("POST", f"/queue/api/jobs/{job2['id']}/files?node=c&state=running&host=hc", body, {"Authorization": "Bearer " + job2["token"], "Content-Length": str(len(body))})
        self.assertEqual(self.call_api("POST", f"/queue/api/jobs/{job2['id']}/cancel", {}, token="tok-alice")[0], 200)
        self.assertEqual(j2["nodes"]["c"]["state"], "cancelled")
        # and one cancelled before this fix is tidied when the jobs are listed
        j2["nodes"]["c"]["state"] = "running"
        self.call_api("GET", "/queue/api/jobs", token="tok-alice")
        self.assertEqual(j2["nodes"]["c"]["state"], "gone")

    def test_a_job_over_a_subset(self):
        self.cfg.uploads = os.path.join(self.dir, "up"); os.makedirs(self.cfg.uploads)
        self.cfg.site = os.path.join(self.dir, "site")
        reports = os.path.join(self.cfg.site, urllib.parse.urlsplit(self.cfg.reports).path.strip("/"))
        os.makedirs(os.path.join(reports, "run-x9-gpu"))
        entry = lambda cls, con, ok, resto: {"class": cls, "constrained": con, "solved": ok, "iters": 5, "resto": resto}
        json.dump({"cpu/cutest/A/ipopt": entry("small", True, True, False), "cpu/cutest/B/ipopt": entry("large", True, False, True),
                   "cpu/cutest/C/ipopt": entry("large", False, True, False), "cpu/acopf/D/ipopt": entry("medium", True, True, True)},
                  open(os.path.join(reports, "ipopt-instances.json"), "w"))
        json.dump({"cuda/cutest/A/default": entry("small", True, False, False), "cuda/cutest/C/default": entry("large", False, True, True)},
                  open(os.path.join(reports, "run-x9-gpu", "instances.json"), "w"))
        def new(**extra):
            return self.call_api("POST", "/queue/api/jobs", {"external": True, "master": True, "devices": "cuda", "sets": "cutest", **extra}, token="tok-alice")
        code, out = new(subset="size=large")
        self.assertEqual((code, out["instances"]), (201, 2), out)                       # B and C; D is another set
        self.assertEqual(self.q.data["jobs"][-1]["only"], ["B", "C"])
        self.assertEqual(new(subset="size=large,constrained=yes")[1]["instances"], 1)
        self.assertEqual(self.q.data["jobs"][-1]["only"], ["B"])
        self.assertEqual(new(subset="failed=ipopt")[1]["instances"], 1)                # B
        self.assertEqual(new(subset="failed=run-x9-gpu")[1]["instances"], 1)           # A, on this device
        self.assertEqual(self.q.data["jobs"][-1]["only"], ["A"])
        self.assertEqual(new(subset="resto=run-x9-gpu")[1]["instances"], 1)            # C
        self.assertEqual(new(instances=["A", "Z"])[1]["instances"], 2)                 # a list of one's own
        self.assertEqual(new(subset="size=small", instances=["A", "B"])[1]["instances"], 1)
        self.assertEqual(new(subset="size=huge")[0], 400)
        self.assertEqual(new(subset="failed=run-nope")[0], 400)
        self.assertEqual(new(subset="size=medium")[0], 400)                            # nothing in these sets
        token = new(subset="size=large")[1]["token"]
        code, _, data = self.request("GET", f"/queue/api/jobs/{self.q.data['jobs'][-1]['id']}/spec", headers={"Authorization": "Bearer " + token})
        self.assertEqual(json.loads(data)["only"], "B,C")

    def test_a_push_to_master_marks_a_fetch(self):
        self.cfg.master_pushed = os.path.join(self.dir, "master-pushed")
        code = self.hook("push", {"repository": {"full_name": REPO}, "ref": "refs/heads/master", "after": "9" * 40})[0]
        self.assertEqual(code, 204)
        self.assertTrue(os.path.exists(self.cfg.master_pushed))
        os.remove(self.cfg.master_pushed)
        self.hook("push", {"repository": {"full_name": REPO}, "ref": "refs/heads/other", "after": "9" * 40})
        self.assertFalse(os.path.exists(self.cfg.master_pushed))

    def test_options_construct_types(self):
        ok = {**app.DEFAULTS, "options": "kkt_scaler=RuizScaler(),barrier=QualityFunctionUpdate{Float64}(sigma_max=2,mu_min=1e-11),slack_reset=true"}
        self.assertIsNone(app.settings_problem(self.cfg, ok))
        for bad in ("x=f(1", "x=1,x=2", "x=a;b", "x=f(a)b)"):
            self.assertIsNotNone(app.settings_problem(self.cfg, {**app.DEFAULTS, "options": bad}), bad)
        self.assertEqual(app.split_options("a=f(1,b=2),c=3"), ["a=f(1,b=2)", "c=3"])

    def test_version(self):
        code, _, out = self.request("GET", "/queue/version")
        self.assertEqual((code, json.loads(out)["commit"]), (200, app.CODE_COMMIT))

    def test_login(self):
        code, headers, _ = self.request("GET", "/queue/login")
        self.assertEqual(code, 303)
        state = headers["Set-Cookie"].split(";")[0].split("=", 1)[1]
        self.assertEqual(self.request("GET", "/queue/callback?code=code-alice&state=other", headers={"Cookie": f"o={state}"})[0], 400)
        code, headers, _ = self.request("GET", f"/queue/callback?code=code-alice&state={state}", headers={"Cookie": f"o={state}"})
        self.assertEqual(code, 303)
        self.assertIn("Path=/;", headers["Set-Cookie"])     # the reports see who is signed in too
        cookie = headers["Set-Cookie"].split(";")[0].split("=", 1)[1]
        self.assertEqual(app.session(self.cfg, cookie), "alice")


if __name__ == "__main__":
    unittest.main()


class TestSite(Base):
    """The app serves the reports too, with the banner of who is signed in."""

    def setUp(self):
        super().setUp()
        site = os.path.join(self.dir, "site")
        os.makedirs(os.path.join(site, "madnlp", "pr-1"))
        page = '<html><header class="site">' + app.NAV + '</header><main>report</main></html>'
        for path in ("madnlp/index.html", "madnlp/pr-1/index.html"):
            open(os.path.join(site, path), "w").write(page)
        open(os.path.join(site, "madnlp", "style.css"), "w").write("body{}")
        open(os.path.join(self.dir, "secret"), "w").write("secret")
        os.symlink(os.path.join(self.dir, "secret"), os.path.join(site, "madnlp", "link.css"))
        self.cfg.site, self.cfg.reports = site, "/madnlp"
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), app.handler(self.cfg, self.q))
        self.server.daemon_threads = True
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.port = self.server.server_address[1]

    def tearDown(self):
        self.server.shutdown()

    def get(self, path, headers=None):
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        c.request("GET", path, headers=headers or {})
        r = c.getresponse()
        data = r.read().decode(errors="replace")
        c.close()
        return r.status, dict(r.getheaders()), data

    def test_pages_and_banner(self):
        code, headers, page = self.get("/madnlp/")
        self.assertEqual(code, 200)
        self.assertIn("report", page)
        self.assertIn("/queue/login", page)
        self.assertNotIn(app.NAV, page)
        code, _, page = self.get("/madnlp/pr-1/", {"Cookie": f"s={app.new_session(self.cfg, 'alice')}"})
        self.assertIn("Sign out", page)
        self.assertIn("alice", page)
        self.assertEqual(self.get("/madnlp/pr-1")[0], 303)
        code, _, page = self.get("/")                                  # which package (Sungho)
        self.assertEqual(code, 200)
        self.assertIn("Which package?", page); self.assertIn('href="/madnlp/"', page); self.assertIn("/examodels/", page)
        self.assertEqual(self.get("/madnlp/style.css")[2], "body{}")

    def test_nothing_outside_the_site(self):
        for path in ("/madnlp/../secret", "/madnlp/%2e%2e/%2e%2e/secret", "/madnlp/link.css", "/madnlp/nothing.html", "/..%2fsecret"):
            code, _, body = self.get(path)
            self.assertEqual(code, 404, path)
            self.assertNotIn("secret", body)

    def test_not_modified_and_by_login(self):
        _, headers, _ = self.get("/madnlp/")
        tag = headers["ETag"]
        self.assertEqual(self.get("/madnlp/", {"If-None-Match": tag})[0], 304)
        signed = {"Cookie": f"s={app.new_session(self.cfg, 'alice')}", "If-None-Match": tag}
        self.assertEqual(self.get("/madnlp/", signed)[0], 200)      # another banner, so another page

    def test_stalled_run(self):
        live = os.path.join(self.dir, "live")
        os.makedirs(os.path.join(live, "pr-1"))
        run = os.path.join(live, "pr-1", "run.json")
        open(run, "w").write('{"state":"running"}')
        self.cfg.live_local, self.cfg.stall = live, 600
        self.assertNotIn("stalled", self.get("/madnlp/pr-1/")[2])
        old = time.time() - 1200
        os.utime(run, (old, old))
        page = self.get("/madnlp/pr-1/")[2]
        self.assertIn("stalled", page)
        self.assertIn("Sign in</a> to resume", page)
        page = self.get("/madnlp/pr-1/", {"Cookie": f"s={app.new_session(self.cfg, 'alice')}"})[2]
        self.assertIn(">Resume</button>", page)
        open(run, "w").write('{"state":"finished"}')
        os.utime(run, (old, old))
        self.assertNotIn("stalled", self.get("/madnlp/pr-1/")[2])

    def test_workers_are_read_live(self):
        live = os.path.join(self.dir, "live")
        os.makedirs(os.path.join(live, "pr-1", "Some_GPU"))
        summary = os.path.join(live, "pr-1", "Some_GPU", "summary.md")
        open(summary, "w").write("```\nstatus after 3 min: 5 of 9 instances done\n  worker 2: solving cutest/<b>X for 12 s, 1.5 GB\n```\n")
        self.cfg.live_local = live
        code, _, page = self.get("/madnlp/pr-1/workers.html")
        self.assertEqual(code, 200)
        self.assertIn("5 of 9 instances done", page)
        self.assertIn("cutest/&lt;b&gt;X", page)
        open(summary, "w").write("```\nstatus after 4 min: 6 of 9 instances done\n```\n")
        self.assertIn("6 of 9", self.get("/madnlp/pr-1/workers.html")[2])
        self.assertEqual(self.get("/madnlp/pr-9/workers.html")[0], 404)
        open(os.path.join(live, "pr-1", "job.log"), "w").write("old\n" * 200 + "\x1b[32mPrecompiling\x1b[0m 3/9\r  9/9 <script>x</script>\n")
        page = self.get("/madnlp/pr-1/workers.html")[2]
        self.assertIn("9/9 &lt;script&gt;", page)
        self.assertNotIn("3/9", page)          # the line as the terminal last showed it
        self.assertNotIn("\x1b", page)
        self.assertNotIn("<script>x", page)
        # an empty run.log, or an older one, does not hide the job's log
        open(os.path.join(live, "pr-1", "run.log"), "w").write("")
        self.assertIn("9/9 &lt;script&gt;", self.get("/madnlp/pr-1/workers.html")[2])
        open(os.path.join(live, "pr-1", "run.log"), "w").write("from the run\n")
        self.assertIn("from the run", self.get("/madnlp/pr-1/workers.html")[2])
        old = time.time() - 600
        os.utime(os.path.join(live, "pr-1", "run.log"), (old, old))
        self.assertIn("9/9 &lt;script&gt;", self.get("/madnlp/pr-1/workers.html")[2])
        open(os.path.join(live, "pr-1", "run.json"), "w").write('{"state":"failed"}')
        self.assertIn("not running: it failed", self.get("/madnlp/pr-1/workers.html")[2])

    def test_reports_by_long_link_and_the_list_for_members(self):
        root = os.path.join(self.cfg.site, "madnlp")
        os.makedirs(os.path.join(root, "run-old"))
        page = '<html><header class="site">' + app.NAV + '</header><main class="container">report</main></html>'
        open(os.path.join(root, "run-old", "index.html"), "w").write(page)
        open(os.path.join(root, "index.html"), "w").write(page)
        open(os.path.join(root, "style.css"), "w").write("body{}")
        self.cfg.uploads = os.path.join(self.dir, "up"); os.makedirs(self.cfg.uploads, exist_ok=True)
        self.assertEqual(self.get("/madnlp/run-old/")[0], 200)          # there before: its short address stays public
        os.makedirs(os.path.join(root, "run-new"))
        open(os.path.join(root, "run-new", "index.html"), "w").write(page)
        self.assertIn("Sign in", self.get("/madnlp/run-new/")[2])      # a new one: not by its short address
        self.assertIn("Sign in", self.get("/madnlp/")[2])              # the list: members only
        self.assertEqual(self.get("/madnlp/style.css")[2], "body{}")   # the site's own files are public
        member = {"Cookie": f"s={app.new_session(self.cfg, 'alice')}"}
        code, headers, body = self.get("/madnlp/run-new/", member)
        self.assertEqual(code, 200)
        share = re.search(r'data-link="([^"]*/r/([A-Za-z0-9_-]+)/)"', body)
        self.assertIsNotNone(share, body)
        code, headers, body = self.get(f"/madnlp/r/{share[2]}/")      # anyone with the long address
        self.assertEqual(code, 200); self.assertIn("report", body)
        self.assertEqual(headers.get("X-Robots-Tag"), "noindex, nofollow")
        self.assertEqual(self.get(f"/madnlp/r/{'x' * 32}/")[0], 404)
        self.assertEqual(self.get("/madnlp/r/style.css")[2], "body{}")           # ../style.css from a page under a long address
        self.assertIn("Sign in", self.get("/madnlp/r/run-new/")[2])              # and a report there under the usual rules
        self.assertEqual(self.get(f"/madnlp/r/{share[2]}")[0], 303)
        self.assertIn("Sign in", self.get("/queue/help")[2])                         # how it works: for members
        code, _, helped = self.get("/queue/help", member)
        self.assertEqual(code, 200); self.assertIn("How it works", helped); self.assertIn("MadNLPBenchmark.jl", helped)
        code, _, robots = self.get("/robots.txt")
        self.assertEqual((code, robots), (200, "User-agent: *\nDisallow: /\n"))
        # a report's solver logs and raw data, linked by its long address so that a copied link opens for anyone
        open(os.path.join(root, "run-new", "cops.html"), "w").write(page.replace("report", '<a href="data/H200/logs/cops/a_default.txt">f</a>'))
        os.makedirs(os.path.join(root, "run-new", "data", "H200", "logs", "cops"))
        open(os.path.join(root, "run-new", "data", "H200", "logs", "cops", "a_default.txt"), "w").write("iter objective")
        body = self.get("/madnlp/run-new/cops.html", member)[2]
        log = re.search(r'href="([^"]*a_default\.txt)"', body)[1]
        self.assertTrue(log.startswith(f"/madnlp/r/{share[2]}/data/"), log)
        self.assertEqual(self.get(log)[2], "iter objective")                     # no sign-in
        self.assertIn("Sign in", self.get("/madnlp/run-new/data/H200/logs/cops/a_default.txt")[2])

    def test_one_dashboard(self):
        os.makedirs(os.path.join(self.cfg.site, "madnlp"), exist_ok=True)
        open(os.path.join(self.cfg.site, "madnlp", "index.html"), "w").write('<html><header class="site">' + app.NAV + '</header><main class="container"><h2>Reports</h2></main></html>')
        self.q.add_pr(7, "alice")
        public = self.get("/madnlp/")[2]
        self.assertNotIn("Current jobs", public)                # jobs are for members only
        mine = self.get("/madnlp/", {"Cookie": f"s={app.new_session(self.cfg, 'alice')}"})[2]
        self.assertLess(mine.index("<h2>Reports</h2>"), mine.index("Current jobs"))   # reports, current jobs, past jobs
        self.assertNotIn("Recent jobs", mine)                   # finished runs are in the one list of runs
        self.assertIn('<th class="l">device</th>', mine)
        self.assertNotIn('<th class="l">machine</th>', mine)                  # one short line per job
        self.assertIn("Seven", mine)
        code, headers, _ = self.get("/queue/", {"Cookie": f"s={app.new_session(self.cfg, 'alice')}"})
        self.assertEqual((code, headers["Location"]), (303, "/madnlp/"))

    def test_report_and_job_are_one_page(self):
        self.q.add_pr(7, "alice")
        job = self.q.take()
        alice = {"Cookie": f"s={app.new_session(self.cfg, 'alice')}"}
        self.assertNotIn("jobbar", self.get("/madnlp/pr-1/")[2])         # another report
        page_html = '<html><header class="site">' + app.NAV + '</header><main class="container"></main></html>'
        for n in ("pr-7", "pr-7-aaaaaaaa"):
            os.makedirs(os.path.join(self.cfg.site, "madnlp", n))
            open(os.path.join(self.cfg.site, "madnlp", n, "index.html"), "w").write(page_html)
        public = self.get("/madnlp/pr-7-aaaaaaaa/")[2]
        self.assertNotIn("Cancel", public)                                      # no job actions for the public
        self.assertIn("pull request <a", public)                                # but what the job runs
        # an earlier report of the pull request says a newer run is going, and links the others
        old = self.get("/madnlp/pr-7/")[2]
        self.assertIn("a run of aaaaaaaa is in progress", old)
        self.assertIn('href="../pr-7-aaaaaaaa/"', old)
        page = self.get("/madnlp/pr-7-aaaaaaaa/", alice)[2]
        self.assertIn(f'Job <a href="https://x/queue/job/{job["id"]}">{job["id"]}</a>', page)
        self.assertIn(">Cancel</button>", page)
        code, headers, _ = self.get(f"/queue/job/{job['id']}", alice)
        self.assertEqual((code, headers["Location"]), (303, "/madnlp/pr-7-aaaaaaaa/"))
        # a pull request's own address leads to its newest commit's report
        import shutil; shutil.rmtree(os.path.join(self.cfg.site, "madnlp", "pr-7"))
        self.assertEqual(self.get("/madnlp/pr-7/")[1]["Location"], "/madnlp/pr-7-aaaaaaaa/")

    def test_one_line_run_script(self):
        code, headers, body = self.get("/queue/run.sh")
        self.assertEqual(code, 200)
        self.assertIn("runner/publish.sh", body)
        self.assertIn("git clone -q https://github.com/madsuite-org/MadNLPBenchmark.jl", body)
        path = os.path.join(self.dir, "run.sh"); open(path, "w").write(body)
        self.assertEqual(subprocess.run(["bash", "-n", path]).returncode, 0)
        page = self.get("/queue/new", {"Cookie": f"s={app.new_session(self.cfg, 'alice')}"})[2]
        self.assertIn("Starting a job", page)
        self.assertIn("madbench new madnlp master", page)

    def test_builder_is_started(self):
        mark = os.path.join(self.dir, "built")
        self.cfg.builder = ["sh", "-c", f"echo x >> {mark}; sleep 30"]
        b = app.Builder(self.cfg)
        threading.Thread(target=b.serve, daemon=True).start()
        deadline = time.time() + 10
        while time.time() < deadline and not os.path.exists(mark):
            time.sleep(0.1)
        self.assertTrue(os.path.exists(mark))
        b.proc.kill()
