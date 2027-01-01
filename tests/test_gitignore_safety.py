"""What `smart-drive gitignore` must not get wrong: a secret that slips through, and work that git stops showing.

Regressions, each found by trying the managed block with real git:
- `id_rsa`, `*.p12`, a service account's JSON were neither ignored nor reported, nor was a key in a settings file;
- `build/`, `env/`, `target/` hid source code of that name without a word;
- the block came last, so it overruled the user's own `!public.pem`;
- `.env.dist` and `credentials.example.json`, which hold no values, were ignored;
- a file below a folder with a non-English name was not looked at.
"""

from __future__ import annotations

import contextlib
import io
import json
import subprocess
import tempfile
import unittest
from pathlib import Path
from typing import List

from smart_drive.cli.main import main
from smart_drive.core.gitignore import (
    MANAGED_HEADER,
    apply_repo,
    audit_repo,
    generate_managed_block,
    git_available,
    is_secret_path,
    merge_managed_block,
)

# Put together here, so that this file holds nothing that looks like a secret
TOKEN = "gh" + "p_" + "aB3dE5fG7hI9jK1lM3nO5pQ7rS9tU1vW3xY5"
GOOGLE_KEY = "AI" + "za" + "SyQ7dMx2RkWbTn9LcVhPz4JgYfEa8UsKoXi"
KEY_BLOCK = "-----BEGIN " + "PRIVATE KEY-----"
JWT_VALUE = "q8Zr2LmX" + "94vTnB7w"


@unittest.skipUnless(git_available(), "git executable not found")
class _Repo(unittest.TestCase):
    def setUp(self) -> None:
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.repo = Path(scratch.name).resolve() / "repo"
        self.repo.mkdir()
        self.git("init", "-q")

    def git(self, *args: str) -> str:
        identity = ["-c", "user.name=t", "-c", "user.email=t@t", "-c", "commit.gpgsign=false"]
        res = subprocess.run(
            ["git", "-C", str(self.repo), *identity, *args], capture_output=True, encoding="utf-8", check=False
        )
        return res.stdout

    def write(self, *paths: str, text: str = "x\n") -> None:
        for path in paths:
            target = self.repo / path
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(text, encoding="utf-8")

    def shown(self) -> List[str]:
        """The files git would add."""
        return [p for p in self.git("ls-files", "-z", "--others", "--exclude-standard").split("\0") if p]

    def run_cli(self, *args: str) -> str:
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            main(["gitignore", *args])
        return out.getvalue()


class TestSecretFiles(_Repo):
    SECRET = (
        "id_rsa", "keys/id_ed25519", "cert.p12", "cert.pfx", "release.jks", "app.keystore", ".netrc", ".pypirc",
        "client_secret_1.json", "my-service-account-key.json", "app-firebase-adminsdk-1.json", "secrets.json",
        ".streamlit/secrets.toml", "local.settings.json", "kubeconfig", "server.pem", "server.key", ".env",
        ".env.local", "credentials.json",
    )  # fmt: skip
    HARMLESS = (
        "id_rsa.pub", "debug.keystore", ".env.example", ".env.dist", ".env.defaults", ".env.local.example",
        ".env.test.sample", "credentials.example.json", "credentialsSchema.json", ".npmrc", ".envrc", "app/keys.py",
    )  # fmt: skip

    def test_git_ignores_the_secrets_and_keeps_the_templates(self) -> None:
        self.write(*self.SECRET, *self.HARMLESS)
        apply_repo(str(self.repo), dry_run=False)
        self.assertEqual(set(self.shown()), {*self.HARMLESS, ".gitignore"})

    def test_the_audit_judges_names_the_same_way(self) -> None:
        for path in self.SECRET:
            self.assertTrue(is_secret_path(path), path)
        for path in self.HARMLESS:
            self.assertFalse(is_secret_path(path), path)

    def test_a_tracked_secret_below_a_folder_with_a_vietnamese_name_is_reported(self) -> None:
        self.write("Bài tập/id_rsa", "Bài tập/.env")
        self.git("add", "-f", ".")
        found = {item["path"] for item in audit_repo(str(self.repo)).tracked_secrets}
        self.assertEqual(found, {"Bài tập/id_rsa", "Bài tập/.env"})


