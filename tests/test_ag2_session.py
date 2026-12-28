"""Exercise the real launcher with a disposable Git repository and a fake Codex."""

import json
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

from ag2_research.policy import PROJECT


class SessionTests(unittest.TestCase):
    @unittest.skipUnless(
        all(shutil.which(x) for x in ("git", "findmnt", "bwrap", "flock")), "Linux runtime"
    )
    def test_real_mounts_private_seed_session_and_revision_gate(self):
        if subprocess.run(
            ["bwrap", "--dev-bind", "/", "/", "--", "true"], capture_output=True
        ).returncode:
            self.skipTest("mount namespaces unavailable")
        with tempfile.TemporaryDirectory() as tmp:
            workspace = Path(tmp) / "workspace"
            repo = workspace / "fork"
            ref = workspace / "research/ag2_output_discovery"
            new = workspace / "research" / PROJECT
            backing = Path(tmp) / "backing"
            for folder in [ref, new, backing, repo / "scripts"]:
                folder.mkdir(parents=True)
            (ref / "data").symlink_to(backing)
            source = Path(__file__).resolve().parents[1]
            for script in ("ag2_session.sh", "ag2_host.sh"):
                shutil.copy(source / "scripts" / script, repo / "scripts" / script)
            shutil.copytree(source / "scripts/ag2_workspace", repo / "scripts/ag2_workspace")
            shutil.copytree(source / "src/ag2_research", repo / "src/ag2_research")
            fake = Path(tmp) / "codex"
            fake.write_text("""#!/bin/bash
set -eu
if [[ "$1" == --version ]]; then echo mock; exit; fi
[[ $1 == --no-daemon && $PWD == "$AG2_WORK" && -f AGENTS.md ]]
[[ " $* " == *" agents.max_concurrent_threads_per_session=16 "* ]]
if [[ -n ${AG2_RESUME_ID:-} ]]; then
    [[ $2 == resume && " $* " == *" $AG2_RESUME_ID "* ]]
    printf '%s' "$AG2_RESUME_ID" > resumed.id
fi
[[ $(findmnt -n -o VFS-OPTIONS -T ../ag2_output_discovery/data) == ro,* ]]
[[ "$*" == *gpt-6.3-astra* && "$*" == *model_reasoning_effort=*max* ]]
python -B -m ag2_research status > called.json
""")
            fake.chmod(0o700)
            env = {**os.environ, "PATH": tmp + ":" + os.environ["PATH"]}

            def git(*args):
                return subprocess.check_output(
                    ["git", "-C", str(repo), *args], env=env, text=True
                ).strip()

            git("init", "-q")
            git("add", "scripts", "src")
            git(
                "-c",
                "user.name=Fixture",
                "-c",
                "user.email=offline@example.org",
                "-c",
                "commit.gpgSign=false",
                "commit",
                "-qm",
                "mock",
            )
            sha = git("rev-parse", "HEAD")

            def launch(*args):
                return subprocess.run(
                    [repo / "scripts/ag2_session.sh", *args],
                    capture_output=True,
                    env=env,
                    timeout=20,
                    text=True,
                    cwd=repo,
                )

            self.assertEqual(launch("check").returncode, 0)
            self.assertNotEqual(launch("start", "0" * 40).returncode, 0)
            self.assertFalse((new / "database").exists())
            run = launch("start", sha)
            self.assertEqual(run.returncode, 0, run.stderr)
            info = json.loads((new / "called.json").read_text())
            self.assertEqual(info["revision"], sha)
            self.assertEqual(info["counts"], {"queued": 12})
            self.assertEqual(
                (new / "AGENTS.md").read_bytes(),
                (repo / "src/ag2_research/coordinator.md").read_bytes(),
            )
            uid = "00000000-0000-7000-8000-000000000000"
            self.assertNotEqual(launch("resume", sha, "bad").returncode, 0)
            resume = launch("resume", sha, uid)
            self.assertEqual(resume.returncode, 0, resume.stderr)
            self.assertEqual((new / "resumed.id").read_text(), uid)
            self.assertEqual(
                json.loads((new / "called.json").read_text())["counts"], {"queued": 12}
            )
            self.assertFalse(list(backing.iterdir()))
            self.assertEqual(list(ref.iterdir()), [ref / "data"])
