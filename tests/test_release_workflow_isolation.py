"""The release pipeline keeps third-party build code away from signing and publishing.

Why (2026-12-01, docs/decisions/release-updater.md): the build job used to
install about 70 PyPI packages by version alone and build PyInstaller from
source in the same job that held the Azure signing login (id-token: write) and
the publish right (contents: write). One hijacked package could have signed an
exe as the company and published it to every installed client. These tests pin
the split:

  a. a job that runs pip, uv, PyInstaller or Python holds neither right;
  b. every package in the install lock carries a SHA-256, and the lock resolves
     to exactly the versions constraints.txt pins;
  c. every checkout drops the repository token (persist-credentials: false);
  d. every action is pinned by a full 40-character commit SHA.

PyYAML is pinned in constraints.txt, so it is always there in CI; a missing
PyYAML is a failure here, never a skip.
"""

import glob
import os
import re
import unittest

import yaml

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
WORKFLOWS = os.path.join(ROOT, ".github", "workflows")
LOCK = os.path.join(ROOT, "requirements-ci.txt")
CONSTRAINTS = os.path.join(ROOT, "constraints.txt")

# Anything that runs code the repository does not own (a package manager, a
# build tool) or project Python that imports third-party packages.
RISKY_RUN = re.compile(r"(?<![\w.-])(pip3?|uv|pyinstaller|python3?)(?![\w-])", re.IGNORECASE)
RISKY_USES = ("actions/setup-python@", "astral-sh/setup-uv@")

# Packages the lock may hold that constraints.txt does not pin (a dependency of
# a pinned package that upstream never listed). Adding one here is a decision.
UNCONSTRAINED_OK = {"setuptools"}


def _workflows():
    out = {}
    for path in sorted(glob.glob(os.path.join(WORKFLOWS, "*.yml"))):
        with open(path, encoding="utf-8") as f:
            text = f.read()
        out[os.path.basename(path)] = (text, yaml.safe_load(text))
    return out


def _grants_write(perms, scope):
    """True when a permissions value gives `scope` (contents / id-token) write."""
    if perms == "write-all":
        return True
    return isinstance(perms, dict) and perms.get(scope) == "write"


def _is_risky(job):
    for step in job.get("steps", []):
        if RISKY_RUN.search(str(step.get("run", ""))):
            return True
        if str(step.get("uses", "")).startswith(RISKY_USES):
            return True
    return False


def _norm(name):
    return name.lower().replace("_", "-")


def _pins(path):
    pins = {}
    with open(path, encoding="utf-8") as f:
        for line in f:
            m = re.match(r"^([A-Za-z0-9_.\-]+)==([^\s;\\]+)", line)
            if m:
                pins[_norm(m.group(1))] = m.group(2)
    return pins


class ThirdPartyCodeHoldsNoRightsTests(unittest.TestCase):
    def test_a_job_that_runs_third_party_code_has_no_signing_or_publish_right(self):
        seen_risky = 0
        for fname, (_, wf) in _workflows().items():
            for jname, job in wf.get("jobs", {}).items():
                if not _is_risky(job):
                    continue
                seen_risky += 1
                where = f"{fname}:{jname}"
                perms = job.get("permissions", wf.get("permissions"))
                self.assertIsNotNone(perms, f"{where} runs pip/uv/PyInstaller/Python but sets no permissions")
                self.assertFalse(_grants_write(perms, "id-token"), f"{where} has id-token: write")
                self.assertFalse(_grants_write(perms, "contents"), f"{where} has contents: write")
        self.assertGreater(seen_risky, 0, "found no job that runs Python: the scan is broken")

    def test_in_the_release_workflow_such_a_job_has_no_environment_either(self):
        # The Azure federated credential trusts the `release` environment, so
        # an environment on a build job would hand it the signing identity.
        _, wf = _workflows()["build-release.yml"]
        risky = [n for n, j in wf["jobs"].items() if _is_risky(j)]
        self.assertIn("build", risky)
        for name in risky:
            self.assertNotIn("environment", wf["jobs"][name], f"{name} runs third-party code")

    def test_the_jobs_that_sign_or_publish_run_no_code_and_hold_only_their_own_right(self):
        _, wf = _workflows()["build-release.yml"]
        jobs = wf["jobs"]
        for name in ("sign-binaries", "sign-installer"):
            self.assertEqual({"id-token": "write"}, jobs[name]["permissions"], name)
            self.assertFalse(_is_risky(jobs[name]), f"{name} runs Python or a package manager")
            self.assertNotIn("actions/checkout", str(jobs[name]["steps"]), f"{name} checks out the repository")
        self.assertEqual({"contents": "write"}, jobs["publish"]["permissions"])
        self.assertFalse(_is_risky(jobs["publish"]))
        self.assertNotIn("actions/checkout", str(jobs["publish"]["steps"]))
        # Nothing but the signing jobs may ask for the login at all.
        holders = sorted(n for n, j in jobs.items() if _grants_write(j.get("permissions"), "id-token"))
        self.assertEqual(["sign-binaries", "sign-installer"], holders)

    def test_release_installs_are_hash_checked(self):
        text, wf = _workflows()["build-release.yml"]
        self.assertIn("-c constraints.txt", text)    # invariant: never removed from CI
        installs = 0
        for job in wf["jobs"].values():
            for step in job.get("steps", []):
                for line in str(step.get("run", "")).splitlines():
                    if re.search(r"\b(uv pip install|pip install)\b", line):
                        installs += 1
                        self.assertIn("--require-hashes", line, line)
                        self.assertIn("requirements-ci.txt", line, line)
                        self.assertIn("-c constraints.txt", line, line)
        self.assertGreaterEqual(installs, 3)    # build, bootloader compile, test

    def test_every_job_that_takes_files_from_another_checks_the_sha256_list_first(self):
        _, wf = _workflows()["build-release.yml"]
        for name, job in wf["jobs"].items():
            steps = job.get("steps", [])
            names = [s.get("name") for s in steps]
            for i, s in enumerate(steps):
                if str(s.get("uses", "")).startswith("actions/download-artifact@"):
                    self.assertIn("Check the SHA-256 list", names[i + 1:i + 2], f"{name}: {s.get('name')}")


