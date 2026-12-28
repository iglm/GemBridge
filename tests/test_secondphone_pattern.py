"""SecondPhone pattern (M-371) acceptance tests.

Covers the three gaps closed on top of the existing OAuth+PKCE, single-use
pairing codes, refresh rotation, revocation, profiles, writes_paused and
audit infrastructure:

1. Pairing is read-only by default (store, CLI and local endpoint);
   elevation requires an explicit standard/power request.
2. Five failed pairing-code attempts inside a 10-minute sliding window
   lock pairing consumption (persistently), even for a valid code, with
   an audit record that never contains the code; success resets.
3. Protected-category directories (banking/payments/health/government/
   authenticators/password managers) are denied like secrets, without
   obvious false positives in code repositories.
"""

from __future__ import annotations

import argparse
import asyncio
import base64
import contextlib
import hashlib
import io
import json
from pathlib import Path
import re
import secrets
import sqlite3
import tempfile
import time
import unittest
from unittest.mock import patch
from urllib.parse import urlencode

from gateway import cli, oauth_server, security, task_gateway
from gateway.oauth_server import OAuthStore

_WRONG_CODES = ("ZZZZ-ZZZZ", "YYYY-YYYY", "XXXX-XXXX", "WWWW-WWWW", "VVVV-VVVV", "TTTT-TTTT")


def _wrong_codes(valid_code: str, count: int) -> list[str]:
    return [c for c in _WRONG_CODES if c != valid_code][:count]


class _StoreCase(unittest.TestCase):
    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory(prefix="gb_secondphone_")
        self.addCleanup(self._td.cleanup)
        self.db_path = Path(self._td.name) / "oauth.db"
        self.store = OAuthStore(self.db_path, secrets.token_hex(32))


class TestReadonlyByDefault(_StoreCase):
    def test_create_pairing_code_defaults_to_readonly(self) -> None:
        res = self.store.create_pairing_code()
        self.assertEqual(res["max_profile"], "readonly")
        ok, _alias, profile = self.store.consume_pairing_code_with_meta(res["code"])
        self.assertTrue(ok)
        self.assertEqual(profile, "readonly")

    def test_empty_profile_fails_closed_to_readonly(self) -> None:
        res = self.store.create_pairing_code(max_profile="")
        self.assertEqual(res["max_profile"], "readonly")

    def test_explicit_elevation_is_preserved(self) -> None:
        for profile in ("standard", "power", "inherit"):
            with self.subTest(profile=profile):
                res = self.store.create_pairing_code(max_profile=profile)
                self.assertEqual(res["max_profile"], profile)
                ok, _alias, got = self.store.consume_pairing_code_with_meta(res["code"])
                self.assertTrue(ok)
                self.assertEqual(got, profile)

    def test_invalid_profile_still_rejected(self) -> None:
        with self.assertRaises(ValueError):
            self.store.create_pairing_code(max_profile="root")

    def test_preexisting_inherit_code_still_consumable(self) -> None:
        # Compatibility: a code minted before M-371 with max_profile=inherit
        # (legacy row) keeps its profile; only new defaults changed.
        raw = "ABCD2345"
        with contextlib.closing(sqlite3.connect(str(self.db_path))) as conn:
            conn.execute(
                "INSERT INTO pairing_codes (code_hash, expires_at, alias, max_profile)"
                " VALUES (?, ?, '', 'inherit')",
                (hashlib.sha256(raw.encode()).hexdigest(), int(time.time()) + 120),
            )
            conn.commit()
        ok, _alias, profile = self.store.consume_pairing_code_with_meta("ABCD-2345")
        self.assertTrue(ok)
        self.assertEqual(profile, "inherit")


