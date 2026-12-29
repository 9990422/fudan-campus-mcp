import subprocess
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from fdu_mcp import credentials

REPO_ROOT = Path(__file__).resolve().parents[1]


class CredentialPresenceTests(unittest.TestCase):
    def test_windows_metadata_only(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            cred_file = root / credentials.WIN_CREDENTIAL_FILE
            fake_crypt = MagicMock()
            with (
                patch.object(credentials.sys, "platform", "win32"),
                patch.object(credentials, "win32crypt", fake_crypt),
                patch.object(Path, "read_bytes", side_effect=AssertionError("must not read secret")),
            ):
                self.assertEqual(credentials.configured_modules(root), set())

                cred_file.write_bytes(b"")
                self.assertEqual(credentials.configured_modules(root), set())

                cred_file.write_bytes(b"ciphertext")
                self.assertEqual(credentials.configured_modules(root), {"ecard"})
                fake_crypt.CryptUnprotectData.assert_not_called()

                cred_file.unlink()
                cred_file.mkdir()
                self.assertEqual(credentials.configured_modules(root), set())

            with (
                patch.object(credentials.sys, "platform", "win32"),
                patch.object(credentials, "win32crypt", None),
            ):
                cred_file.rmdir()
                cred_file.write_bytes(b"ciphertext")
                self.assertEqual(credentials.configured_modules(root), set())

            with (
                patch.object(credentials.sys, "platform", "win32"),
                patch.object(credentials, "win32crypt", fake_crypt),
                patch.object(Path, "stat", side_effect=OSError("boom")),
            ):
                self.assertEqual(credentials.configured_modules(root), set())

    def test_mac_exists_check(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            helper = root / "keychain-helper"
            with (
                patch.object(credentials.sys, "platform", "darwin"),
                patch.object(credentials.subprocess, "run") as run,
            ):
                self.assertEqual(credentials.configured_modules(root), set())
                run.assert_not_called()

                helper.write_text("#!/bin/sh\nexit 0\n")
                run.return_value = SimpleNamespace(returncode=0)
                self.assertEqual(credentials.configured_modules(root), {"ecard"})
                run.assert_called_once_with(
                    [str(helper), "exists"],
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    timeout=credentials.CHECK_TIMEOUT,
                    check=False,
                )

                for code in (44, 64, 1):
                    run.return_value = SimpleNamespace(returncode=code)
                    self.assertEqual(credentials.configured_modules(root), set())

                run.side_effect = subprocess.TimeoutExpired(cmd=[str(helper), "exists"], timeout=2)
                self.assertEqual(credentials.configured_modules(root), set())

                run.side_effect = OSError("permission denied")
                self.assertEqual(credentials.configured_modules(root), set())

    def test_linux_check_marker_and_sudo(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            uis_helper = root / "read-rn-credential"
            mail_helper = root / "read-rn-mail-credential"
            uis_helper.write_text("#!/bin/sh\nset -eu\n# fdu-mcp-supports-check\n")
            mail_helper.write_text("#!/bin/sh\nset -eu\n# fdu-mcp-supports-check\n")

            with (
                patch.object(credentials.sys, "platform", "linux"),
                patch.object(credentials, "RN_HELPER", uis_helper),
                patch.object(credentials, "RN_MAIL_HELPER", mail_helper),
                patch.object(credentials.subprocess, "run") as run,
            ):
                run.return_value = SimpleNamespace(returncode=0)
                self.assertEqual(credentials.configured_modules(root), {"ecard", "mail"})
                self.assertEqual(run.call_count, 2)
                self.assertEqual(
                    run.call_args_list[0].args[0],
                    ["/usr/bin/sudo", "-n", str(uis_helper), "--check"],
                )
                self.assertEqual(
                    run.call_args_list[1].args[0],
                    ["/usr/bin/sudo", "-n", str(mail_helper), "--check"],
                )
                for call in run.call_args_list:
                    self.assertEqual(call.kwargs["stdin"], subprocess.DEVNULL)
                    self.assertEqual(call.kwargs["stdout"], subprocess.DEVNULL)
                    self.assertEqual(call.kwargs["stderr"], subprocess.DEVNULL)
                    self.assertEqual(call.kwargs["timeout"], credentials.CHECK_TIMEOUT)
                    self.assertFalse(call.kwargs["check"])

                run.side_effect = [
                    SimpleNamespace(returncode=0),
                    SimpleNamespace(returncode=44),
                ]
                self.assertEqual(credentials.configured_modules(root), {"ecard"})

                run.side_effect = [
                    subprocess.TimeoutExpired(cmd="sudo", timeout=2),
                    SimpleNamespace(returncode=0),
                ]
                self.assertEqual(credentials.configured_modules(root), {"mail"})

                run.side_effect = [
                    OSError("no sudo"),
                    SimpleNamespace(returncode=1),
                ]
                self.assertEqual(credentials.configured_modules(root), set())

    def test_linux_refuses_old_or_unreadable_helper(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            uis_helper = root / "read-rn-credential"
            mail_helper = root / "read-rn-mail-credential"
            uis_helper.write_text("#!/bin/sh\nset -eu\nexec /usr/bin/systemd-creds decrypt x -\n")
            mail_helper.write_text("#!/bin/sh\n# fdu-mcp-supports-check-disabled\n")

            with (
                patch.object(credentials.sys, "platform", "linux"),
                patch.object(credentials, "RN_HELPER", uis_helper),
                patch.object(credentials, "RN_MAIL_HELPER", mail_helper),
                patch.object(credentials.subprocess, "run") as run,
            ):
                self.assertEqual(credentials.configured_modules(root), set())
                run.assert_not_called()

            with (
                patch.object(credentials.sys, "platform", "linux"),
                patch.object(credentials, "RN_HELPER", root / "missing"),
                patch.object(credentials, "RN_MAIL_HELPER", mail_helper),
                patch.object(Path, "open", side_effect=PermissionError("denied")),
                patch.object(credentials.subprocess, "run") as run,
            ):
                self.assertEqual(credentials.configured_modules(root), set())
                run.assert_not_called()

    def test_unknown_platform(self):
        with tempfile.TemporaryDirectory() as folder:
            with patch.object(credentials.sys, "platform", "freebsd"):
                self.assertEqual(credentials.configured_modules(Path(folder)), set())

    @unittest.skipUnless(Path("/bin/sh").is_file(), "POSIX shell required")
    def test_linux_helper_scripts_check_and_legacy_read(self):
        cases = (
            ("read-rn-credential", "/var/lib/fudan-mcp-secrets/fudan-uis.cred", "fudan-uis"),
            ("read-rn-mail-credential", "/var/lib/fudan-mcp-secrets/fudan-mail.cred", "fudan-mail"),
        )
        for name, secret_path, cred_name in cases:
            with self.subTest(helper=name), tempfile.TemporaryDirectory() as folder:
                tmp = Path(folder)
                original = (REPO_ROOT / "deploy" / name).read_bytes()
                self.assertIn(credentials.RN_CHECK_MARKER, original.splitlines())

                fake_creds = tmp / "fake-systemd-creds"
                invoked = tmp / "invoked"
                fake_creds.write_text(
                    f"#!/bin/sh\nprintf '%s' \"$*\" > '{invoked}'\nprintf 'mock-output'\n",
                )
                fake_creds.chmod(0o700)

                secret = tmp / "secret.cred"
                script = tmp / name
                text = original.decode("utf-8").replace(secret_path, str(secret))
                text = text.replace("/usr/bin/systemd-creds", str(fake_creds))
                script.write_text(text)
                script.chmod(0o700)

                # Missing file
                res = subprocess.run(["/bin/sh", str(script), "--check"], capture_output=True, check=False)
                self.assertEqual(res.returncode, 44)
                self.assertEqual(res.stdout, b"")
                self.assertFalse(invoked.exists())

                # Empty file
                secret.write_bytes(b"")
                res = subprocess.run(["/bin/sh", str(script), "--check"], capture_output=True, check=False)
                self.assertEqual(res.returncode, 44)
                self.assertEqual(res.stdout, b"")
                self.assertFalse(invoked.exists())

                # Directory
                secret.unlink()
                secret.mkdir()
                res = subprocess.run(["/bin/sh", str(script), "--check"], capture_output=True, check=False)
                self.assertEqual(res.returncode, 44)
                self.assertEqual(res.stdout, b"")
                self.assertFalse(invoked.exists())

                # Non-empty regular file
                secret.rmdir()
                secret.write_bytes(b"encrypted-placeholder")
                res = subprocess.run(["/bin/sh", str(script), "--check"], capture_output=True, check=False)
                self.assertEqual(res.returncode, 0)
                self.assertEqual(res.stdout, b"")
                self.assertFalse(invoked.exists())

                # Unexpected args fail closed
                for args in (["--check", "extra"], ["--other"], [""]):
                    res = subprocess.run(["/bin/sh", str(script), *args], capture_output=True, check=False)
                    self.assertEqual(res.returncode, 64)
                    self.assertFalse(invoked.exists())

                # No-arg read unchanged
                res = subprocess.run(["/bin/sh", str(script)], capture_output=True, check=False)
                self.assertEqual(res.returncode, 0)
                self.assertEqual(res.stdout, b"mock-output")
                self.assertEqual(invoked.read_text(), f"--name={cred_name} decrypt {secret} -")

    def test_mac_swift_and_sudoers_contracts(self):
        swift = (REPO_ROOT / "native/keychain.swift").read_text(encoding="utf-8")
        self.assertIn('case "exists":', swift)
        exists_block = swift.split('case "exists":', 1)[1].split('case "remove":', 1)[0]
        self.assertIn("kSecReturnData as String] = false", exists_block)
        self.assertIn("kSecReturnAttributes as String] = false", exists_block)
        self.assertIn("context.interactionNotAllowed = true", exists_block)
        self.assertIn("kSecUseAuthenticationContext as String] = context", exists_block)
        self.assertIn("SecItemCopyMatching(query as CFDictionary, nil)", exists_block)

        creds_sudoers = (REPO_ROOT / "deploy/rn-credentials.sudoers").read_text(encoding="utf-8")
        self.assertIn(
            '/opt/fudan-course-mcp/deploy/read-rn-credential "", '
            "/opt/fudan-course-mcp/deploy/read-rn-credential --check",
            creds_sudoers,
        )
        self.assertNotIn("read-rn-forum-credential --check", creds_sudoers)
        self.assertNotIn("*", creds_sudoers)

        mail_sudoers = (REPO_ROOT / "deploy/rn-mail-credential.sudoers").read_text(encoding="utf-8")
        self.assertIn(
            '/opt/fudan-course-mcp/deploy/read-rn-mail-credential "", '
            "/opt/fudan-course-mcp/deploy/read-rn-mail-credential --check",
            mail_sudoers,
        )
        self.assertNotIn("*", mail_sudoers)


if __name__ == "__main__":
    unittest.main()
