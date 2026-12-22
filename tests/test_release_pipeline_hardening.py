"""Second-pass hardening of the release pipeline (security audit 2026-12-01).

Each test pins one way code that never passed through main, or a file that was
never signed, could have reached a published release:

  a. a version tag no longer starts a build (a tag can point at any commit on
     any branch, and nothing limited who pushes one);
  b. a release is only ever published from main;
  c. the signing jobs never restore their tools from the Actions cache, which
     any job on main can write, the ones running third-party code included;
  d. the publish job checks the SHA-256 list against a job output of the
     signing job (an artifact can be replaced by a later job, a job output
     cannot) and re-checks every signature itself;
  e. the "already released?" question treats only GitHub's own "release not
     found" as "not released", never a network or API fault;
  f. the VirusTotal reader runs on the standard library alone while it holds
     the key;
  g. the iPhone workflow: no `brew install`, the App Store Connect key is never
     job-wide, and the job that holds it runs from main only.

Details: docs/decisions/release-updater.md, 2026-12-01 (second entry).
"""

import os
import re
import unittest

import yaml

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
WORKFLOWS = os.path.join(ROOT, ".github", "workflows")


def _load(name):
    with open(os.path.join(WORKFLOWS, name), encoding="utf-8") as f:
        text = f.read()
    return text, yaml.safe_load(text)


def _on(wf):
    return wf.get("on", wf.get(True))    # PyYAML reads a bare `on` as True


def _step(job, name):
    for step in job["steps"]:
        if step.get("name") == name:
            return step
    raise AssertionError(f"no step named {name!r}")


class ReleaseTriggerTests(unittest.TestCase):
    def setUp(self):
        self.text, self.wf = _load("build-release.yml")
        self.jobs = self.wf["jobs"]

    def test_a_a_tag_never_starts_a_build(self):
        push = _on(self.wf)["push"]
        self.assertNotIn("tags", push)
        self.assertEqual(["main"], push["branches"])
        guard = _step(self.jobs["check"], "Refuse to publish from another ref")["run"]
        self.assertIn("refs/tags/*", guard)
        # The guard is the job's first step after the checkout.
        names = [s.get("name") for s in self.jobs["check"]["steps"]]
        self.assertLess(names.index("Refuse to publish from another ref"),
                        names.index("Decide whether to release"))

    def test_b_publishing_is_only_allowed_from_main(self):
        guard = _step(self.jobs["check"], "Refuse to publish from another ref")["run"]
        self.assertIn('"${GITHUB_REF}" != "refs/heads/main"', guard)
        self.assertNotIn("refs/tags/v*", guard)
        decide = _step(self.jobs["check"], "Decide whether to release")["run"]
        self.assertNotIn("refs/tags", decide)

    def test_c_signing_tools_are_never_restored_from_the_actions_cache(self):
        seen = 0
        for name, job in self.jobs.items():
            perms = job.get("permissions")
            holds_right = isinstance(perms, dict) and "write" in perms.values()
            for step in job.get("steps", []):
                uses = str(step.get("uses", ""))
                if uses.startswith("azure/artifact-signing-action@"):
                    seen += 1
                    self.assertEqual("false", (step.get("with") or {}).get("cache-dependencies"),
                                     f"{name}: {step.get('name')}")
                if holds_right:
                    self.assertFalse(uses.startswith("actions/cache@"), f"{name} restores a cache")
                    self.assertNotIn((step.get("with") or {}).get("enable-cache"), (True, "true"),
                                     f"{name} enables a tool cache")
        self.assertEqual(4, seen)

    def test_d_publish_checks_the_list_the_signing_job_wrote_and_every_signature(self):
        signer = self.jobs["sign-installer"]
        self.assertEqual("${{ steps.sums.outputs.SHA256 }}", signer["outputs"]["sums"])
        writer = _step(signer, "Write the SHA-256 list")
        self.assertEqual("sums", writer["id"])
        self.assertIn("SHA256=", writer["run"])
        self.assertIn("GITHUB_OUTPUT", writer["run"])

        publish = self.jobs["publish"]
        self.assertIn("sign-installer", publish["needs"])
        check = _step(publish, "Check the SHA-256 list")
        self.assertEqual("${{ needs.sign-installer.outputs.sums }}", check["env"]["SIGNED_SUMS"])
        self.assertIn("$env:SIGNED_SUMS", check["run"])
        self.assertIn("throw", check["run"])

        names = [s.get("name") for s in publish["steps"]]
        self.assertLess(names.index("Check the SHA-256 list"), names.index("Publish versioned release"))
        self.assertLess(names.index("Verify signature before publishing"),
                        names.index("Publish versioned release"))
        verify = _step(publish, "Verify signature before publishing")
        self.assertIn("Get-AuthenticodeSignature", verify["run"])
        self.assertIn("$env:SIGNER", verify["run"])
        self.assertEqual("${{ needs.check.outputs.signer }}", verify["env"]["SIGNER"])
        for asset in ("UPDATE_ASSET", "SETUP_ASSET", "LEGACY_SETUP_ASSET", "DOWNLOAD_ASSET"):
            self.assertIn(f"$env:{asset}", verify["run"])

    def test_e_only_release_not_found_means_not_released(self):
        decide = _step(self.jobs["check"], "Decide whether to release")["run"]
        self.assertIn("release not found", decide)
        self.assertNotRegex(decide, r"gh release view[^\n]*>/dev/null 2>&1")
        # Anything else ends the job without a go.
        tail = decide.strip().splitlines()[-1].strip()
        self.assertEqual("exit 1", tail)

    def test_f_the_virustotal_reader_loads_no_installed_package(self):
        run = _step(self.jobs["scan"], "Read the VirusTotal verdict")["run"]
        self.assertRegex(run, r"python -I -S tools/vt_report\.py")
        # It is standard library only, so -S costs nothing.
        with open(os.path.join(ROOT, "tools", "vt_report.py"), encoding="utf-8") as f:
            imports = re.findall(r"(?m)^(?:import|from)\s+([\w.]+)", f.read())
        stdlib = {"argparse", "hashlib", "http.client", "json", "os", "sys", "time",
                  "urllib.error", "urllib.request"}
        self.assertEqual([], sorted(set(imports) - stdlib))

    def test_h_the_virus_scan_never_shares_a_runner_with_the_build_it_judges(self):
        # The self-test runs the installer. On the same runner it could have
        # rewritten the verdict script or read the scan key (2 Dec 2026).
        holders = sorted(n for n, j in self.jobs.items() if "VT_API_KEY" in str(j))
        self.assertEqual(["scan"], holders)
        scan = self.jobs["scan"]
        self.assertEqual({"contents": "read"}, scan["permissions"])
        self.assertNotIn("environment", scan)
        text = str(scan["steps"])
        for bad in ("selftest_install", "pip install", "asr_engine", "actions/cache@", "Start-Process"):
            self.assertNotIn(bad, text)
        check = _step(scan, "Check the SHA-256 list")
        self.assertEqual("${{ needs.sign-installer.outputs.sums }}", check["env"]["SIGNED_SUMS"])
        self.assertLessEqual({"sign-installer", "test", "scan"}, set(self.jobs["publish"]["needs"]))

    def test_i_only_the_exact_files_we_mean_to_sign_can_be_signed(self):
        for name, wanted in (("sign-binaries", ("$env:DIST_EXE", "'activate.ps1'")),
                             ("sign-installer", ("$env:SETUP_ASSET",))):
            steps = self.jobs[name]["steps"]
            names = [s.get("name") for s in steps]
            guard = names.index("Refuse unexpected files to sign")
            self.assertLess(guard, names.index("Azure login (GitHub OIDC)"), name)
            run = steps[guard]["run"]
            self.assertIn("throw", run)
            for w in wanted:
                self.assertIn(w, run)
            # One guarded folder for every signing step in the job.
            signs = sum(str(s.get("uses", "")).startswith("azure/artifact-signing-action@") for s in steps)
            self.assertEqual(signs, run.count("@{ Dir ="), name)

    def test_dry_runs_do_not_share_the_release_queue(self):
        group = self.wf["concurrency"]["group"]
        self.assertIn("'dry'", group)
        self.assertIn("'live'", group)
        self.assertIn("inputs.publish", group)
        self.assertIs(False, self.wf["concurrency"]["cancel-in-progress"])


