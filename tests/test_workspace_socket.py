"""Linux socket activation, provisioning and recovery in a private temp tree."""
import os
import secrets
import socket
import subprocess
import sys
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
from uuid import uuid4

from tests.auth_support import protected_env
from usermgr_client import SessionIdentity
from workspace import migrate, provision, provision_store, workspaces


@unittest.skipUnless(sys.platform.startswith("linux"), "Requires Linux SO_PEERCRED")
class WorkspaceSocketTest(unittest.TestCase):
    def test_socket_activation_first_access_and_failures(self):
        import common

        with TemporaryDirectory() as folder:
            root = Path(folder).resolve()
            base, history = root / "data" / "ed.db", root / "records" / "history.db"
            for directory in (base.parent, history.parent):
                directory.mkdir(mode=0o700)
            with patch.object(common, "ensure_directories"):
                migrate.prepare(base, history, new=True)

            path = str(root / "provision.sock")
            actor = SessionIdentity(str(uuid4()), "User", "edscanner", secrets.token_urlsafe(32))
            other = replace(actor, user_id=str(uuid4()), role="Admin")
            # The systemd socket unit normally supplies fd 3. Only UserMgr
            # revalidation is substituted. Use a child to preserve runner fds.
            with socket.socket(socket.AF_UNIX) as listener:
                listener.bind(path)
                os.chmod(path, 0o600)
                listener.listen(10)
                env = {
                    **os.environ, **protected_env(root), "EDSCANNER_DB_PATH": str(base),
                    "EDSCANNER_PROVISION_SOCKET": path, "LISTEN_FDS": "1", "SSLKEYLOGFILE": "",
                }
                cmd = [sys.executable, "-B", "-c", """
import os, sys
from pathlib import Path
from usermgr_client import Revalidator
from workspace import provisioner
os.dup2(int(sys.argv[1]), 3)
os.environ["LISTEN_PID"] = str(os.getpid())
Revalidator.is_active = lambda self, actor: actor.session_id == sys.argv[3]
provisioner.serve(Path(sys.argv[2]))
""", str(listener.fileno()), str(history), actor.session_id]
                with subprocess.Popen(cmd, env=env, pass_fds=(listener.fileno(),)) as helper:
                    try:
                        self.exercise(path, base, history, actor, other)
                    finally:
                        helper.terminate()
            provision_store.verify(base, history)

    def exercise(self, path, base, history, actor, other):
        def visit(user):
            provision.request_workspace(path, user)
            return workspaces.personal_path(base, user.user_id)

        for bad in (replace(actor, app_id="other"), replace(actor, session_id=secrets.token_urlsafe(32))):
            with self.assertRaises(workspaces.WorkspaceError):
                visit(bad)
            self.assertTrue(provision.missing_binding(base, actor.user_id))
        with ThreadPoolExecutor(max_workers=4) as pool:
            first, second, third, fourth = pool.map(visit, (actor, other, actor, other))
        self.assertEqual((first, second), (third, fourth))
        self.assertNotEqual(first, second)
        self.assertEqual(set(workspaces.users_dir(base).iterdir()), {first, second})
        provision_store.verify(base, history)

        # Losing the map entry alone must never result in a fresh workspace.
        with closing(provision_store.connect(workspaces.map_path(base))) as db, db:
            row = db.execute("SELECT * FROM bindings WHERE uuid=?", (actor.user_id,)).fetchone()
            db.execute("DELETE FROM bindings WHERE uuid=?", (actor.user_id,))
        self.assertTrue(provision.missing_binding(base, actor.user_id))
        with self.assertRaises(workspaces.WorkspaceError):
            visit(actor)
        with closing(provision_store.connect(workspaces.map_path(base))) as db, db:
            db.execute("INSERT INTO bindings VALUES (?,?,?,?)", row)
        self.assertEqual(visit(actor), first)
        os.chmod(path, 0o666)
        with self.assertRaises(workspaces.WorkspaceError):
            visit(actor)
