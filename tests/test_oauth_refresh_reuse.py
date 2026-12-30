"""Tests for the opt-in OAuth refresh-reuse mode (``TASK_GATEWAY_OAUTH_REFRESH_REUSE=1``).

Default strict behavior (post-grace replay -> revoke the whole token family) stays covered
by ``tests/test_oauth_and_mcp.py`` and ``tests/test_zero_io_handshake.py``. These tests
verify the opt-in mode never revokes a family when a stale refresh token is reused, keeps
rotated tombstone rows until their own expiry, honors ``gateway.env`` / ``env_overrides``,
preserves manual ``/ui`` revocation, and derives module defaults from the env flag.
"""

from __future__ import annotations

import base64
import contextlib
import hashlib
import json
import os
import secrets
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from gateway import mcp_server, oauth_server, task_gateway


def _pkce_pair() -> tuple[str, str]:
    verifier = secrets.token_urlsafe(40)
    challenge = (
        base64.urlsafe_b64encode(hashlib.sha256(verifier.encode("ascii")).digest())
        .rstrip(b"=")
        .decode("ascii")
    )
    return verifier, challenge


def _mint_pair(store: mcp_server.OAuthStore, client_id: str, cb_uri: str) -> dict:
    verifier, challenge = _pkce_pair()
    code = store.create_code(
        client_id=client_id,
        redirect_uri=cb_uri,
        code_challenge=challenge,
        resource="",
        scope="mcp:tools",
    )
    tok = store.exchange_code(code=code, client_id=client_id, redirect_uri=cb_uri, code_verifier=verifier)
    assert tok is not None
    return tok


