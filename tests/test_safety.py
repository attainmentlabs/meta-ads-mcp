"""Safety tests for meta_ads_mcp.server. No network: HTTP is mocked."""

import os
import tempfile
import unittest
from unittest import mock

from meta_ads_mcp import server

ENV = {
    "META_ACCESS_TOKEN": "TEST_TOKEN_123",
    "META_AD_ACCOUNT_ID": "111222333",
    "META_PAGE_ID": "999",
    "META_ADS_MAX_DAILY_BUDGET_CENTS": "5000",
    "META_ADS_AUDIT_LOG_PATH": os.path.join(tempfile.gettempdir(), "meta-ads-test-audit.jsonl"),
}


class _Resp:
    def __init__(self, payload, status=200):
        self._payload = payload
        self.status_code = status
        self.text = str(payload)

    def json(self):
        return self._payload


def _png():
    fd, path = tempfile.mkstemp(suffix=".png")
    os.write(fd, b"\x89PNG")
    os.close(fd)
    return path


class LiveGateTests(unittest.TestCase):
    def test_live_write_blocked_without_operator_opt_in(self):
        with mock.patch.dict(os.environ, ENV, clear=True):
            with self.assertRaisesRegex(ValueError, "META_ADS_ALLOW_LIVE"):
                server.update_daily_budget("123456", 1000, dry_run=False, confirm=True)

    def test_live_write_blocked_when_only_model_flag_set(self):
        # confirm=True alone is not enough: the operator's env opt-in is required.
        env = dict(ENV, META_ADS_ALLOW_LIVE="0")
        with mock.patch.dict(os.environ, env, clear=True):
            with self.assertRaisesRegex(ValueError, "live writes are disabled"):
                server.activate_campaign("123456", confirm=True)

    def test_dry_run_needs_no_opt_in(self):
        with mock.patch.dict(os.environ, ENV, clear=True):
            result = server.update_daily_budget("123456", 1000, dry_run=True)
            self.assertTrue(result["dry_run"])


class IdValidationTests(unittest.TestCase):
    def test_rejects_path_injection(self):
        for bad in ["123/adsets", "123?x=1", "../me", "abc", "", "1 2"]:
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError):
                    server._validate_id(bad, "object_id", allow_act=True)

    def test_accepts_numeric_and_act_ids(self):
        self.assertEqual(server._validate_id("120243616427570285"), "120243616427570285")
        self.assertEqual(server._validate_id("act_111222333", allow_act=True), "act_111222333")

    def test_tool_rejects_bad_id_before_any_request(self):
        with mock.patch.dict(os.environ, ENV, clear=True), \
             mock.patch.object(server.requests, "get") as get, \
             mock.patch.object(server.requests, "post") as post:
            with self.assertRaises(ValueError):
                server.get_campaign_status("123/../../me")
            get.assert_not_called()
            post.assert_not_called()


class AccountScopeTests(unittest.TestCase):
    def test_object_from_other_account_is_refused(self):
        with mock.patch.dict(os.environ, ENV, clear=True), \
             mock.patch.object(server.requests, "get", return_value=_Resp({"account_id": "555"})), \
             mock.patch.object(server.requests, "post") as post:
            with self.assertRaisesRegex(ValueError, "belongs to account 555"):
                server.pause_campaign("123456")
            post.assert_not_called()

    def test_object_in_configured_account_is_allowed(self):
        with mock.patch.dict(os.environ, ENV, clear=True), \
             mock.patch.object(server.requests, "get", return_value=_Resp({"account_id": "111222333"})), \
             mock.patch.object(server.requests, "post", return_value=_Resp({"success": True})) as post:
            result = server.pause_campaign("123456")
            self.assertTrue(result["success"])
            post.assert_called_once()