class TestPairingLockout(_StoreCase):
    def test_four_failures_do_not_lock_and_success_resets(self) -> None:
        for _round in range(2):
            res = self.store.create_pairing_code(ttl_sec=600)
            for wrong in _wrong_codes(res["code"], 4):
                self.assertFalse(self.store.consume_pairing_code(wrong))
            self.assertFalse(self.store.is_pairing_code_locked())
            # Success after 4 failures proves the threshold is 5, and the
            # second round proves success reset the counter (otherwise the
            # accumulated 8 failures would lock it).
            self.assertTrue(self.store.consume_pairing_code(res["code"]))

    def test_five_failures_lock_even_valid_code_without_consuming_it(self) -> None:
        res = self.store.create_pairing_code(ttl_sec=600)
        for wrong in _wrong_codes(res["code"], 5):
            self.assertFalse(self.store.consume_pairing_code(wrong))
        self.assertTrue(self.store.is_pairing_code_locked())
        self.assertFalse(self.store.consume_pairing_code(res["code"]))

        # Persistent: a fresh store on the same DB (restart) stays locked.
        restarted = OAuthStore(self.db_path, secrets.token_hex(32))
        self.assertTrue(restarted.is_pairing_code_locked())
        self.assertFalse(restarted.consume_pairing_code(res["code"]))

        # Once the failures age out of the 10-minute window the same code
        # works, proving the locked attempt did not consume it.
        with contextlib.closing(sqlite3.connect(str(self.db_path))) as conn:
            conn.execute(
                "UPDATE pairing_code_failures SET failed_at = ?",
                (time.time() - oauth_server.PAIRING_CODE_FAILURE_WINDOW_S - 1,),
            )
            conn.commit()
        self.assertFalse(self.store.is_pairing_code_locked())
        self.assertTrue(self.store.consume_pairing_code(res["code"]))

    def test_malformed_submissions_do_not_count(self) -> None:
        res = self.store.create_pairing_code(ttl_sec=600)
        for _ in range(10):
            self.assertFalse(self.store.consume_pairing_code("not-a-pairing-code"))
            self.assertFalse(self.store.consume_pairing_code(""))
        self.assertFalse(self.store.is_pairing_code_locked())
        self.assertTrue(self.store.consume_pairing_code(res["code"]))

    def test_old_failures_slide_out_of_window(self) -> None:
        res = self.store.create_pairing_code(ttl_sec=600)
        for wrong in _wrong_codes(res["code"], 4):
            self.assertFalse(self.store.consume_pairing_code(wrong))
        with contextlib.closing(sqlite3.connect(str(self.db_path))) as conn:
            conn.execute(
                "UPDATE pairing_code_failures SET failed_at = ?",
                (time.time() - oauth_server.PAIRING_CODE_FAILURE_WINDOW_S - 1,),
            )
            conn.commit()
        # Only this fresh failure is inside the window now.
        self.assertFalse(self.store.consume_pairing_code(_wrong_codes(res["code"], 1)[0]))
        self.assertTrue(self.store.consume_pairing_code(res["code"]))

    def test_revoke_all_clears_lockout(self) -> None:
        res = self.store.create_pairing_code(ttl_sec=600)
        for wrong in _wrong_codes(res["code"], 5):
            self.assertFalse(self.store.consume_pairing_code(wrong))
        self.assertTrue(self.store.is_pairing_code_locked())
        self.store.revoke_all_tokens()
        self.assertFalse(self.store.is_pairing_code_locked())


class _FakePairResponse:
    def __enter__(self) -> "_FakePairResponse":
        return self

    def __exit__(self, *exc: object) -> None:
        return None

    def read(self) -> bytes:
        return json.dumps(
            {"code": "ABCD-2345", "ttl_sec": 120, "max_profile": self.profile}
        ).encode()


class _FakeOpener:
    def __init__(self) -> None:
        self.payloads: list[dict] = []

    def open(self, req: object, timeout: float = 0) -> _FakePairResponse:
        payload = json.loads(req.data.decode("utf-8"))  # type: ignore[attr-defined]
        self.payloads.append(payload)
        resp = _FakePairResponse()
        resp.profile = payload["max_profile"]  # type: ignore[attr-defined]
        return resp