class TestSecretsInsideFiles(_Repo):
    def places(self) -> dict:
        found = audit_repo(str(self.repo)).secrets_in_files
        assert found is not None
        return {(item["path"], item["line"]): item["what"] for item in found}

    def test_a_key_in_a_settings_file_or_in_code_is_found(self) -> None:
        self.write("src/main/resources/application.properties", text=f"server.port=8080\njwt.secret={JWT_VALUE}\n")
        self.write("config/app.yml", text=f'db:\n  password: "{JWT_VALUE}"  # local\n')
        self.write("bot.py", text=f'TOKEN = "{TOKEN}"\n')
        self.write("deploy/key.txt", text=KEY_BLOCK + "\n")
        self.write("deploy/app.py", text=f'KEY = "{GOOGLE_KEY}"\n')
        self.write("deploy/account.json", text='{"private": "' + KEY_BLOCK + "\\n" + "MIIEvQIBADANBgkqhkiG9w0B" + '"}\n')
        self.git("add", "bot.py")  # the others are new: what a commit would take along counts too
        self.assertEqual(
            self.places(),
            {
                ("src/main/resources/application.properties", 2): "value of jwt.secret",
                ("config/app.yml", 2): "value of password",
                ("bot.py", 1): "GitHub token",
                ("deploy/key.txt", 1): "private key",
                ("deploy/app.py", 1): "Google API key",
                ("deploy/account.json", 1): "private key",
            },
        )

    def test_placeholders_labels_and_tests_are_left_alone(self) -> None:
        self.write(
            "app.yml",
            text="password: ${DB_PASSWORD}\ntoken: <your-token-here>\nsecret: changeme123\napi_key: null\n"
            "access_token: https://auth.test/oauth2/token1\n# password: old" + JWT_VALUE + "\nid-token: write\n"
            "POSTGRES_PASSWORD: postgres\n",
        )
        self.write("i18n/vi.json", text='{"password": "Mật khẩu của bạn", "forgotPassword": "Passwort"}\n')
        self.write("application-example.yml", "tests/fixtures/app.yml", text=f"password: {JWT_VALUE}\n")
        self.write("tests/key.txt", text=KEY_BLOCK + "\n")
        self.write(".cargo/config.toml", text="link-args = \"publicKeyToken='6595b64144ccf1df' language='*'\"\n")
        self.write("messages_en_US.properties", text="prompt.password=Password:\n")
        self.write("risk.md", text="ta" + "sk-proj-Move4-the-Old-build-Folder-away-Now9\n")
        self.write(
            "samples.py",
            text=f'A = "gh" "p_"\nB = "{"gh" + "p_"}1234567890abcdefghijABCDEFGHIJKLMNOP"\n'
            f'C = "{"sk" + "-proj-"}my-own-key-for-this-one-only-123"\nif line.startswith("{KEY_BLOCK}"): pass\n',
        )
        self.write("docs.md", text="AKIA" + "IOSFODNN7EXAMPLE\ngh" + "p_" + "x" * 36 + "\n")
        self.assertEqual(self.places(), {})

    def test_the_value_is_never_shown_and_the_file_is_neither_ignored_nor_untracked(self) -> None:
        self.write("application.properties", text=f"jwt.secret={JWT_VALUE}\n")
        self.git("add", ".")
        self.git("commit", "-qm", "x")
        text, data = self.run_cli("audit", str(self.repo)), self.run_cli("audit", str(self.repo), "--json")
        self.assertIn("application.properties:1 (value of jwt.secret)", text)
        self.assertNotIn(JWT_VALUE, text + data)
        apply_repo(str(self.repo), dry_run=False, untrack=True)
        self.assertEqual(self.git("ls-files").split(), ["application.properties"])