class TestOAuthRefreshReuseMode(unittest.TestCase):
    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory(prefix="gb_oauth_reuse_")
        self.db_path = Path(self._td.name) / "oauth.db"
        self.api_token = secrets.token_hex(32)
        self.cb_uri = "https://client.example/oauth/callback"
        self.store = mcp_server.OAuthStore(self.db_path, self.api_token, refresh_grace_sec=0.05)
        self.client_id = self.store.register_client("ReuseClient", [self.cb_uri])["client_id"]

    def tearDown(self) -> None:
        try:
            self.store.close()
        finally:
            self._td.cleanup()

    def test_stale_refresh_reuse_mints_new_pair_without_revoking_family(self) -> None:
        revoked: list[object] = []
        self.store.add_on_revoke_callback(lambda *a: revoked.append(a))
        t1 = _mint_pair(self.store, self.client_id, self.cb_uri)
        t2 = self.store.refresh(refresh_token=t1["refresh_token"], client_id=self.client_id)
        self.assertIsNotNone(t2)
        assert t2 is not None

        time.sleep(0.08)  # well past refresh_grace_sec=0.05 -> strict mode would revoke the family
        with mock.patch.object(oauth_server, "OAUTH_REFRESH_REUSE", True):
            # Repeated stale-token retries all succeed and never invalidate the rotated pair.
            for _ in range(2):
                replayed = self.store.refresh(refresh_token=t1["refresh_token"], client_id=self.client_id)
                self.assertIsNotNone(replayed)
                assert replayed is not None
                self.assertTrue(self.store.verify_access_token(replayed["access_token"]))
                self.assertTrue(self.store.verify_access_token(t2["access_token"]))

        self.assertEqual(revoked, [])
        # Family is intact: the previously rotated refresh token still rotates normally.
        t3 = self.store.refresh(refresh_token=t2["refresh_token"], client_id=self.client_id)
        self.assertIsNotNone(t3)

    def test_reuse_mode_does_not_age_prune_rotated_rows(self) -> None:
        t1 = _mint_pair(self.store, self.client_id, self.cb_uri)
        t2 = self.store.refresh(refresh_token=t1["refresh_token"], client_id=self.client_id)
        self.assertIsNotNone(t2)
        assert t2 is not None
        # Age the rotated t1 tombstone far beyond the strict-mode 24h replay-retention window.
        t1_hash = oauth_server._sha256_hex(t1["refresh_token"])
        with contextlib.closing(sqlite3.connect(self.db_path)) as conn:
            conn.execute("UPDATE oauth_tokens SET rotated_at=? WHERE refresh_hash=?", (time.time() - 10 * 86400, t1_hash))
            conn.commit()
        with mock.patch.object(oauth_server, "OAUTH_REFRESH_REUSE", True):
            t3 = self.store.refresh(refresh_token=t2["refresh_token"], client_id=self.client_id)
            self.assertIsNotNone(t3)
            # Stale t1 refresh token survived the prune triggered above and still rotates.
            t4 = self.store.refresh(refresh_token=t1["refresh_token"], client_id=self.client_id)
            self.assertIsNotNone(t4)
            assert t4 is not None
            self.assertTrue(self.store.verify_access_token(t4["access_token"]))

    def test_manual_revoke_still_revokes_family_in_reuse_mode(self) -> None:
        store = mcp_server.OAuthStore(
            Path(self._td.name) / "oauth_manual_revoke.db",
            self.api_token,
            refresh_grace_sec=0.05,
            refresh_reuse=True,
        )
        try:
            cid = store.register_client("ManualRevokeClient", [self.cb_uri])["client_id"]
            t1 = _mint_pair(store, cid, self.cb_uri)
            t2 = store.refresh(refresh_token=t1["refresh_token"], client_id=cid)
            self.assertIsNotNone(t2)
            assert t2 is not None
            grants = store.list_grants()
            self.assertEqual(len(grants), 1)
            fid = grants[0]["family_id"]

            revoked_rows = store.revoke_grant(fid)
            self.assertGreaterEqual(revoked_rows, 2)
            self.assertFalse(store.verify_access_token(t1["access_token"]))
            self.assertFalse(store.verify_access_token(t2["access_token"]))
            self.assertIsNone(store.refresh(refresh_token=t1["refresh_token"], client_id=cid))
            self.assertIsNone(store.refresh(refresh_token=t2["refresh_token"], client_id=cid))
        finally:
            store.close()

    def test_gateway_env_and_create_app_enable_refresh_reuse_without_process_env(self) -> None:
        with tempfile.TemporaryDirectory(prefix="gb_oauth_env_") as td:
            root = Path(td).resolve()
            ws = root / "ws"
            home = root / "home"
            ws.mkdir()
            home.mkdir()
            tok = secrets.token_hex(32)
            (home / "gateway.env").write_text(
                f"TASK_GATEWAY_TOKEN={tok}\n"
                f"TASK_GATEWAY_WORKSPACE_ROOT={ws}\n"
                "TASK_GATEWAY_OAUTH_REFRESH_REUSE=1\n",
                encoding="utf-8",
            )
            clean_env = {
                k: v
                for k, v in os.environ.items()
                if k not in ("TASK_GATEWAY_OAUTH_REFRESH_REUSE", "TASK_GATEWAY_OAUTH_REFRESH_GRACE_SEC")
            }
            with mock.patch.dict(os.environ, clean_env, clear=True):
                app = task_gateway.create_app(home_dir=home)
                try:
                    store = app.state.ctx.oauth_store
                    self.assertTrue(store.refresh_reuse)
                    self.assertEqual(store.refresh_grace_sec, 90.0)
                    self.assertEqual(store.refresh_ttl_sec, 180 * 86400)
                    self.assertEqual(store.max_tokens, 2000)

                    # Verify explicit grace override in env_overrides wins over the 90s reuse default.
                    app2 = task_gateway.create_app(
                        home_dir=home,
                        env_overrides={"TASK_GATEWAY_OAUTH_REFRESH_GRACE_SEC": "15"},
                    )
                    try:
                        store2 = app2.state.ctx.oauth_store
                        self.assertTrue(store2.refresh_reuse)
                        self.assertEqual(store2.refresh_grace_sec, 15.0)
                    finally:
                        app2.state.ctx.oauth_store.close()
                finally:
                    app.state.ctx.oauth_store.close()

    def test_env_flag_switches_defaults(self) -> None:
        repo_root = Path(__file__).resolve().parents[1]
        probe = (
            "import json\n"
            "from gateway import oauth_server as o\n"
            "print(json.dumps({\n"
            "    'reuse': o.OAUTH_REFRESH_REUSE,\n"
            "    'grace': o.OAUTH_REFRESH_GRACE_S,\n"
            "    'refresh_ttl': o.OAUTH_REFRESH_TTL_S,\n"
            "    'max_tokens': o.MAX_OAUTH_TOKENS,\n"
            "}))\n"
        )
        clean_env = {
            k: v
            for k, v in os.environ.items()
            if k not in ("TASK_GATEWAY_OAUTH_REFRESH_REUSE", "TASK_GATEWAY_OAUTH_REFRESH_GRACE_SEC")
        }

        def _run(extra: dict[str, str]) -> dict:
            res = subprocess.run(
                [sys.executable, "-c", probe],
                cwd=str(repo_root),
                env={**clean_env, **extra},
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=60,
            )
            self.assertEqual(res.returncode, 0, res.stderr)
            return json.loads(res.stdout.strip().splitlines()[-1])

        default = _run({})
        self.assertEqual(default, {"reuse": False, "grace": 30.0, "refresh_ttl": 30 * 86400, "max_tokens": 500})
        reuse = _run({"TASK_GATEWAY_OAUTH_REFRESH_REUSE": "1"})
        self.assertEqual(reuse, {"reuse": True, "grace": 90.0, "refresh_ttl": 180 * 86400, "max_tokens": 2000})
        # Explicit grace env still wins over the reuse-mode default.
        explicit = _run({"TASK_GATEWAY_OAUTH_REFRESH_REUSE": "1", "TASK_GATEWAY_OAUTH_REFRESH_GRACE_SEC": "12"})
        self.assertEqual(explicit["grace"], 12.0)


if __name__ == "__main__":
    unittest.main()
