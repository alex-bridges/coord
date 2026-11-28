"""Exercise deploy-credential on this Mac with a fake launchd, a fake claude and --stdin only.

Every test feeds the credential on stdin, so none reads or clears the real pasteboard.
"""

from __future__ import annotations

import importlib.machinery
import importlib.util
import json
import os
from pathlib import Path
import plistlib
import shutil
import stat
import subprocess
import sys
import tempfile
import textwrap
import unittest


SCRIPT = Path(__file__).resolve().parents[1] / "conductor" / "deploy-credential"
LABEL = "com.example.conductor"
OAUTH = "sk-ant-oat01-" + "A" * 95
API_KEY = "sk-ant-api03-" + "B" * 95


def load_script():
    loader = importlib.machinery.SourceFileLoader("deploy_credential_mod", str(SCRIPT))
    spec = importlib.util.spec_from_loader("deploy_credential_mod", loader)
    assert spec is not None
    module = importlib.util.module_from_spec(spec)
    loader.exec_module(module)
    return module


class DeployCredentialUnitTests(unittest.TestCase):
    def test_classify_and_describe(self):
        mod = load_script()
        self.assertEqual(mod.classify(OAUTH), "CLAUDE_CODE_OAUTH_TOKEN")
        self.assertEqual(mod.classify(API_KEY), "ANTHROPIC_API_KEY")
        self.assertIsNone(mod.classify("sk-ant-oat01-"))
        self.assertIsNone(mod.classify("hunter2"))
        self.assertIn("CLAUDE_CODE_OAUTH_TOKEN", mod.describe(OAUTH))

    def test_repo_labels_and_validation(self):
        mod = load_script()
        self.assertEqual(mod.repo_labels("Org/Widget"), ("com.coord.conductor.org+widget", "com.coord.conductor.Org-Widget"))
        for bad in ("noslash", "../repo", "org/..", "a/b/c", "org/bad repo"):
            with self.assertRaises(mod.Failure) as ctx:
                mod.validate_repo(bad)
            self.assertEqual(ctx.exception.status, 2)

    def test_resolve_label_prefers_matching_legacy_plist(self):
        mod = load_script()
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            launch_agents = home / "Library/LaunchAgents"
            launch_agents.mkdir(parents=True)
            self.assertEqual(mod.resolve_label(None, "Org/Widget", home=home), "com.coord.conductor.org+widget")
            legacy = launch_agents / "com.coord.conductor.Org-Widget.plist"
            legacy.write_bytes(plistlib.dumps({"EnvironmentVariables": {"COORD_REPO": "other/repo"}}))
            self.assertEqual(mod.resolve_label(None, "Org/Widget", home=home), "com.coord.conductor.org+widget")
            legacy.write_bytes(plistlib.dumps({"EnvironmentVariables": {"COORD_REPO": "org/widget"}}))
            self.assertEqual(mod.resolve_label(None, "Org/Widget", home=home), "com.coord.conductor.org-widget")

    def test_requires_repo_or_label(self):
        result = subprocess.run([sys.executable, str(SCRIPT), "--stdin", "--check"],
                                input="", text=True, capture_output=True, timeout=15)
        self.assertNotEqual(result.returncode, 0)
        both = subprocess.run([sys.executable, str(SCRIPT), "--repo", "o/r", "--label", LABEL, "--stdin", "--check"],
                              input="", text=True, capture_output=True, timeout=15)
        self.assertNotEqual(both.returncode, 0)