class HashLockTests(unittest.TestCase):
    def test_b_every_requirement_carries_a_sha256(self):
        with open(LOCK, encoding="utf-8") as f:
            text = f.read()
        blocks = re.split(r"(?m)^(?=[A-Za-z0-9_.\-]+==)", text)[1:]
        self.assertGreater(len(blocks), 60)
        for block in blocks:
            name = block.split("==", 1)[0]
            self.assertRegex(block, r"--hash=sha256:[0-9a-f]{64}", f"{name} has no hash")
        # No requirement line may sit outside a hashed block (a URL, a bare name).
        for line in text.splitlines():
            if line and not line.startswith((" ", "#")) and "==" not in line:
                self.fail(f"unexpected line in the lock: {line}")

    def test_the_lock_resolves_to_exactly_the_versions_constraints_pins(self):
        pins = _pins(CONSTRAINTS)
        lock = _pins(LOCK)
        self.assertEqual([], sorted(set(pins) - set(lock)), "pinned in constraints.txt but not locked")
        self.assertEqual([], sorted(set(lock) - set(pins) - UNCONSTRAINED_OK), "locked but not pinned")
        self.assertEqual([], [(k, pins[k], lock[k]) for k in pins if pins[k] != lock[k]])

    def test_the_pyinstaller_source_package_is_in_the_lock_for_the_bootloader_compile(self):
        # The workflow rebuilds the bootloader from the sdist with --no-binary
        # and --require-hashes, so the lock must hold the sdist's SHA-256 beside
        # the wheels' (uv writes every file of the version).
        with open(LOCK, encoding="utf-8") as f:
            text = f.read()
        block = re.search(r"(?m)^pyinstaller==6\.22\.3 \\\n((?:    --hash=.*\n)+)", text)
        self.assertIsNotNone(block)
        self.assertGreaterEqual(len(re.findall(r"--hash=", block.group(1))), 2)


class EveryWorkflowTests(unittest.TestCase):
    def test_c_every_checkout_drops_the_token(self):
        seen = 0
        for fname, (_, wf) in _workflows().items():
            for jname, job in wf.get("jobs", {}).items():
                for step in job.get("steps", []):
                    if str(step.get("uses", "")).startswith("actions/checkout@"):
                        seen += 1
                        flag = (step.get("with") or {}).get("persist-credentials")
                        self.assertIn(flag, (False, "false"), f"{fname}:{jname}: checkout keeps the token")
        self.assertGreaterEqual(seen, 10)

    def test_d_every_action_is_pinned_by_a_full_commit_sha(self):
        seen = 0
        for fname, (text, _) in _workflows().items():
            for uses in re.findall(r"(?m)^\s*(?:-\s+)?uses:\s*(\S+)", text):
                if uses.startswith("./.github/workflows/"):    # this repository's own workflow, same commit
                    continue
                seen += 1
                self.assertRegex(uses, r"^[\w.\-]+/[\w.\-/]+@[0-9a-f]{40}$", f"{fname}: {uses}")
        self.assertGreaterEqual(seen, 30)


if __name__ == "__main__":
    unittest.main()