class TestSourceStaysVisible(_Repo):
    def test_source_in_a_folder_named_like_build_output_is_kept_and_real_output_is_ignored(self) -> None:
        source = (
            "src/main/java/com/shop/build/Maker.java", "src/target/aim.rs", "env/cartpole.py", "src/out/print.js",
            "tools/bin/Run.cs", "src/a[1]/build/x.py",
        )  # fmt: skip
        output = (
            "build/lib/app.py", "target/debug/build/x.rs", "web/dist/app.js", "web/build/index.ts",
            "App/obj/App.AssemblyInfo.cs", "web/env/lib/site.py",
        )  # fmt: skip
        self.write("pyproject.toml", "pom.xml", "Cargo.toml", "web/package.json", "App/App.csproj", *source, *output)
        self.write("web/env/pyvenv.cfg")
        res = apply_repo(str(self.repo), dry_run=False)
        shown = self.shown()
        self.assertEqual([p for p in source if p not in shown], [])
        self.assertEqual([p for p in output if p in shown], [])
        self.assertIn("env", res.source_folders)
        # New code put there later is seen as well, in a package that did not exist yet too
        self.write("env/maze.py", "src/main/java/com/shop/order/build/New.java")
        self.assertIn("env/maze.py", self.shown())
        self.assertIn("src/main/java/com/shop/order/build/New.java", self.shown())

    def test_source_an_older_block_hides_is_reported_and_brought_back(self) -> None:
        old = MANAGED_HEADER + "\nenv/\nbuild/\n# <<< smart-drive managed <<<\nprivate/\n"
        self.write(".gitignore", text=old)
        self.write("pyproject.toml", "env/cartpole.py", "private/build/mine.py")
        self.assertEqual(self.shown(), [".gitignore", "pyproject.toml"])
        self.assertEqual(audit_repo(str(self.repo)).hidden_source, ["env"])
        self.assertIn("Source code hidden from git", self.run_cli("audit", str(self.repo)))
        apply_repo(str(self.repo), dry_run=False)
        self.assertIn("env/cartpole.py", self.shown())
        self.assertNotIn("private/build/mine.py", self.shown())
        self.assertEqual(audit_repo(str(self.repo)).hidden_source, [])

    def test_what_the_user_ignores_stays_ignored(self) -> None:
        self.write(".gitignore", text="env/\n")
        self.write("pyproject.toml", "env/cartpole.py")
        apply_repo(str(self.repo), dry_run=False)
        self.assertNotIn("env/cartpole.py", self.shown())

    def test_the_preview_lists_what_git_would_no_longer_show(self) -> None:
        self.write("pyproject.toml", "build/notes.txt", "run.log", "main.py")
        before = sorted(p.name for p in self.repo.iterdir())
        res = apply_repo(str(self.repo))
        self.assertEqual(res.newly_ignored["build/"], {"count": 1, "sample": ["build/notes.txt"]})
        self.assertEqual(set(res.newly_ignored), {"build/", "*.log"})
        self.assertIn("build/notes.txt", self.run_cli("apply", str(self.repo)))
        self.assertEqual(sorted(p.name for p in self.repo.iterdir()), before)


class TestTheUserHasTheLastWord(_Repo):
    def test_their_exceptions_count(self) -> None:
        self.write(".gitignore", text="*.cache\n!public.pem\n!*.log\n")
        self.write("public.pem", "private.pem", "run.log", "a.cache")
        apply_repo(str(self.repo), dry_run=False)
        self.assertEqual(self.shown(), [".gitignore", "public.pem", "run.log"])

    def test_an_older_block_at_the_end_moves_up_once(self) -> None:
        block = generate_managed_block(["python"])
        for content in ("!public.pem\n\n" + block, "!public.pem\n\n" + block + "\n# later\n*.cache\n"):
            merged = merge_managed_block(content, block)
            self.assertTrue(merged.startswith(block + "\n!public.pem\n"))
            self.assertEqual("*.cache" in content, merged.endswith("\n# later\n*.cache\n"))
            self.assertEqual(merge_managed_block(merged, block), merged)

    def test_a_byte_order_mark_stays_in_front(self) -> None:
        block = generate_managed_block([])
        merged = merge_managed_block("\ufeffmine/\n", block)
        self.assertTrue(merged.startswith("\ufeff" + MANAGED_HEADER))
        self.assertTrue(merged.endswith("\n\nmine/\n"))
        self.assertEqual(merged.count("\ufeff"), 1)


class TestJsonOutput(_Repo):
    def test_the_new_fields_are_in_the_json(self) -> None:
        self.write("pyproject.toml", "build/a.txt")
        self.assertIn("newly_ignored", json.loads(self.run_cli("apply", str(self.repo), "--json")))
        audit = json.loads(self.run_cli("audit", str(self.repo), "--json"))[0]
        self.assertEqual((audit["secrets_in_files"], audit["hidden_source"]), ([], []))


if __name__ == "__main__":
    unittest.main()
