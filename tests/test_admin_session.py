import errno
import os
import sqlite3
import stat
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import accounts as accounts_module
from session_storage import SessionStorageError, prepare_storage


class AdminSessionTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.manager = accounts_module.AccountManager()
        self.manager.root = self.root
        self.fake_db = SimpleNamespace(get_account=AsyncMock(return_value=None), save_account=AsyncMock())

    async def asyncTearDown(self):
        self.temp.cleanup()

    def write_session(self, directory, name, user_id):
        directory.mkdir(parents=True, exist_ok=True)
        with sqlite3.connect(directory / f"{name}.session") as conn:
            conn.execute("CREATE TABLE sessions (user_id INTEGER)")
            conn.execute("INSERT INTO sessions VALUES (?)", (user_id,))

    async def test_existing_shared_session_binds_only_to_matching_admin(self):
        self.write_session(self.root / "qr-sessions", "dragon_spam_new_account", 42)
        self.write_session(self.root / "user-sessions", "user_42", None)
        with patch.dict(os.environ, {"ADMIN_ID": "42"}), patch.object(accounts_module, "db", self.fake_db):
            self.assertTrue(await self.manager.register_existing_admin(42))
            self.assertEqual(self.manager.session_location(42), (self.root / "qr-sessions", "dragon_spam_new_account"))
            self.assertEqual(self.manager.session_location(99), (self.root / "user-sessions", "user_99"))
        self.fake_db.save_account.assert_awaited_once_with(42, 42)
        self.assertTrue((self.root / "user-sessions" / "user_42.session").exists())

    async def test_different_account_is_not_registered(self):
        self.write_session(self.root / "qr-sessions", "dragon_spam_new_account", 99)
        with patch.dict(os.environ, {"ADMIN_ID": "42"}), patch.object(accounts_module, "db", self.fake_db):
            self.assertFalse(await self.manager.register_existing_admin(42))
        self.fake_db.save_account.assert_not_awaited()

    async def test_matching_per_user_session_takes_precedence(self):
        self.write_session(self.root / "qr-sessions", "dragon_spam_new_account", 42)
        self.write_session(self.root / "user-sessions", "user_42", 42)
        with patch.dict(os.environ, {"ADMIN_ID": "42"}):
            self.assertEqual(self.manager.session_location(42), (self.root / "user-sessions", "user_42"))

    async def test_startup_repairs_active_and_unfinished_sessions(self):
        legacy = self.root / "qr-sessions"
        regular = self.root / "user-sessions"
        self.write_session(legacy, "dragon_spam_new_account", 42)
        self.write_session(regular, "user_42", None)
        legacy_file = legacy / "dragon_spam_new_account.session"
        regular_file = regular / "user_42.session"
        legacy.chmod(0o755)
        regular.chmod(0o755)
        legacy_file.chmod(0o644)
        regular_file.chmod(0o644)

        with patch.dict(os.environ, {"ADMIN_ID": "42"}):
            self.manager.prepare_admin_storage(42)
            with patch.object(Path, "chmod", side_effect=PermissionError):
                self.manager.prepare_admin_storage(42)

        self.assertEqual(stat.S_IMODE(legacy.stat().st_mode), 0o700)
        self.assertEqual(stat.S_IMODE(regular.stat().st_mode), 0o700)
        self.assertEqual(stat.S_IMODE(legacy_file.stat().st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(regular_file.stat().st_mode), 0o600)
        self.assertEqual(self.manager.session_user_id(legacy_file), 42)
        self.assertIsNone(self.manager.session_user_id(regular_file))

    async def test_panel_can_deny_chmod_on_readable_session_directories(self):
        legacy = self.root / "qr-sessions"
        regular = self.root / "user-sessions"
        self.write_session(legacy, "dragon_spam_new_account", 42)
        legacy_file = legacy / "dragon_spam_new_account.session"
        legacy_file.chmod(0o600)
        legacy.chmod(0o755)
        regular.mkdir(mode=0o700)
        regular.chmod(0o755)
        env = {"ADMIN_ID": "42", "API_ID": "123", "API_HASH": "test"}

        with patch.dict(os.environ, env), patch.object(Path, "chmod", side_effect=PermissionError(errno.EPERM, "panel denied chmod")):
            self.manager.new_client(42)
            self.manager.new_client(99)
            with sqlite3.connect(legacy_file) as conn:
                conn.execute("PRAGMA journal_mode=DELETE")
                conn.execute("UPDATE sessions SET user_id = 43")
                journal = legacy_file.with_suffix(".session-journal")
                self.assertEqual(stat.S_IMODE(journal.stat().st_mode), 0o600)
                conn.rollback()

        self.assertEqual(self.manager.session_user_id(legacy_file), 42)

    async def test_panel_cannot_bypass_private_files_or_writable_directories(self):
        folder = self.root / "qr-sessions"
        self.write_session(folder, "dragon_spam_new_account", 42)
        sidecar = folder / "dragon_spam_new_account.session-wal"
        sidecar.touch()
        (folder / "dragon_spam_new_account.session").chmod(0o600)
        sidecar.chmod(0o644)
        denied = PermissionError(errno.EPERM, "panel denied chmod")

        folder.chmod(0o775)
        with patch.object(Path, "chmod", side_effect=denied), self.assertRaises(SessionStorageError) as error:
            prepare_storage(folder, "dragon_spam_new_account")
        self.assertEqual(error.exception.filename, str(folder))

        folder.chmod(0o755)
        with patch.object(Path, "chmod", side_effect=denied), self.assertRaises(SessionStorageError) as error:
            prepare_storage(folder, "dragon_spam_new_account")
        self.assertEqual(error.exception.filename, str(sidecar))

    async def test_panel_denied_directory_migrates_existing_admin_session(self):
        legacy = self.root / "qr-sessions"
        self.write_session(legacy, "dragon_spam_new_account", 42)
        legacy.chmod(0o777)
        original = legacy / "dragon_spam_new_account.session"
        original.chmod(0o600)
        denied = PermissionError(errno.EPERM, "panel denied chmod")
        env = {"ADMIN_ID": "42", "API_ID": "123", "API_HASH": "test"}

        with patch.dict(os.environ, env), patch.object(Path, "chmod", side_effect=denied):
            with self.assertLogs("accounts", "INFO"):
                self.manager.prepare_admin_storage(42)
            client = self.manager.new_client(42)
            restarted = accounts_module.AccountManager()
            restarted.root = self.root
            self.assertEqual(restarted.session_location(42), (self.manager.recovery_folder, "user_42"))

        recovered = self.manager.recovery_folder / "user_42.session"
        self.assertEqual(Path(client.workdir), recovered.parent)
        self.assertEqual(self.manager.session_user_id(recovered), 42)
        self.assertEqual(self.manager.session_user_id(original), 42)
        self.assertEqual(stat.S_IMODE(recovered.stat().st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(recovered.parent.stat().st_mode), 0o700)

    async def test_panel_denied_directory_can_start_new_qr_in_private_storage(self):
        regular = self.root / "user-sessions"
        regular.mkdir()
        regular.chmod(0o777)
        denied = PermissionError(errno.EPERM, "panel denied chmod")
        client = SimpleNamespace(workdir=self.manager.recovery_folder, name="user_99", connect=AsyncMock(return_value=False))
        qr = SimpleNamespace(recreate=AsyncMock())

        with patch.dict(os.environ, {"API_ID": "123", "API_HASH": "test"}), \
                patch.object(Path, "chmod", side_effect=denied), \
                patch.object(accounts_module, "Client", return_value=client) as factory, \
                patch.object(accounts_module, "QRLogin", return_value=qr), self.assertLogs("accounts"):
            self.assertIs(await self.manager.begin_qr(99), qr)

        self.assertEqual(Path(factory.call_args.kwargs["workdir"]), self.manager.recovery_folder)
        qr.recreate.assert_awaited_once()
