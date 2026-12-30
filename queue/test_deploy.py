"""deploy/deploy.sh, against a repository and a site of its own, with stand-ins for sudo and curl."""

import json
import os
import subprocess
import tempfile
import unittest

SCRIPT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "deploy", "deploy.sh")


class TestDeploy(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(); self.addCleanup(tmp.cleanup)
        self.b = tmp.name
        self.up, self.code = os.path.join(self.b, "up"), os.path.join(self.b, "code")
        for d in ("up", "bin", "deploy", "site/madnlp", "site/_deploy"):
            os.makedirs(os.path.join(self.b, d))
        self.git("init", "-q", "-b", "main")
        self.first = self.commit("src/site.jl", "one")
        for d in ("code", "archive"):
            subprocess.run(["git", "clone", "-q", self.up, os.path.join(self.b, d)], check=True)
        self.built(self.first)
        # the builder's restart: recorded, and its rebuild done at once
        self.tool("sudo", f'echo "$@" >> {self.b}/restarts; printf \'{{"commit":"%s","complete":true}}\' $(git -C {self.code} rev-parse HEAD) > {self.b}/site/madnlp/version.json')
        self.tool("curl", "printf 200")
        self.tool("launcher", f'echo "quick=$DEPLOY_QUICK round=$DEPLOY_ROUND" >> {self.b}/launched')

    def git(self, *a):
        return subprocess.run(["git", "-C", self.up, "-c", "user.name=t", "-c", "user.email=t@t", *a], check=True, capture_output=True, text=True).stdout.strip()

    def commit(self, path, text):
        full = os.path.join(self.up, path); os.makedirs(os.path.dirname(full), exist_ok=True)
        with open(full, "w") as f:
            f.write(text)
        self.git("add", "."); self.git("commit", "-q", "-m", text)
        return self.git("rev-parse", "HEAD")

    def tool(self, name, body):
        path = os.path.join(self.b, "bin", name)
        with open(path, "w") as f:
            f.write("#!/bin/bash\n" + body + "\n")
        os.chmod(path, 0o755)

    def built(self, sha):
        with open(os.path.join(self.b, "site/madnlp/version.json"), "w") as f:
            json.dump({"commit": sha, "complete": True}, f)

    def read(self, name):
        try:
            with open(os.path.join(self.b, name)) as f:
                return f.read().strip()
        except FileNotFoundError:
            return ""

    def deploy(self, sha):
        out = subprocess.run(["bash", SCRIPT], capture_output=True, text=True, timeout=30, env=dict(
            os.environ, PATH=os.path.join(self.b, "bin") + ":" + os.environ["PATH"], DEPLOY_ROOT=self.b, DEPLOY_SHA=sha, DEPLOY_LAUNCHER=os.path.join(self.b, "bin", "launcher")))
        self.assertEqual(out.returncode, 0, out.stdout + out.stderr)
        self.assertEqual(self.read("deploy/PINNED"), sha)
        self.assertEqual(json.loads(self.read("site/_deploy/status.json"))["commit"], sha)
        self.assertEqual(subprocess.run(["git", "-C", self.code, "rev-parse", "HEAD"], capture_output=True, text=True).stdout.strip(), sha)

    def test_the_launcher_asks_for_the_newest_commit(self):
        """GitHub's list of successful runs still ends at an older commit: the newest is deployed when its own
        tests passed, and not when they did not."""
        script = 'echo "$DEPLOY_SHA" >> "$DEPLOY_ROOT/ran"'
        old = self.commit("deploy/deploy.sh", script)
        new = self.commit("queue/app.py", "app")
        with open(os.path.join(self.b, "deploy/PINNED"), "w") as f:
            f.write(old)
        runs = lambda sha, how: json.dumps({"workflow_runs": [{"head_sha": sha, "conclusion": how}]})
        def launch(conclusion):
            self.tool("curl", f"case \"$*\" in *head_sha={new}*) echo '{runs(new, conclusion)}';; *status=success*) echo '{runs(old, 'success')}';; esac")
            return subprocess.run(["bash", SCRIPT.replace("deploy.sh", "launcher.sh")], capture_output=True, text=True, timeout=30, env=dict(
                os.environ, PATH=os.path.join(self.b, "bin") + ":" + os.environ["PATH"], DEPLOY_ROOT=self.b, DEPLOY_WAIT="0"))
        for conclusion in ("failure", None):
            self.assertIn("already at " + old, launch(conclusion).stdout)
        self.assertEqual(self.read("ran"), "")
        self.assertEqual(launch("success").returncode, 0)
        self.assertEqual(self.read("ran"), new)

    def test_the_app_alone(self):
        """A change of the app restarts the app, and leaves the builder and its pages alone."""
        self.deploy(self.commit("queue/app.py", "app"))
        self.assertEqual(self.read("restarts"), "")
        self.assertTrue(os.path.exists(os.path.join(self.b, "deploy/queue-restart-pending")))
        self.assertEqual(self.read("launched"), "quick=1 round=2")

    def test_the_builder(self):
        """A change of what the builder reads restarts it, also when it comes with the app's or came before."""
        self.commit("src/site.jl", "two")                                   # a deploy that was cut short
        self.deploy(self.commit("queue/app.py", "app"))
        self.assertIn("restart benchmark-report.service", self.read("restarts"))
        os.remove(os.path.join(self.b, "restarts")); os.remove(os.path.join(self.b, "deploy/queue-restart-pending"))
        self.deploy(self.commit("assets/style.css", "s"))
        self.assertIn("restart benchmark-report.service", self.read("restarts"))
        self.assertFalse(os.path.exists(os.path.join(self.b, "deploy/queue-restart-pending")))

    def test_no_version_yet(self):
        os.remove(os.path.join(self.b, "site/madnlp/version.json"))
        self.deploy(self.commit("queue/app.py", "app"))
        self.assertIn("restart", self.read("restarts"))

    def test_main_is_ahead(self):
        """The commit deployed was not main's newest: the launcher waits for the newer one."""
        sha = self.commit("queue/app.py", "app"); self.commit("queue/app.py", "newer")
        self.deploy(sha)
        self.assertEqual(self.read("launched"), "quick= round=2")


if __name__ == "__main__":
    unittest.main()