class TestCliPairDefault(unittest.TestCase):
    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory(prefix="gb_secondphone_cli_")
        self.addCleanup(self._td.cleanup)
        self.home = Path(self._td.name)
        (self.home / "gateway.env").write_text(
            f"TASK_GATEWAY_TOKEN={secrets.token_hex(32)}\n", encoding="utf-8"
        )
        self.opener = _FakeOpener()

    def _run_pair(self, argv: list[str]) -> tuple[int, str]:
        args = cli._build_parser().parse_args(["pair", "--home", str(self.home), *argv])
        out = io.StringIO()
        with patch.object(cli, "_LOOPBACK_OPENER", self.opener), contextlib.redirect_stdout(out):
            rc = cli._run_pair(args)
        return rc, out.getvalue()

    def test_pair_without_flags_is_readonly(self) -> None:
        rc, out = self._run_pair([])
        self.assertEqual(rc, 0)
        self.assertEqual(self.opener.payloads, [{"max_profile": "readonly"}])
        self.assertIn("Profile Cap    : readonly", out)

    def test_pair_explicit_elevation(self) -> None:
        for profile in ("standard", "power"):
            with self.subTest(profile=profile):
                rc, out = self._run_pair(["--profile", profile])
                self.assertEqual(rc, 0)
                self.assertEqual(self.opener.payloads[-1], {"max_profile": profile})
                self.assertIn(f"Profile Cap    : {profile}", out)

    def test_pair_read_only_flag_still_works(self) -> None:
        rc, _out = self._run_pair(["--read-only"])
        self.assertEqual(rc, 0)
        self.assertEqual(self.opener.payloads, [{"max_profile": "readonly"}])

    def test_pair_inherit_no_longer_accepted(self) -> None:
        with contextlib.redirect_stderr(io.StringIO()):
            with self.assertRaises(SystemExit) as cm:
                cli._build_parser().parse_args(["pair", "--profile", "inherit"])
        self.assertEqual(cm.exception.code, 2)
        # Programmatic callers get the same refusal, not a silent elevation.
        args = argparse.Namespace(home=str(self.home), port=0, read_only=False,
                                  profile="inherit", json=False)
        with contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(cli._run_pair(args), 2)
        self.assertEqual(self.opener.payloads, [])

    def test_pair_help_states_readonly_default(self) -> None:
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            with self.assertRaises(SystemExit):
                cli._build_parser().parse_args(["pair", "--help"])
        help_text = " ".join(out.getvalue().split())
        self.assertIn("read-only by default", help_text)
        self.assertIn("default: readonly", help_text)
        self.assertNotIn("inherit", help_text)


async def _asgi(app: object, method: str, path: str, *, body: bytes = b"",
                headers: dict[str, str] | None = None, query: str = "") -> tuple[int, dict, bytes]:
    raw_headers = [(b"host", b"127.0.0.1:8787"), (b"content-length", str(len(body)).encode())]
    for k, v in (headers or {}).items():
        raw_headers.append((k.lower().encode(), v.encode()))
    scope = {
        "type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1",
        "method": method, "scheme": "http", "path": path,
        "raw_path": path.encode(), "query_string": query.encode(),
        "headers": raw_headers, "client": ("127.0.0.1", 54321),
        "server": ("127.0.0.1", 8787),
    }
    sent = False
    status = 500
    resp_headers: dict[str, str] = {}
    chunks: list[bytes] = []

    async def receive() -> dict:
        nonlocal sent
        if not sent:
            sent = True
            return {"type": "http.request", "body": body, "more_body": False}
        return {"type": "http.disconnect"}

    async def send(msg: dict) -> None:
        nonlocal status
        if msg["type"] == "http.response.start":
            status = int(msg["status"])
            resp_headers.update({k.decode().lower(): v.decode() for k, v in msg.get("headers") or []})
        elif msg["type"] == "http.response.body":
            chunks.append(msg.get("body") or b"")

    await app(scope, receive, send)  # type: ignore[operator]
    return status, resp_headers, b"".join(chunks)


