"""Tests for the qBittorrent client: login, redirects, and the calls seeding retention makes."""

from __future__ import annotations

import io
import json
import urllib.error
import sys
import unittest
from pathlib import Path
from unittest import mock
from urllib.parse import parse_qs, urlparse

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from _fake_http import FakeHTTPHandler as _FakeHTTPHandler
from _fake_http import FakeHTTPResponse as _FakeHTTPResponse
from unraid_cache_cleaner.qbittorrent import QbittorrentClient, QbittorrentClientError


# --------------------------------------------------------------------------- #
# Redirect safety — real opener, fake socket layer (see tests/_fake_http.py)    #
# --------------------------------------------------------------------------- #

def _client_with_fake(base_url: str, responder):
    client = QbittorrentClient(base_url, "admin", "secret")
    fake = _FakeHTTPHandler(responder)
    client._opener.add_handler(fake)
    return client, fake


_LOGIN_HEADERS = "Set-Cookie: SID=SECRET-SID-COOKIE; path=/\n"


class RedirectSafetyTests(unittest.TestCase):
    def test_cross_host_redirect_refused_no_cookie_or_referer_leak(self) -> None:
        def responder(req):
            if req.get_method() == "POST":  # /api/v2/auth/login
                return _FakeHTTPResponse(200, _LOGIN_HEADERS, b"Ok.")
            return _FakeHTTPResponse(302, "Location: http://evil.example/steal\n")

        client, fake = _client_with_fake("http://qbt:8080", responder)

        with self.assertRaises(QbittorrentClientError) as ctx:
            client.fetch_torrents()

        self.assertIn("refusing to follow", str(ctx.exception))
        # Login populated the SID cookie, so a credential existed that *could*
        # have leaked — the guard is what stops it.
        self.assertIn("SID", {c.name for c in client._cookie_jar})
        # The redirect target is never contacted, so neither the SID cookie nor
        # the Referer base URL can reach it.
        hosts = [urlparse(r.full_url).hostname for r in fake.requests]
        self.assertEqual(set(hosts), {"qbt"})
        for req in fake.requests:
            self.assertNotIn("evil.example", req.full_url)

    def test_tls_downgrade_redirect_refused(self) -> None:
        def responder(req):
            if req.get_method() == "POST":
                return _FakeHTTPResponse(200, _LOGIN_HEADERS, b"Ok.")
            return _FakeHTTPResponse(302, "Location: http://qbt:8080/steal\n")

        client, fake = _client_with_fake("https://qbt:8080", responder)

        with self.assertRaises(QbittorrentClientError) as ctx:
            client.fetch_torrents()

        self.assertIn("refusing to follow", str(ctx.exception))
        self.assertEqual({urlparse(r.full_url).scheme for r in fake.requests}, {"https"})

    def test_same_host_redirect_followed_recarries_cookie_and_referer(self) -> None:
        torrents = json.dumps(
            [{"hash": "abc", "name": "t", "state": "pausedUP",
              "save_path": "/data", "content_path": "/data/t", "progress": 1.0}]
        ).encode("utf-8")

        def responder(req):
            if req.get_method() == "POST":
                return _FakeHTTPResponse(200, _LOGIN_HEADERS, b"Ok.")
            if urlparse(req.full_url).path == "/api/v2/torrents/info":
                return _FakeHTTPResponse(302, "Location: http://qbt:8080/relocated\n")
            return _FakeHTTPResponse(200, "Content-Type: application/json\n", torrents)

        client, fake = _client_with_fake("http://qbt:8080", responder)

        result = client.fetch_torrents()

        self.assertEqual(len(result), 1)
        followed = fake.requests[-1]
        self.assertEqual(urlparse(followed.full_url).path, "/relocated")
        # The followed same-host request still carries the cookie and Referer.
        self.assertIn("SID=SECRET-SID-COOKIE", followed.get_header("Cookie", ""))
        self.assertEqual(followed.get_header("Referer"), "http://qbt:8080")


