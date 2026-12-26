"""
Offline deterministic regression tests guaranteeing zero cross-student session leakage.
All student IDs and user IDs below are synthetic test fixtures.
Run directly via: python test_session_isolation.py
"""
import asyncio
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import bot
import credentials
import storage
from erp import client as erp_client
from erp import outpass as erp_outpass
from erp import session as erp_session


class FakeResponse:
    def __init__(self, text: str, status_code: int = 200, url: str = "https://newerp.kluniversity.in/index.php"):
        self.text = text
        self.content = b"captcha"
        self.status_code = status_code
        self.url = url
        self.headers = SimpleNamespace(get_list=lambda _name: [])

    def raise_for_status(self) -> None:
        if self.status_code >= 400:
            raise RuntimeError(f"HTTP {self.status_code}")


class SessionIsolationTests(unittest.TestCase):
    def test_verify_student_identity_guards(self):
        # Dynamic comparison against whichever student's credentials are checked
        self.assertTrue(erp_client.verify_erp_student_identity("<span>2400000001</span>", "2400000001"))
        self.assertFalse(erp_client.verify_erp_student_identity("<span>2400000002</span>", "2400000001"))
        self.assertTrue(erp_client.verify_erp_student_identity("<span>2500099999</span>", "2500099999"))
        self.assertFalse(erp_client.verify_erp_student_identity("<span>2300088888</span>", "2500099999"))

        # Older admission year navbar badge
        self.assertTrue(
            erp_client.verify_erp_student_identity('<span class="text-elipse">190000001</span>', "190000001")
        )
        self.assertFalse(
            erp_client.verify_erp_student_identity('<span class="text-elipse">190000001</span>', "2400000001")
        )

        # Unix timestamp must not look like a student ID
        self.assertTrue(
            erp_client.verify_erp_student_identity('<script>var ts=1798258045;</script>', "2400000001")
        )

        # Base64 data URI containing 2xxxxxxxxx digits must not trigger false mismatch
        self.assertTrue(
            erp_client.verify_erp_student_identity(
                '<img src="data:image/jpeg;base64,abc2400000002xyz"><span class="text-elipse">2400000001</span>',
                "2400000001",
            )
        )

    def test_client_pools_and_cookie_jars_are_isolated(self):
        async def _run():
            c1 = erp_client.get_erp_client_for_user(90001)
            c2 = erp_client.get_erp_client_for_user(90002)
            self.assertIsNot(c1, c2)
            self.assertIsNot(c1.cookies, c2.cookies)

            anon1 = erp_client.get_erp_client_for_user(None)
            anon2 = erp_client.get_erp_client_for_user(None)
            self.assertIsNot(anon1, anon2)
            await anon1.aclose()
            await anon2.aclose()

            # Ensure _erp_client_ctx clears cookie jar before entry and after exit,
            # and does not share the same AsyncClient with _user_clients (outpass).
            c1.cookies.set("PHPSESSID", "outpass_only_session")
            async with erp_client._erp_client_ctx(90001, timeout=10.0) as tt_client:
                self.assertIsNot(tt_client, c1)
                self.assertEqual(len(tt_client.cookies), 0)
                tt_client.cookies.set("PHPSESSID", "stale_tt_cookie")
            self.assertEqual(c1.cookies.get("PHPSESSID"), "outpass_only_session")
            self.assertEqual(len(erp_client._timetable_clients[90001].cookies), 0)

            async with erp_client._erp_client_ctx(None, timeout=10.0) as eph:
                eph.cookies.set("PHPSESSID", "friend_temp")
            self.assertTrue(eph.is_closed)

            erp_client.reset_user_client(90001)
            erp_client.reset_user_client(90002)

        asyncio.run(_run())

    def test_session_storage_requires_phpsessid_and_matching_username(self):
        fake_db: dict[int, dict] = {}

        def fake_save(uid, cookies, csrf_token=None, username=None):
            fake_db[int(uid)] = {
                "cookies": dict(cookies),
                "csrf_token": csrf_token,
                "username": username,
            }

        with (
            patch.object(storage, "save_user_session", side_effect=fake_save),
            patch.object(storage, "load_user_session", side_effect=lambda uid: dict(fake_db[int(uid)]) if int(uid) in fake_db else None),
        ):
            with self.assertRaises(ValueError):
                erp_session.save_session({}, "csrf", user_id=111, username="2400000001")
            with self.assertRaises(ValueError):
                erp_session.save_session({"_csrf": "only_csrf"}, "csrf", user_id=111, username="2400000001")

            erp_session.save_session({"PHPSESSID": "php_user_a"}, "csrf", user_id=111, username="2400000001")
            self.assertEqual(
                erp_session.load_session(111, expected_username="2400000001")["cookies"]["PHPSESSID"],
                "php_user_a",
            )
            self.assertEqual(erp_session.load_session(111, expected_username="2400000002"), {})

    def test_poisoned_session_is_rejected_and_auto_healed(self):
        fake_db = {
            100001: {
                "cookies": {"PHPSESSID": "other_student_php"},
                "csrf_token": "old_csrf",
                "username": "2400000001",
            }
        }
        purged = []
        reset_calls = []

        async def fake_fetch_timetable(cookies, csrf_token, ay, sem, user_id=None, priority=1, metric=None):
            php = cookies.get("PHPSESSID")
            if php == "other_student_php":
                return '<span class="text-elipse">2400000002</span><table></table>'
            if php == "fresh_owner_php":
                return '<span class="text-elipse">2400000001</span><table></table>'
            raise RuntimeError(f"Unexpected session {php}")

        async def fake_perform_login(username, password, user_id=None, max_retries=None):
            fake_db[int(user_id)] = {
                "cookies": {"PHPSESSID": "fresh_owner_php"},
                "csrf_token": "new_csrf",
                "username": username,
            }
            return fake_db[int(user_id)]

        async def _run():
            with (
                patch.object(storage, "load_user_session", side_effect=lambda uid: dict(fake_db[int(uid)]) if int(uid) in fake_db else None),
                patch.object(storage, "delete_user_session", side_effect=lambda uid: (fake_db.pop(int(uid), None), purged.append(int(uid)))),
                patch.object(erp_session, "reset_user_client", side_effect=lambda uid: reset_calls.append(int(uid))),
                patch.object(credentials, "load_user_credentials", return_value={"username": "2400000001", "password": "pw"}),
                patch.object(erp_session, "fetch_timetable", side_effect=fake_fetch_timetable),
                patch.object(erp_session, "perform_login", side_effect=fake_perform_login),
                patch.object(erp_session, "find_unknown_course_codes", return_value=set()),
            ):
                html = await erp_session.fetch_timetable_html(user_id=100001)
                self.assertIn("2400000001", html)
                self.assertNotIn("2400000002", html)
                self.assertEqual(purged, [100001])
                self.assertEqual(reset_calls, [100001])

        asyncio.run(_run())

    def test_auto_login_enforces_phpsessid_and_identity(self):
        async def _run():
            async def fake_get_captcha(*_args, **_kwargs):
                return FakeResponse("img")

            async def redirects_missing_php(_client, method, _url, cookies, **_kwargs):
                if method == "GET":
                    return FakeResponse('<input name="_csrf" value="c1">'), {"_csrf": "c1"}
                return FakeResponse('<span class="text-elipse">2400000001</span>'), {"_csrf": "c1"}

            async def redirects_wrong_student(_client, method, _url, cookies, **_kwargs):
                if method == "GET":
                    return FakeResponse('<input name="_csrf" value="c1">'), {"_csrf": "c1", "PHPSESSID": "init"}
                return FakeResponse('<span class="text-elipse">2400000002</span>'), {"PHPSESSID": "stolen_php"}

            with (
                patch.object(erp_client, "solve_captcha_async", AsyncMock(return_value="ab12")),
                patch("asyncio.sleep", AsyncMock()),
            ):
                with patch.object(erp_client, "_follow_redirects", side_effect=redirects_missing_php):
                    with patch("httpx.AsyncClient.get", side_effect=fake_get_captcha):
                        with self.assertRaisesRegex(RuntimeError, "PHPSESSID"):
                            await erp_client.auto_login("2400000001", "pw", user_id=777)

                with patch.object(erp_client, "_follow_redirects", side_effect=redirects_wrong_student):
                    with patch("httpx.AsyncClient.get", side_effect=fake_get_captcha):
                        with self.assertRaisesRegex(RuntimeError, "different student"):
                            await erp_client.auto_login("2400000001", "pw", user_id=777)

            erp_client.reset_user_client(777)

        asyncio.run(_run())

    def test_outpass_rejects_mismatched_identity_and_reauthenticates(self):
        fake_db = {
            100001: {
                "cookies": {"PHPSESSID": "wrong_php"},
                "csrf_token": "c1",
                "username": "2400000001",
            }
        }
        purged = []

        async def fake_http_get(self, url, cookies=None, headers=None, follow_redirects=True):
            if cookies.get("PHPSESSID") == "wrong_php":
                return FakeResponse('<span class="text-elipse">2400000002</span>', url=url)
            return FakeResponse('<span class="text-elipse">2400000001</span><table></table>', url=url)

        async def fake_perform_login(username, password, user_id=None, max_retries=None):
            fake_db[int(user_id)] = {
                "cookies": {"PHPSESSID": "owner_php"},
                "csrf_token": "c2",
                "username": username,
            }
            return fake_db[int(user_id)]

        async def _run():
            with (
                patch.object(erp_outpass, "load_user_credentials", return_value={"username": "2400000001", "password": "pw"}),
                patch.object(storage, "load_user_session", side_effect=lambda uid: dict(fake_db[int(uid)]) if int(uid) in fake_db else None),
                patch.object(storage, "delete_user_session", side_effect=lambda uid: (fake_db.pop(int(uid), None), purged.append(int(uid)))),
                patch.object(erp_outpass, "perform_login", side_effect=fake_perform_login),
                patch("httpx.AsyncClient.get", new=fake_http_get),
            ):
                _client, req_cookies, _csrf, html = await erp_outpass._get_authenticated_client(100001)
                self.assertEqual(req_cookies.get("PHPSESSID"), "owner_php")
                self.assertIn("2400000001", html)
                self.assertEqual(purged, [100001])

            erp_client.reset_user_client(100001)

        asyncio.run(_run())

    def test_morning_dispatch_blocks_mismatched_html(self):
        sent_messages: list[tuple[int, str]] = []
        purged: list[int] = []

        async def fake_send_message(chat_id, text, **_kwargs):
            sent_messages.append((int(chat_id), text))

        async def fake_submit_job(_queue, uid, _op, _qname, _fn, chat_id, saved_creds):
            # Simulate bug returning student B's HTML even for student A
            return '<span class="text-elipse">2400000002</span><div>Monday</div>'

        async def _run():
            with (
                patch.object(bot, "_today_day_name", return_value="Mon"),
                patch.object(storage, "get_all_morning_users", return_value=[101, 102]),
                patch.object(storage, "has_morning_alert_sent_today", return_value=False),
                patch.object(storage, "record_morning_alert_sent"),
                patch.object(storage, "delete_user_session", side_effect=lambda uid: purged.append(int(uid))),
                patch.object(
                    credentials,
                    "load_user_credentials",
                    side_effect=lambda uid: {"username": "2400000002" if uid == 101 else "2400000001", "password": "pw"},
                ),
                patch.object(bot.workload_manager, "submit_job", side_effect=fake_submit_job),
                patch.object(bot.workload_manager.outbox, "send_message", side_effect=fake_send_message),
                patch.object(bot, "get_timetable_messages", return_value=["TIMETABLE_STUDENT_B"]),
            ):
                await bot._send_morning_timetable(SimpleNamespace())

            msg_101 = [t for cid, t in sent_messages if cid == 101]
            msg_102 = [t for cid, t in sent_messages if cid == 102]
            self.assertTrue(any("TIMETABLE_STUDENT_B" in t for t in msg_101))
            self.assertTrue(all("TIMETABLE_STUDENT_B" not in t for t in msg_102))
            self.assertTrue(any("Unable to fetch" in t for t in msg_102))
            self.assertEqual(purged, [102])

        asyncio.run(_run())


if __name__ == "__main__":
    unittest.main(verbosity=2)