class TestEndpointDefaultAndAudit(unittest.TestCase):
    def _make_app(self, td: str) -> tuple[object, object, str, Path]:
        root = Path(td).resolve()
        ws, home = root / "ws", root / "home"
        ws.mkdir()
        home.mkdir()
        tok = "tok_" + secrets.token_hex(24)
        app = task_gateway.create_app(
            home_dir=home,
            env_overrides={"TASK_GATEWAY_TOKEN": tok, "TASK_GATEWAY_WORKSPACE_ROOT": str(ws)},
        )
        self.addCleanup(app.state.ctx.close_loggers)
        return app, app.state.ctx, tok, ws

    def test_local_pairing_endpoint_defaults_to_readonly(self) -> None:
        with tempfile.TemporaryDirectory(prefix="gb_secondphone_ui_", ignore_cleanup_errors=True) as td:
            app, _ctx, tok, _ws = self._make_app(td)

            async def _run() -> None:
                headers = {"Authorization": f"Bearer {tok}", "Content-Type": "application/json"}
                st, _h, raw = await _asgi(app, "POST", "/_local/api/oauth/pairing-code",
                                          body=b"{}", headers=headers)
                self.assertEqual(st, 200, raw)
                self.assertEqual(json.loads(raw)["max_profile"], "readonly")
                st, _h, raw = await _asgi(
                    app, "POST", "/_local/api/oauth/pairing-code",
                    body=json.dumps({"max_profile": "standard"}).encode(), headers=headers,
                )
                self.assertEqual(st, 200, raw)
                self.assertEqual(json.loads(raw)["max_profile"], "standard")

            asyncio.run(_run())

    def test_lockout_is_audited_without_the_code(self) -> None:
        with tempfile.TemporaryDirectory(prefix="gb_secondphone_audit_", ignore_cleanup_errors=True) as td:
            app, ctx, _tok, _ws = self._make_app(td)

            async def _run() -> str:
                redir = "https://client.example/callback"
                st, _h, raw = await _asgi(
                    app, "POST", "/oauth/register",
                    body=json.dumps({"client_name": "SecondPhoneTest",
                                     "redirect_uris": [redir]}).encode(),
                    headers={"Content-Type": "application/json"},
                )
                self.assertEqual(st, 201, raw)
                cid = json.loads(raw)["client_id"]
                verifier = secrets.token_urlsafe(32)
                challenge = base64.urlsafe_b64encode(
                    hashlib.sha256(verifier.encode()).digest()
                ).rstrip(b"=").decode()
                valid = ctx.oauth_store.create_pairing_code(ttl_sec=600)["code"]
                params = {
                    "response_type": "code", "client_id": cid, "redirect_uri": redir,
                    "code_challenge": challenge, "code_challenge_method": "S256",
                    "state": "s1",
                }
                st, _h, raw = await _asgi(app, "GET", "/oauth/authorize",
                                          query=urlencode(params))
                self.assertEqual(st, 200, raw)
                csrf = re.search(rb'name="csrf"\s+value="([^"]+)"', raw).group(1).decode()

                attempts = [*_wrong_codes(valid, 5), valid]
                for submitted in attempts:
                    form = urlencode({**params, "csrf": csrf, "decision": "approve",
                                      "gateway_token": submitted}).encode()
                    st, _h, raw = await _asgi(
                        app, "POST", "/oauth/authorize", body=form,
                        headers={"Content-Type": "application/x-www-form-urlencoded"},
                    )
                    # 5 wrong codes, then the valid code is also rejected.
                    self.assertEqual(st, 401, raw)
                    m = re.search(rb'name="csrf"\s+value="([^"]+)"', raw)
                    if m:
                        csrf = m.group(1).decode()
                return valid

            valid_code = asyncio.run(_run())
            ctx.flush_audit_log(timeout=2.0)
            audit_text = ctx.audit_log.read_text(encoding="utf-8", errors="replace")
            self.assertIn("pairing_code_locked", audit_text)
            self.assertNotIn(valid_code, audit_text)
            self.assertNotIn(valid_code.replace("-", ""), audit_text)
            for wrong in _wrong_codes(valid_code, 5):
                self.assertNotIn(wrong, audit_text)