class RetryTests(unittest.TestCase):
    """Inherited JsonHttpClient retry, exercised through the real qBittorrent flow."""

    @staticmethod
    def _client(responder, *, max_attempts):
        client = QbittorrentClient(
            "http://qbt:8080", "admin", "secret", max_attempts=max_attempts
        )
        client.backoff_seconds = 0  # no real waiting in tests
        client._slept = []
        client._sleep = client._slept.append
        fake = _FakeHTTPHandler(responder)
        client._opener.add_handler(fake)
        return client

    def test_login_post_is_never_retried(self) -> None:
        # A 5xx on the login POST must not be replayed even with retries enabled —
        # re-POSTing a credential is not idempotent.
        posts = {"n": 0}

        def responder(req):
            if req.get_method() == "POST":
                posts["n"] += 1
                return _FakeHTTPResponse(503, "", b"busy")
            return _FakeHTTPResponse(200, "Content-Type: application/json\n", b"[]")

        client = self._client(responder, max_attempts=3)
        with self.assertRaises(QbittorrentClientError) as ctx:
            client.fetch_torrents()  # calls login() first
        self.assertEqual(ctx.exception.status_code, 503)
        self.assertEqual(posts["n"], 1)  # login attempted exactly once
        self.assertEqual(client._slept, [])  # no backoff for a POST

    def test_get_torrents_retries_5xx_then_succeeds(self) -> None:
        state = {"info": 0}

        def responder(req):
            if req.get_method() == "POST":
                return _FakeHTTPResponse(200, _LOGIN_HEADERS, b"Ok.")
            state["info"] += 1
            if state["info"] == 1:
                return _FakeHTTPResponse(503, "", b"busy")
            return _FakeHTTPResponse(200, "Content-Type: application/json\n", b"[]")

        client = self._client(responder, max_attempts=3)
        self.assertEqual(client.fetch_torrents(), [])
        self.assertEqual(state["info"], 2)  # the GET was retried once
        self.assertEqual(client._slept, [0])


class LoginTests(unittest.TestCase):
    def _client(self) -> QbittorrentClient:
        return QbittorrentClient("http://qbt:8080", "admin", "secret")

    def test_login_accepts_ok(self) -> None:
        client = self._client()
        with mock.patch.object(client, "_request", return_value="Ok."):
            client.login()
        self.assertTrue(client._authenticated)

    def test_login_accepts_empty_bypass_response(self) -> None:
        # qBittorrent returns an empty 204 body when the client is auth-bypassed
        # (whitelisted subnet or localhost). That must count as success.
        client = self._client()
        with mock.patch.object(client, "_request", return_value=""):
            client.login()
        self.assertTrue(client._authenticated)

    def test_login_rejects_fails(self) -> None:
        client = self._client()
        with mock.patch.object(client, "_request", return_value="Fails."):
            with self.assertRaises(QbittorrentClientError):
                client.login()
        self.assertFalse(client._authenticated)

    def test_a_login_error_never_carries_the_response_body(self) -> None:
        # A proxy that rejects the login can echo the submitted form, JSON-escaped or not.
        echoed = json.dumps({"error": "denied", "form": {"username": "admin", "password": 'ab"cd'}})
        client = self._client()
        # Through the real error mapping: a 400 whose body echoes the form.
        error = urllib.error.HTTPError("http://qbt:8080/api/v2/auth/login", 400, "Bad", {}, io.BytesIO(echoed.encode()))
        with mock.patch.object(client._opener, "open", side_effect=error):
            with self.assertRaises(QbittorrentClientError) as raised:
                client.login()
        self.assertEqual(
            str(raised.exception),
            "qBittorrent login failed at /api/v2/auth/login: HTTP 400 Bad Request from qBittorrent",
        )
        self.assertEqual(raised.exception.status_code, 400)
        # A refused login redirect, through the real redirect handler, keeps its diagnosis and
        # shows the status with its standard phrase.
        redirecting, _fake = _client_with_fake(
            "http://qbt:8080", lambda req: _FakeHTTPResponse(302, "Location: http://evil.example/\n")
        )
        with self.assertRaises(QbittorrentClientError) as redirected:
            redirecting.login()
        self.assertIn("HTTP 302 Found", str(redirected.exception))
        self.assertIn("refusing to follow", str(redirected.exception))
        with mock.patch.object(client, "_request", return_value=f"rejected {echoed}"):
            with self.assertRaises(QbittorrentClientError) as unexpected:
                client.login()
        self.assertNotIn("cd", str(unexpected.exception))
        self.assertNotIn("password", str(unexpected.exception))


_HASH = "0123456789abcdef0123456789abcdef01234567"
_PASSKEY = "deadbeefdeadbeef"
_EMPTY = _FakeHTTPResponse(200, "")


def _json_reply(value: object) -> _FakeHTTPResponse:
    return _FakeHTTPResponse(200, "Content-Type: application/json\n", json.dumps(value).encode("utf-8"))