class IosWorkflowTests(unittest.TestCase):
    def setUp(self):
        self.text, self.wf = _load("ios.yml")
        self.jobs = self.wf["jobs"]

    def test_g_no_unpinned_tool_install(self):
        for name, job in self.jobs.items():
            for step in job["steps"]:
                self.assertNotRegex(str(step.get("run", "")), r"\bbrew\s+install\b", f"{name}: {step.get('name')}")
        self.assertRegex(self.wf["env"]["XCODEGEN_SHA256"], r"^[0-9a-f]{64}$")
        self.assertRegex(str(self.wf["env"]["XCODEGEN_VERSION"]), r"^\d+\.\d+\.\d+$")
        for name, job in self.jobs.items():
            pinned = _step(job, "XcodeGen (pinned)")["run"]
            self.assertIn("shasum -a 256 -c", pinned, name)
            self.assertIn("${XCODEGEN_SHA256}", pinned, name)

    def test_g_the_app_store_key_is_never_job_wide_and_only_on_main(self):
        self.assertNotIn("secrets.", str(self.wf.get("env", {})))
        for name, job in self.jobs.items():
            self.assertNotIn("secrets.", str(job.get("env", {})), f"{name} has a job-wide secret")
        self.assertNotIn("secrets.", str(self.jobs["build-and-test"]))
        flight = self.jobs["testflight"]
        self.assertIn("github.ref == 'refs/heads/main'", flight["if"])
        # The project is generated before the key is written to the runner.
        names = [s.get("name") for s in flight["steps"]]
        self.assertLess(names.index("Generate Xcode project"), names.index("Write the signing key"))
        for step in flight["steps"]:
            if step.get("name") in ("XcodeGen (pinned)", "Generate Xcode project"):
                self.assertNotIn("env", step, step.get("name"))


if __name__ == "__main__":
    unittest.main()