class TransportTests(unittest.TestCase):
    def test_token_in_header_not_url(self):
        with mock.patch.dict(os.environ, ENV, clear=True), \
             mock.patch.object(server.requests, "get", return_value=_Resp({"id": "1"})) as get:
            server._get_api().get_campaign("123456")
            _, kwargs = get.call_args
            self.assertEqual(kwargs["headers"]["Authorization"], "Bearer TEST_TOKEN_123")
            self.assertNotIn("access_token", kwargs["params"])
            self.assertNotIn("TEST_TOKEN_123", get.call_args[0][0])

    def test_every_request_has_timeout(self):
        with mock.patch.dict(os.environ, ENV, clear=True), \
             mock.patch.object(server.requests, "get", return_value=_Resp({"id": "1"})) as get:
            server._get_api().get_campaign("123456")
            self.assertEqual(get.call_args.kwargs["timeout"], server.REQUEST_TIMEOUT)

    def test_network_error_does_not_leak_url_or_token(self):
        import requests

        boom = requests.ConnectionError("failed to connect to https://graph.facebook.com/v21.0/1?access_token=TEST_TOKEN_123")
        with mock.patch.dict(os.environ, ENV, clear=True), \
             mock.patch.object(server.requests, "get", side_effect=boom):
            with self.assertRaises(server.MetaAPIError) as ctx:
                server._get_api().get_campaign("123456")
            self.assertNotIn("TEST_TOKEN_123", str(ctx.exception))
            self.assertNotIn("graph.facebook.com", str(ctx.exception))


class BudgetTests(unittest.TestCase):
    def test_live_budget_change_requires_cap(self):
        env = {k: v for k, v in ENV.items() if k != "META_ADS_MAX_DAILY_BUDGET_CENTS"}
        env["META_ADS_ALLOW_LIVE"] = "1"
        with mock.patch.dict(os.environ, env, clear=True):
            with self.assertRaisesRegex(ValueError, "must be set before live budget"):
                server._check_daily_budget_limit(1000, "t", dry_run=False)

    def test_budget_over_cap_refused(self):
        with mock.patch.dict(os.environ, ENV, clear=True):
            with self.assertRaisesRegex(ValueError, "exceeds"):
                server._check_daily_budget_limit(9999, "t", dry_run=False)

    def test_budget_must_be_int(self):
        with mock.patch.dict(os.environ, ENV, clear=True):
            with self.assertRaises(ValueError):
                server._check_daily_budget_limit("1000", "t", dry_run=True)


class CampaignValidationTests(unittest.TestCase):
    def test_bad_ad_rejected_before_any_api_call(self):
        img = _png()
        self.addCleanup(os.remove, img)
        ads = [{"name": "a", "image_path": img, "link": "https://orbit.org.in"}]  # no primary_text
        env = dict(ENV, META_ADS_ALLOW_LIVE="1")
        with mock.patch.dict(os.environ, env, clear=True), \
             mock.patch.object(server.requests, "post") as post:
            with self.assertRaisesRegex(ValueError, "primary_text"):
                server.create_meta_campaign("c", "s", ads=ads, daily_budget_cents=1000,
                                            dry_run=False, confirm=True)
            post.assert_not_called()

    def test_non_http_link_rejected(self):
        img = _png()
        self.addCleanup(os.remove, img)
        ads = [{"name": "a", "image_path": img, "primary_text": "x", "link": "javascript:alert(1)"}]
        with mock.patch.dict(os.environ, ENV, clear=True):
            with self.assertRaisesRegex(ValueError, "http"):
                server._validate_ads(ads)

    def test_bad_image_extension_rejected(self):
        with self.assertRaisesRegex(ValueError, "png"):
            server._validate_image_path("/etc/passwd")

    def test_dry_run_campaign_still_works(self):
        img = _png()
        self.addCleanup(os.remove, img)
        ads = [{"name": "a", "image_path": img, "primary_text": "copy", "link": "https://orbit.org.in"}]
        with mock.patch.dict(os.environ, ENV, clear=True):
            result = server.create_meta_campaign("c", "s", ads=ads, daily_budget_cents=1000)
            self.assertTrue(result["dry_run"])
            self.assertEqual(len(result["ads"]), 1)


class BulkTests(unittest.TestCase):
    def test_string_instead_of_list_rejected(self):
        with mock.patch.dict(os.environ, ENV, clear=True):
            with self.assertRaises(ValueError):
                server.bulk_update_campaign_status("120243616427570285", "PAUSED")


if __name__ == "__main__":
    unittest.main()