class RetentionCallTests(unittest.TestCase):
    """The seeding fields, the full announce list and the removal (#162)."""

    @staticmethod
    def _client(*replies: _FakeHTTPResponse):
        """A client whose logins succeed and whose other requests get ``replies`` in turn."""

        pending = list(replies)

        def responder(req):
            if urlparse(req.full_url).path == "/api/v2/auth/login":
                return _FakeHTTPResponse(200, _LOGIN_HEADERS, b"Ok.")
            return pending.pop(0)

        return _client_with_fake("http://qbt:8080", responder)

    @staticmethod
    def _calls(fake) -> list:
        return [(req.get_method(), urlparse(req.full_url).path) for req in fake.requests]

    def test_the_torrent_list_carries_what_retention_judges_by(self) -> None:
        keys = ("ratio", "seeding_time", "time_active", "size", "total_size", "added_on", "completion_on")
        rows = [
            (0.5, 604800, 691200, 1234, 5678, 1766430000, 1766440000), (1, 0, 0, 0, 0, 0, 0),
            (None, "604800", "691200", True, 1.5, "now", "now"), (-1,) * 7,
        ]
        client, _fake = self._client(_json_reply(
            [{"hash": _HASH, "progress": 1, **dict(zip(keys, row))} for row in rows] + [{"hash": _HASH, "progress": 1}]
        ))
        self.assertEqual(
            [(t.ratio, t.seeding_time, t.active_time, t.size, t.total_size, t.added_at, t.completed_at)
             for t in client.fetch_torrents()],
            # Unknown is None, never zero. A negative number is kept for the verdict to refuse by value.
            [rows[0], rows[1], (None,) * 7, (-1, -1, -1, None, None, -1, -1), (None,) * 7],
        )

    def test_the_torrent_list_carries_the_uploaded_bytes(self) -> None:
        # The entry has the count of the current session as well, which is not the one that is asked for.
        entry = {"hash": _HASH, "progress": 1, "uploaded_session": 5}
        counts, no_counts = (617, 0, 2**40), (-1, 1.5, True, "617", None)
        client, _fake = self._client(_json_reply([{**entry, "uploaded": n} for n in (*counts, *no_counts)] + [entry]))
        self.assertEqual([t.uploaded for t in client.fetch_torrents()], [*counts, *(None,) * 6])

    def test_a_content_path_guessed_from_the_name_is_told_from_a_reported_one(self) -> None:
        entry = {"hash": _HASH, "name": "shown name", "save_path": "/data", "progress": 1}
        client, _fake = self._client(_json_reply([
            {**entry, "content_path": "/data/real name"}, {**entry, "content_path": ""}, entry,
        ]))
        self.assertEqual(
            [(str(t.content_path), t.content_path_reported) for t in client.fetch_torrents()],
            [("/data/real name", True), ("/data/shown name", False), ("/data/shown name", False)],
        )

    def test_the_full_announce_list_is_returned_for_one_hash(self) -> None:
        urls = ("** [DHT] **", "** [PeX] **", "** [LSD] **", f"https://a.example/{_PASSKEY}", "udp://b.example:1")
        client, fake = self._client(_json_reply([{"url": url, "status": 1, "tier": -1} for url in urls]))
        self.assertEqual(client.fetch_trackers(_HASH), urls)
        request = fake.requests[-1]
        self.assertEqual(self._calls(fake)[-1], ("GET", "/api/v2/torrents/trackers"))
        self.assertEqual(parse_qs(urlparse(request.full_url).query), {"hash": [_HASH]})

    def test_a_malformed_announce_list_is_an_error_that_never_quotes_it(self) -> None:
        url = f"https://a.example/{_PASSKEY}/announce"
        for body in (
            json.dumps({"url": url}), json.dumps([url]), json.dumps([{"url": url}, {"tier": 0}]),
            json.dumps([{"url": url}, {"url": None}]), json.dumps([{"url": [url]}]), json.dumps([{"url": url}])[:-3],
            f"<html>{url}</html>", "null", "", "[" * 200000,
        ):
            with self.subTest(body=body[:40]):
                client, _fake = self._client(_FakeHTTPResponse(200, "", body.encode("utf-8")))
                self._assert_unexpected_reply(lambda: client.fetch_trackers(_HASH), "/api/v2/torrents/trackers")

    def _assert_unexpected_reply(self, call, api_path: str) -> None:
        with self.assertRaises(QbittorrentClientError) as raised:
            call()
        self.assertEqual(str(raised.exception), f"qBittorrent sent an unexpected reply from {api_path}")
        self.assertIsNone(raised.exception.__context__)  # nor does a traceback show it
        # An answer did arrive: the caller can tell this from a lost connection, which has no status.
        self.assertEqual(raised.exception.status_code, 200)

    def test_an_http_error_keeps_its_status(self) -> None:
        client, _fake = self._client(_FakeHTTPResponse(404, ""))
        with self.assertRaises(QbittorrentClientError) as raised:
            client.fetch_trackers(_HASH)
        self.assertEqual(raised.exception.status_code, 404)

    def test_a_removal_posts_one_hash_and_deletes_the_files(self) -> None:
        client, fake = self._client(_EMPTY)
        self.assertIsNone(client.remove_torrent(_HASH))
        request = fake.requests[-1]
        self.assertEqual(self._calls(fake)[-1], ("POST", "/api/v2/torrents/delete"))
        self.assertEqual(urlparse(request.full_url).query, "")
        self.assertEqual(parse_qs(request.data.decode("ascii")), {"hashes": [_HASH], "deleteFiles": ["true"]})

    def test_a_removal_of_anything_but_one_hash_sends_nothing(self) -> None:
        for value in ("", " ", "all", "ALL", f"{_HASH}|{_HASH}", _HASH[:-1], f"{_HASH}0", f"{_HASH}\n", "*"):
            with self.subTest(value=value):
                client, fake = self._client(_EMPTY)
                with self.assertRaises(QbittorrentClientError):
                    client.remove_torrent(value)
                self.assertEqual(fake.requests, [])

    def test_a_removal_answered_with_a_page_is_not_reported_as_accepted(self) -> None:
        client, _fake = self._client(_FakeHTTPResponse(200, "", b"<html>Sign in"))
        self._assert_unexpected_reply(lambda: client.remove_torrent(_HASH), "/api/v2/torrents/delete")

    def test_a_redirected_removal_is_not_reported_as_accepted(self) -> None:
        # Followed, it would be a GET, and an empty answer to that would pass for qBittorrent's own.
        client, fake = self._client(_FakeHTTPResponse(302, "Location: http://qbt:8080/other\n"), _EMPTY)
        with self.assertRaises(QbittorrentClientError) as raised:
            client.remove_torrent(_HASH)
        self.assertEqual(raised.exception.status_code, 302)
        self.assertEqual(self._calls(fake)[-1], ("POST", "/api/v2/torrents/delete"))

    def test_an_expired_session_is_renewed_once(self) -> None:
        for call, reply in (("fetch_trackers", _json_reply([])), ("remove_torrent", _EMPTY)):
            with self.subTest(call=call):
                client, fake = self._client(_FakeHTTPResponse(403, ""), reply)
                getattr(client, call)(_HASH)
                login, first, renewed, second = self._calls(fake)
                self.assertEqual((login, renewed), (("POST", "/api/v2/auth/login"),) * 2)
                self.assertEqual(first, second)
                self.assertEqual(fake.requests[1].data, fake.requests[3].data)

                client, fake = self._client(_FakeHTTPResponse(403, ""), _FakeHTTPResponse(403, ""))
                with self.assertRaises(QbittorrentClientError) as raised:
                    getattr(client, call)(_HASH)
                self.assertEqual(raised.exception.status_code, 403)
                self.assertEqual(len(fake.requests), 4)

    def test_a_call_whose_session_cannot_be_renewed_stays_refused(self) -> None:
        # Whatever the login says or does not say, the call itself got a 403: nothing was carried out.
        for answer in (_FakeHTTPResponse(200, "", b"Fails."), _FakeHTTPResponse(200, "", b"\xff"),
                       _FakeHTTPResponse(401, ""), _FakeHTTPResponse(503, ""), OSError("dropped")):
            with self.subTest(answer=answer):
                logins = [_FakeHTTPResponse(200, _LOGIN_HEADERS, b"Ok."), answer]

                def responder(req):
                    if urlparse(req.full_url).path != "/api/v2/auth/login":
                        return _FakeHTTPResponse(403, "")
                    reply = logins.pop(0)
                    if isinstance(reply, OSError):
                        raise reply
                    return reply

                client, _fake = _client_with_fake("http://qbt:8080", responder)
                with self.assertRaises(QbittorrentClientError) as raised:
                    client.remove_torrent(_HASH)
                self.assertEqual(raised.exception.status_code, 403)

    def test_a_removal_is_never_replayed_after_a_failure(self) -> None:
        for failure in (_FakeHTTPResponse(503, "", b"busy"), OSError("timed out")):
            with self.subTest(failure=failure):
                sent = []

                def responder(req):
                    if urlparse(req.full_url).path == "/api/v2/auth/login":
                        return _FakeHTTPResponse(200, _LOGIN_HEADERS, b"Ok.")
                    sent.append(req)
                    if isinstance(failure, OSError):
                        raise failure
                    return failure

                client = QbittorrentClient("http://qbt:8080", "admin", "secret", max_attempts=3)
                client._sleep = lambda seconds: None
                client._opener.add_handler(_FakeHTTPHandler(responder))
                with self.assertRaises(QbittorrentClientError):
                    client.remove_torrent(_HASH)
                self.assertEqual(len(sent), 1)


if __name__ == "__main__":
    unittest.main()
