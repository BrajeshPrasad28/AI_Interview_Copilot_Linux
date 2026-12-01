import os
import sys
sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), '..')))
import tempfile
import unittest
from unittest.mock import patch, MagicMock

# Isolated test environment
_test_dir = tempfile.mkdtemp(prefix="test_dash_")
os.environ["INTERVIEW_TOOL_DATA_DIR"] = _test_dir

from hotkeys import GlobalHotkeyManager
from loopback_audio import SystemAudioLoopback

GlobalHotkeyManager.start = lambda self: None
GlobalHotkeyManager.stop = lambda self: None
SystemAudioLoopback.start = lambda self, *args, **kwargs: True
SystemAudioLoopback.stop = lambda self: None

class TestDashboardIntegration(unittest.TestCase):
    def test_desktop_session_confirmation_uses_inline_actions_and_mic_permission_is_deferred(self):
        project_dir = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
        with open(os.path.join(project_dir, "templates", "index.html"), encoding="utf-8") as file:
            html = file.read()
        with open(os.path.join(project_dir, "templates", "components", "view_copilot.html"), encoding="utf-8") as file:
            copilot_html = file.read()
        with open(os.path.join(project_dir, "static", "js", "desktop.js"), encoding="utf-8") as file:
            desktop_js = file.read()

        self.assertIn('id="confirmation-modal"', html)
        self.assertIn('id="session-end-confirm-actions"', copilot_html)
        self.assertIn('onclick="confirmEndSession()"', copilot_html)
        self.assertIn('onclick="cancelEndSession()"', copilot_html)
        self.assertIn("function backToHub() {\n            requestEndSessionConfirmation();", desktop_js)
        self.assertNotIn("confirm(", desktop_js)

        copilot_view = desktop_js[
            desktop_js.index("async function switchToCopilotView"):
            desktop_js.index("function switchToHubView()", desktop_js.index("async function switchToCopilotView"))
        ]
        self.assertNotIn("initPttMedia()", copilot_view)
        start_ptt = desktop_js[
            desktop_js.index("async function startPtt()"):
            desktop_js.index("async function stopPtt(", desktop_js.index("async function startPtt()"))
        ]
        self.assertIn("await initPttMedia()", start_ptt)

    def test_dashboard_api_base_url_defaults_to_live_host_and_allows_overrides(self):
        from core.state import _get_dashboard_api_base_url

        with patch.dict(os.environ, {"DASHBOARD_API_URL": ""}):
            self.assertEqual(_get_dashboard_api_base_url(), "https://www.avintrax.in")
        with patch.dict(os.environ, {"DASHBOARD_API_URL": "https://staging.example/"}):
            self.assertEqual(_get_dashboard_api_base_url(), "https://staging.example")
            self.assertEqual(
                _get_dashboard_api_base_url("https://override.example/"),
                "https://override.example",
            )

    def test_get_machine_id_format(self):
        """Machine ID must return a non-empty hardware GUID or UUID string."""
        from core.state import get_machine_id
        mid = get_machine_id()
        self.assertIsInstance(mid, str)
        self.assertTrue(len(mid) >= 8)
        # Calling again returns same machine ID
        self.assertEqual(mid, get_machine_id())

    def test_get_user_uuid_format_and_persistence(self):
        """User UUID must return a persistent UUID string."""
        from core.state import get_user_uuid
        uid1 = get_user_uuid()
        self.assertIsInstance(uid1, str)
        self.assertEqual(len(uid1), 36)
        # Calling again returns exact same persisted UUID
        uid2 = get_user_uuid()
        self.assertEqual(uid1, uid2)

    def test_hmac_signature_detects_tampering(self):
        """If user tampers local credits.json balance, HMAC verification must fail."""
        from core.state import (
            generate_credits_signature,
            verify_credits_signature,
            save_app_credits,
            load_app_credits,
            CREDITS_PATH
        )
        import json

        data = {
            "balance": 50.00,
            "redeemed_codes": ["TEST-CODE-1"],
            "transactions": []
        }
        save_app_credits(data)
        loaded = load_app_credits()
        self.assertEqual(loaded["balance"], 50.00)
        self.assertTrue(verify_credits_signature(loaded))

        # Attacker modifies credits.json in Notepad to 99999.00
        with open(CREDITS_PATH, "r", encoding="utf-8") as f:
            raw = json.load(f)
        raw["balance"] = 99999.00
        with open(CREDITS_PATH, "w", encoding="utf-8") as f:
            json.dump(raw, f)

        # Loading tampered data must fail signature verification and reset to 0 or safe state
        tampered_loaded = load_app_credits()
        self.assertNotEqual(tampered_loaded["balance"], 99999.00)
        self.assertEqual(tampered_loaded["balance"], 0.00)

    def test_startup_handshake_offline_fallback(self):
        """If dashboard is unreachable at startup, handshake falls back to cached balance gracefully."""
        from core.state import (
            sync_startup_handshake,
            save_app_credits,
            load_app_credits
        )
        # Seed safe balance
        save_app_credits({"balance": 75.00, "redeemed_codes": [], "transactions": []})
        
        # Test against non-existent port (offline server)
        res = sync_startup_handshake(dashboard_url="http://127.0.0.1:59999")
        self.assertEqual(res.get("status"), "offline_grace")
        self.assertTrue(res.get("offline"))
        # Local balance is preserved for the ongoing session
        self.assertEqual(load_app_credits()["balance"], 75.00)

    def test_redeem_credit_code_remote_success(self):
        """Redeeming voucher calls dashboard API and updates local balance with remote amount."""
        from core.state import redeem_credit_code, save_app_credits, load_app_credits
        import httpx

        save_app_credits({"balance": 10.00, "redeemed_codes": [], "transactions": []})

        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.json.return_value = {
            "success": True,
            "amount": 250,
            "code": "ABCD-1234-EFGH-5678",
            "message": "Recharged +250 points!"
        }

        with patch("httpx.post", return_value=mock_resp):
            res = redeem_credit_code(
                raw_code="ABCD-1234-EFGH-5678",
                user_name="Test User",
                user_email="test@example.com",
                user_phone="9999999999"
            )

        self.assertTrue(res["success"])
        self.assertEqual(res["amount"], 250)
        self.assertEqual(res["balance"], 260.00)
        self.assertEqual(load_app_credits()["balance"], 260.00)

    def test_redeem_credit_code_blocks_when_server_unreachable(self):
        """When credit server is unreachable, redeeming new codes is safely blocked."""
        from core.state import redeem_credit_code
        import httpx

        with patch("httpx.post", side_effect=httpx.ConnectError("Connection refused")):
            res = redeem_credit_code(
                raw_code="ANY1-CODE-1234-5678",
                user_name="Test User",
                user_email="test@example.com",
                user_phone="9999999999"
            )

        self.assertFalse(res["success"])
        self.assertIn("server", res["error"].lower())

    def test_startup_handshake_syncs_dashboard_apis_and_credits(self):
        """Startup handshake automatically syncs managed API keys and direct dashboard credit additions."""
        from core.state import sync_startup_handshake, save_app_credits, load_app_credits, ai_engine
        from unittest.mock import MagicMock, patch

        save_app_credits({"balance": 50.00, "redeemed_codes": [], "transactions": []})

        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.json.return_value = {
            "status": "success",
            "device_status": "matched",
            "rates": {"call_per_minute": 2.50},
            "groq_api": "gsk_test_remote_groq_key_12345",
            "genai_api": "AIzaSy_test_remote_gemini_key_67890",
            "total_redeemed": 300.00
        }

        with patch("httpx.Client.post", return_value=mock_resp):
            res = sync_startup_handshake(dashboard_url="http://localhost:5000")

        self.assertEqual(res.get("status"), "success")
        self.assertEqual(ai_engine.groq_api_key, "gsk_test_remote_groq_key_12345")
        self.assertEqual(ai_engine.api_key, "AIzaSy_test_remote_gemini_key_67890")
        self.assertEqual(load_app_credits()["balance"], 350.00)

    def test_startup_handshake_sends_app_secret_header(self):
        """Startup handshake sends X-App-Secret header when configured."""
        from core.state import sync_startup_handshake
        import httpx

        mock_post = MagicMock()
        mock_resp = MagicMock(status_code=200)
        mock_resp.json.return_value = {"status": "success", "device_status": "matched"}
        mock_post.return_value = mock_resp

        with patch.dict(os.environ, {"DASHBOARD_APP_SECRET": "secure-app-secret-test-123"}):
            with patch("httpx.Client.post", mock_post):
                sync_startup_handshake(dashboard_url="http://localhost:5000")

        self.assertTrue(mock_post.called)
        called_kwargs = mock_post.call_args[1]
        self.assertIn("headers", called_kwargs)
        self.assertEqual(called_kwargs["headers"].get("X-App-Secret"), "secure-app-secret-test-123")

    def test_redeem_credit_code_sends_app_secret_header(self):
        """Voucher redemption sends X-App-Secret header when configured."""
        from core.state import redeem_credit_code
        import httpx

        mock_post = MagicMock()
        mock_resp = MagicMock(status_code=200)
        mock_resp.json.return_value = {"success": True, "amount": 100, "code": "ABCD-1234-EFGH-5678"}
        mock_post.return_value = mock_resp

        with patch.dict(os.environ, {"DASHBOARD_APP_SECRET": "secure-app-secret-test-123"}):
            with patch("httpx.post", mock_post):
                redeem_credit_code("SEC1-CODE-9999-5678", "User", "test@test.com")

        self.assertTrue(mock_post.called)
        called_kwargs = mock_post.call_args[1]
        self.assertIn("headers", called_kwargs)
        self.assertEqual(called_kwargs["headers"].get("X-App-Secret"), "secure-app-secret-test-123")

    def test_startup_handshake_syncs_redeemed_codes_ledger(self):
        """Startup sync adds new dashboard codes even when local mock balance is high (fixes diff <= 0 bug)."""
        from core.state import sync_startup_handshake, save_app_credits, load_app_credits
        from unittest.mock import MagicMock, patch

        # Local state has 500 mock credits
        save_app_credits({
            "balance": 500.00,
            "redeemed_codes": ["DEV-TESTING-500"],
            "transactions": [
                {
                    "id": "TXN-555503",
                    "type": "credit",
                    "amount": 500.0,
                    "code": "DEV-TESTING-500",
                    "balance_after": 500.0
                }
            ]
        })

        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.json.return_value = {
            "status": "success",
            "device_status": "matched",
            "rates": {"call_per_minute": 2.50},
            "total_redeemed": 100.00,
            "redeemed_codes": [
                {"code": "ADMZ-6XN4-324P-M", "amount": 100}
            ]
        }

        with patch("httpx.Client.post", return_value=mock_resp):
            res = sync_startup_handshake(dashboard_url="http://localhost:5000")

        self.assertEqual(res.get("status"), "success")
        loaded = load_app_credits()
        # Must reflect the +100 credits, resulting in 600.00
        self.assertEqual(loaded["balance"], 600.00)
        self.assertIn("ADMZ-6XN4-324P-M", loaded.get("redeemed_codes", []))

    def test_startup_handshake_does_not_double_count_redeemed_codes(self):
        """Already synced voucher codes are not credited a second time on subsequent handshakes."""
        from core.state import sync_startup_handshake, save_app_credits, load_app_credits
        from unittest.mock import MagicMock, patch

        save_app_credits({
            "balance": 600.00,
            "redeemed_codes": ["DEV-TESTING-500", "ADMZ-6XN4-324P-M"],
            "transactions": [
                {
                    "id": "TXN-SYNC-1",
                    "type": "credit",
                    "amount": 100.0,
                    "code": "ADMZ-6XN4-324P-M",
                    "balance_after": 600.0
                }
            ]
        })

        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.json.return_value = {
            "status": "success",
            "device_status": "matched",
            "rates": {"call_per_minute": 2.50},
            "total_redeemed": 100.00,
            "redeemed_codes": [
                {"code": "ADMZ-6XN4-324P-M", "amount": 100}
            ]
        }

        with patch("httpx.Client.post", return_value=mock_resp):
            res = sync_startup_handshake(dashboard_url="http://localhost:5000")

        self.assertEqual(res.get("status"), "success")
        loaded = load_app_credits()
        # Balance must remain exactly 600.00 (not 700.00)
        self.assertEqual(loaded["balance"], 600.00)

    def test_sync_user_profile_sends_app_secret_header(self):
        """User profile sync sends X-App-Secret header when configured."""
        import asyncio
        from unittest.mock import AsyncMock
        from core.state import sync_user_profile_to_dashboard

        mock_post = AsyncMock(return_value=MagicMock(status_code=200))
        with patch.dict(os.environ, {"DASHBOARD_APP_SECRET": "secure-app-secret-test-123"}):
            with patch("httpx.AsyncClient.post", mock_post):
                ok = asyncio.run(sync_user_profile_to_dashboard(dashboard_url="http://localhost:5000"))

        self.assertTrue(ok)
        self.assertTrue(mock_post.called)
        called_kwargs = mock_post.call_args[1]
        self.assertIn("headers", called_kwargs)
        self.assertEqual(called_kwargs["headers"].get("X-App-Secret"), "secure-app-secret-test-123")

if __name__ == "__main__":
    unittest.main()