class TestProtectedCategories(unittest.TestCase):
    def test_protected_dirs_denied_read_and_write(self) -> None:
        with tempfile.TemporaryDirectory(prefix="gb_secondphone_sec_") as td:
            root = Path(td).resolve()
            ws, home = root / "ws", root / "home"
            ws.mkdir()
            home.mkdir()
            tok = "tok_" + secrets.token_hex(24)
            app = task_gateway.create_app(
                home_dir=home,
                env_overrides={"TASK_GATEWAY_TOKEN": tok, "TASK_GATEWAY_WORKSPACE_ROOT": str(ws)},
            )
            ctx = app.state.ctx
            try:
                protected = [
                    ".gnupg/private-keys-v1.d/key.gpg",
                    "password-store/email.gpg",
                    ".password-store/email.gpg",
                    "1password/vault.json",
                    "Bitwarden/data.json",
                    "keepass/vault.kdbx",
                    "keepassxc/vault.kdbx",
                    "authenticator/accounts.json",
                    "google-authenticator/secret.txt",
                    "banking/statements/2026.pdf",
                    "bank/statement.pdf",
                    "banca/extracto.pdf",
                    "wallet/keys.json",
                    "crypto-wallet/seed.txt",
                    "pagos/recibos.pdf",
                    "salud/historia.pdf",
                    "health-records/lab.pdf",
                    "medical_records/lab.pdf",
                    "historia-clinica/notas.pdf",
                    "gobierno/tramite.pdf",
                    "government-id/passport.pdf",
                    "nested/deep/banking/statement.pdf",
                ]
                for rel in protected:
                    with self.subTest(rel=rel):
                        p = ws / rel
                        self.assertTrue(
                            security._is_sensitive_path(ctx, p.resolve(), rel, base_root=ws),
                            rel,
                        )
                        with self.assertRaises(security.GatewayPermissionError):
                            security.resolve_workspace_path(ctx, rel)
                        with self.assertRaises(security.GatewayPermissionError):
                            security.resolve_workspace_path(ctx, rel, for_write=True)
            finally:
                ctx.close_loggers()

    def test_no_obvious_code_false_positives(self) -> None:
        with tempfile.TemporaryDirectory(prefix="gb_secondphone_fp_") as td:
            root = Path(td).resolve()
            ws, home = root / "ws", root / "home"
            ws.mkdir()
            home.mkdir()
            tok = "tok_" + secrets.token_hex(24)
            app = task_gateway.create_app(
                home_dir=home,
                env_overrides={"TASK_GATEWAY_TOKEN": tok, "TASK_GATEWAY_WORKSPACE_ROOT": str(ws)},
            )
            ctx = app.state.ctx
            try:
                allowed = [
                    "src/health/check.py",
                    "src/healthcheck/main.py",
                    "src/banking.py",
                    "src/wallet.py",
                    "src/payments/checkout.py",
                    "src/government/policy.py",
                    "docs/health-guide.md",
                    "tests/test_wallet.py",
                ]
                for rel in allowed:
                    with self.subTest(rel=rel):
                        p = ws / rel
                        self.assertFalse(
                            security._is_sensitive_path(ctx, p.resolve(), rel, base_root=ws),
                            rel,
                        )
            finally:
                ctx.close_loggers()


if __name__ == "__main__":
    unittest.main()