@unittest.skipIf(sys.platform == "win32", "macOS launchd tool")
class DeployCredentialTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.home = self.root / "home & <operator> ' $(false)"
        self.events = self.root / "events.jsonl"
        self.loaded_flag = self.root / "loaded"
        self.loaded_flag.write_text("")
        self.bin = self.root / "bin"
        self.job_bin = self.root / "job-bin"
        self.bin.mkdir()
        self.job_bin.mkdir()
        self.plist = self.home / "Library/LaunchAgents" / f"{LABEL}.plist"
        self.plist.parent.mkdir(parents=True)

        launchctl = self.bin / "launchctl"
        launchctl.write_text(f"#!{sys.executable}\n" + textwrap.dedent(f"""\
            import json, os, pathlib, sys
            flag = pathlib.Path({str(self.loaded_flag)!r})
            with open({str(self.events)!r}, 'a') as handle:
                handle.write(json.dumps({{'tool': 'launchctl', 'args': sys.argv[1:]}}) + '\\n')
            verb = sys.argv[1]
            if verb == 'print':
                sys.exit(0 if flag.exists() else 113)
            if verb == 'bootout':
                flag.unlink(missing_ok=True)
            if verb == 'bootstrap':
                if os.environ.get('FAKE_BOOTSTRAP_EXIT'):
                    sys.exit(int(os.environ['FAKE_BOOTSTRAP_EXIT']))
                flag.write_text('')
            """))
        launchctl.chmod(0o755)
        self.claude = self.job_bin / "claude"
        self.claude.write_text(f"#!{sys.executable}\n" + textwrap.dedent(f"""\
            import json, os, sys
            names = ('CLAUDE_CODE_OAUTH_TOKEN', 'ANTHROPIC_API_KEY')
            with open({str(self.events)!r}, 'a') as handle:
                handle.write(json.dumps({{'tool': 'claude', 'args': sys.argv[1:], 'cwd': os.getcwd(),
                    'env': {{name: os.environ.get(name) for name in names + ('JOB_SETTING', 'PATH', 'HOME')}}}}) + '\\n')
            held = [os.environ[name] for name in names if name in os.environ]
            if held == [os.environ.get('JOB_ACCEPTS')]:
                print('OK')
            else:
                # A real CLI may echo what it was given; the script must scrub it.
                sys.exit('x' * int(os.environ.get('JOB_ECHO_PAD', '0')) + '401 invalid credential ' + ' '.join(held))
            """))
        self.claude.chmod(0o755)
        self.env = dict(os.environ, HOME=str(self.home),
                        PATH=f"{self.bin}:/usr/bin:/bin")
        self.env.pop("FAKE_BOOTSTRAP_EXIT", None)

    def write_job(self, accepts=OAUTH, label=LABEL, **environment):
        job = {
            "Label": label,
            "ProgramArguments": ["/usr/bin/true"],
            "WorkingDirectory": str(self.root),
            "EnvironmentVariables": {
                "PATH": f"{self.job_bin}:/usr/bin:/bin", "JOB_SETTING": "keep & <me> ' $(false)",
                "JOB_ACCEPTS": accepts, **environment,
            },
        }
        plist = self.home / "Library/LaunchAgents" / f"{label}.plist"
        plist.write_bytes(plistlib.dumps(job))
        return plist.read_bytes()

    def run_script(self, *arguments, credential="", selector=("--label", LABEL), **environment):
        return subprocess.run([sys.executable, str(SCRIPT), "--stdin", *selector, *arguments],
                              input=credential, env=dict(self.env, **environment),
                              text=True, capture_output=True, timeout=30)

    def events_of(self, tool):
        if not self.events.exists():
            return []
        return [event for event in map(json.loads, self.events.read_text().splitlines()) if event["tool"] == tool]

    def backups(self):
        return sorted(self.plist.parent.glob(f"{self.plist.name}.bak-*"))

    def assert_secret_absent(self, result, secret):
        output = result.stdout + result.stderr
        body = secret[13:]  # after the sk-ant-xxx01- prefix, which is not secret
        for start in range(len(body) - 11):
            self.assertNotIn(body[start:start + 12], output, "a fragment of the credential leaked")

    # MARK: - Deploy

    def test_oauth_token_is_verified_written_private_and_reloaded(self):
        before = self.write_job(ANTHROPIC_API_KEY=API_KEY)
        result = self.run_script(credential=OAUTH + "\n")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assert_secret_absent(result, OAUTH)
        self.assertIn("-> CLAUDE_CODE_OAUTH_TOKEN", result.stdout)

        environment = plistlib.loads(self.plist.read_bytes())["EnvironmentVariables"]
        self.assertEqual(environment["CLAUDE_CODE_OAUTH_TOKEN"], OAUTH)
        self.assertNotIn("ANTHROPIC_API_KEY", environment, "the other credential variable must go")
        self.assertEqual(environment["JOB_SETTING"], "keep & <me> ' $(false)")
        self.assertEqual(stat.S_IMODE(self.plist.stat().st_mode), 0o600)

        [backup] = self.backups()
        self.assertEqual(backup.read_bytes(), before)
        self.assertEqual(stat.S_IMODE(backup.stat().st_mode), 0o600)
        self.assertEqual([p for p in self.plist.parent.iterdir() if p.name.endswith(".tmp")], [])

        [call] = self.events_of("claude")
        self.assertNotIn(OAUTH, json.dumps(call["args"]), "the credential must never be in argv")
        self.assertEqual(call["env"]["CLAUDE_CODE_OAUTH_TOKEN"], OAUTH)
        self.assertIsNone(call["env"]["ANTHROPIC_API_KEY"], "the test call must not see the old key")
        self.assertEqual(call["env"]["JOB_SETTING"], "keep & <me> ' $(false)", "the test call runs in the job's environment")
        self.assertEqual(call["env"]["HOME"], str(self.home))
        self.assertEqual(Path(call["cwd"]).resolve(), self.root.resolve())

        verbs = [event["args"][0] for event in self.events_of("launchctl")]
        self.assertEqual(verbs[-1], "bootstrap")
        self.assertLess(verbs.index("bootout"), verbs.index("bootstrap"))
        self.assertTrue(self.loaded_flag.exists())

    def test_repo_option_deploys_to_matching_canonical_plist(self):
        repo_label = "com.coord.conductor.org+widget"
        self.write_job(label=repo_label)
        result = self.run_script(credential=OAUTH, selector=("--repo", "Org/Widget"))
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        plist = self.home / "Library/LaunchAgents" / f"{repo_label}.plist"
        environment = plistlib.loads(plist.read_bytes())["EnvironmentVariables"]
        self.assertEqual(environment["CLAUDE_CODE_OAUTH_TOKEN"], OAUTH)

    def test_api_key_replaces_an_oauth_token(self):
        self.write_job(accepts=API_KEY, CLAUDE_CODE_OAUTH_TOKEN=OAUTH)
        result = self.run_script(credential=API_KEY)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        environment = plistlib.loads(self.plist.read_bytes())["EnvironmentVariables"]
        self.assertEqual(environment["ANTHROPIC_API_KEY"], API_KEY)
        self.assertNotIn("CLAUDE_CODE_OAUTH_TOKEN", environment)

    def test_conductor_claude_setting_selects_the_test_binary(self):
        elsewhere = self.root / "elsewhere"
        elsewhere.mkdir()
        custom = elsewhere / "my-claude"
        shutil.copy(self.claude, custom)
        self.claude.unlink()
        self.write_job(CONDUCTOR_CLAUDE=str(custom))
        result = self.run_script(credential=OAUTH)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn(str(custom), result.stdout)

    # MARK: - Refusals leave everything as it was

    def test_rejected_credential_changes_nothing_and_is_scrubbed(self):
        before = self.write_job(accepts="something else")
        result = self.run_script(credential=OAUTH)
        self.assertEqual(result.returncode, 3, result.stdout + result.stderr)
        self.assertIn("nothing changed", result.stdout)
        self.assertIn("<credential>", result.stdout, "the echoed credential is replaced, not dropped silently")
        self.assert_secret_absent(result, OAUTH)
        self.assertEqual(self.plist.read_bytes(), before)
        self.assertEqual(self.backups(), [])
        self.assertNotIn("bootout", [event["args"][0] for event in self.events_of("launchctl")])

    def test_credential_straddling_the_output_limit_is_still_scrubbed(self):
        # Codex P2 on #1935: truncating to 400 characters before scrubbing left a fragment.
        # Several pads put the cut before, inside and after the echoed credential.
        for pad in (250, 316, 340, 380):
            with self.subTest(pad=pad):
                before = self.write_job(accepts="something else", JOB_ECHO_PAD=str(pad))
                result = self.run_script(credential=OAUTH)
                self.assertEqual(result.returncode, 3, result.stdout + result.stderr)
                self.assert_secret_absent(result, OAUTH)
                self.assertEqual(self.plist.read_bytes(), before)

    def test_unrecognised_input_is_refused_before_any_call(self):
        before = self.write_job()
        result = self.run_script(credential="hunter2-not-a-credential")
        self.assertEqual(result.returncode, 2)
        self.assertNotIn("hunter2", result.stdout + result.stderr)
        self.assertEqual(self.events_of("claude"), [])
        self.assertEqual(self.events_of("launchctl"), [])
        self.assertEqual(self.plist.read_bytes(), before)

    def test_missing_plist_fails_without_a_call(self):
        result = self.run_script(credential=OAUTH)
        self.assertEqual(result.returncode, 3)
        self.assertIn("no launchd job plist", result.stdout)
        self.assertEqual(self.events_of("claude"), [])

    def test_failed_reload_reports_how_to_finish(self):
        self.write_job()
        result = self.run_script(credential=OAUTH, FAKE_BOOTSTRAP_EXIT="5")
        self.assertEqual(result.returncode, 4)
        self.assertIn("finish with: launchctl bootstrap", result.stdout)
        self.assert_secret_absent(result, OAUTH)
        environment = plistlib.loads(self.plist.read_bytes())["EnvironmentVariables"]
        self.assertEqual(environment["CLAUDE_CODE_OAUTH_TOKEN"], OAUTH, "the plist change stands")

    # MARK: - Check

    def test_check_sends_nothing_and_changes_nothing(self):
        before = self.write_job(CLAUDE_CODE_OAUTH_TOKEN=OAUTH)
        result = self.run_script("--check", credential=API_KEY)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assert_secret_absent(result, API_KEY)
        self.assert_secret_absent(result, OAUTH)
        self.assertIn("credential variables now: CLAUDE_CODE_OAUTH_TOKEN", result.stdout)
        self.assertIn("loaded", result.stdout)
        self.assertEqual(self.events_of("claude"), [])
        self.assertEqual(self.plist.read_bytes(), before)
        self.assertEqual(self.backups(), [])

    def test_check_accepts_no_credential(self):
        self.write_job()
        result = self.run_script("--check")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("no Claude credential", result.stdout)

    # MARK: - Remote command

    def test_remote_command_ships_the_source_and_no_credential(self):
        # Build the ssh command through a fake ssh that records it and runs it locally,
        # so the --target half is exercised exactly as a remote Mac would run it.
        ssh = self.bin / "ssh"
        ssh.write_text(f"#!{sys.executable}\n" + textwrap.dedent(f"""\
            import json, subprocess, sys
            command = sys.argv[-1]
            with open({str(self.events)!r}, 'a') as handle:
                handle.write(json.dumps({{'tool': 'ssh', 'args': sys.argv[1:]}}) + '\\n')
            sys.exit(subprocess.run(['/bin/sh', '-c', command], stdin=sys.stdin).returncode)
            """))
        ssh.chmod(0o755)
        (self.bin / "plutil").symlink_to("/usr/bin/plutil")
        (self.bin / "python3").symlink_to(sys.executable)  # the job runs /usr/bin/true, so python3 is used
        self.write_job()
        result = self.run_script("--host", "operator@box.local", credential=OAUTH)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assert_secret_absent(result, OAUTH)
        [call] = self.events_of("ssh")
        self.assertIn("operator@box.local", call["args"])
        self.assertNotIn(OAUTH, json.dumps(call["args"]), "the credential must travel on stdin only")
        self.assertIn("--target", call["args"][-1])
        environment = plistlib.loads(self.plist.read_bytes())["EnvironmentVariables"]
        self.assertEqual(environment["CLAUDE_CODE_OAUTH_TOKEN"], OAUTH)


if __name__ == "__main__":
    unittest.main()
