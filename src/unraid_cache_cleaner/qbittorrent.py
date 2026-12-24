"""Minimal qBittorrent WebUI API client."""

from __future__ import annotations

import json
import re
import urllib.parse
import urllib.request
from http.cookiejar import CookieJar
from pathlib import Path
from typing import Dict, Optional, Sequence, Tuple

from .http_client import JsonHttpClient
from .models import TorrentRecord


#: qBittorrent's id of one torrent. Its delete call also takes ``all``, and several joined by ``|``.
_TORRENT_ID = re.compile(r"[0-9a-fA-F]{40}")


def _number(value: object) -> Optional[float]:
    return value if isinstance(value, (int, float)) and not isinstance(value, bool) else None


def _byte_count(value: object) -> Optional[int]:
    return value if isinstance(value, int) and not isinstance(value, bool) and value >= 0 else None


class QbittorrentClientError(RuntimeError):
    """Raised when qBittorrent cannot be queried safely, or does not accept a removal.

    ``status_code`` is the HTTP status of the answer, ``None`` when there was none to rely on.
    """

    def __init__(self, message: str, *, status_code: Optional[int] = None) -> None:
        super().__init__(message)
        self.status_code = status_code


class QbittorrentClient(JsonHttpClient):
    """Small authenticated client for the qBittorrent WebUI API.

    Shares the fail-closed opener + transport taxonomy of
    :class:`~unraid_cache_cleaner.http_client.JsonHttpClient`, but keeps its own
    request flow: a session ``CookieJar``, a ``Referer`` header, form-encoded
    POSTs (login, torrent removal), plaintext responses, and a one-shot 403
    re-authentication.
    """

    service_name = "qBittorrent"
    error_class = QbittorrentClientError

    def __init__(
        self,
        base_url: str,
        username: str,
        password: str,
        *,
        timeout_seconds: int = 15,
        verify_tls: bool = True,
        max_attempts: int = 1,
    ) -> None:
        self.username = username
        self.password = password
        self._cookie_jar = CookieJar()
        self._authenticated = False
        super().__init__(
            base_url,
            timeout_seconds=timeout_seconds,
            verify_tls=verify_tls,
            max_attempts=max_attempts,
        )

    def _extra_handlers(self) -> Sequence[urllib.request.BaseHandler]:
        return (urllib.request.HTTPCookieProcessor(self._cookie_jar),)

    def _auth_headers(self) -> Sequence[Tuple[str, str]]:
        return (("Referer", self.base_url),)

    def _request(
        self,
        method: str,
        api_path: str,
        *,
        params: Optional[Dict[str, str]] = None,
        form_data: Optional[Dict[str, str]] = None,
        allow_reauth: bool = True,
    ) -> str:
        request_data = None
        headers = {}
        if form_data is not None:
            request_data = urllib.parse.urlencode(form_data).encode("utf-8")
            headers["Content-Type"] = "application/x-www-form-urlencoded"

        request = urllib.request.Request(
            self._build_url(api_path, params),
            data=request_data,
            method=method,
            headers=headers,
        )

        try:
            return self._read_text(request)
        except QbittorrentClientError as exc:
            # ``status_code`` is set by the base ``_on_http_error``; only an HTTP
            # response carries one, so a connect/read failure (status_code None)
            # correctly falls through to re-raise.
            if exc.status_code == 403 and allow_reauth and api_path != "/api/v2/auth/login":
                try:
                    self.login(force=True)
                except QbittorrentClientError as failed:
                    # The request itself was refused, and stays so: the login's own status, or its lack
                    # of one, would say something else about it.
                    raise QbittorrentClientError(str(failed), status_code=403) from None
                return self._request(
                    method,
                    api_path,
                    params=params,
                    form_data=form_data,
                    allow_reauth=False,
                )
            raise

    def login(self, *, force: bool = False) -> None:
        """Authenticate against the WebUI API."""

        if self._authenticated and not force:
            return
        if not self.username:
            raise QbittorrentClientError(
                "QBITTORRENT_USERNAME is required. Do not rely on container-local localhost access."
            )

        try:
            response = self._request(
                "POST",
                "/api/v2/auth/login",
                form_data={
                    "username": self.username,
                    "password": self.password,
                },
                allow_reauth=False,
            ).strip()
        except QbittorrentClientError as exc:
            if exc.status_code is None:
                raise
            # An error body from the login endpoint (or a proxy in front of it) can echo the
            # submitted form, password included: keep the status, never the body.
            # The mapped error already carries no response body, so its diagnosis (a refused
            # redirect, say) is kept, with the status and its standard phrase looked up locally.
            raise QbittorrentClientError(
                f"qBittorrent login failed at /api/v2/auth/login: {exc}",
                status_code=exc.status_code,
            ) from None
        # "Ok." is the normal success response. When this client is exempt from
        # authentication (qBittorrent's "bypass authentication for localhost" or a
        # whitelisted subnet), the login endpoint instead returns an empty 204
        # body. Treat that as success too; only a non-empty, non-"Ok." body such
        # as "Fails." is an actual login failure.
        if response not in ("Ok.", ""):
            # The body is not echoed for the same reason; "Fails." is the WebUI's rejection.
            reason = "credentials rejected" if response == "Fails." else "unexpected response from /api/v2/auth/login"
            raise QbittorrentClientError(f"qBittorrent login failed: {reason}")
        self._authenticated = True

    def fetch_default_save_path(self) -> Path:
        """Return the default save path configured in qBittorrent."""

        self.login()
        response = self._request("GET", "/api/v2/app/defaultSavePath")
        return Path(response.strip())

    def fetch_torrents(self) -> list[TorrentRecord]:
        """Return the current torrent list."""

        self.login()
        response = self._request(
            "GET",
            "/api/v2/torrents/info",
            params={"filter": "all"},
        )
        payload = json.loads(response)
        torrents: list[TorrentRecord] = []
        for item in payload:
            save_path = Path(item.get("save_path") or "")
            content_path = Path(item.get("content_path") or save_path / item.get("name", ""))
            torrents.append(
                TorrentRecord(
                    torrent_hash=item.get("hash", ""),
                    name=item.get("name", ""),
                    state=item.get("state", ""),
                    save_path=save_path,
                    content_path=content_path,
                    progress=float(item.get("progress", 0.0)),
                    ratio=_number(item.get("ratio")),
                    seeding_time=_number(item.get("seeding_time")),
                    active_time=_number(item.get("time_active")),
                    size=_byte_count(item.get("size")),
                    total_size=_byte_count(item.get("total_size")),
                    uploaded=_byte_count(item.get("uploaded")),
                    added_at=_number(item.get("added_on")),
                    completed_at=_number(item.get("completion_on")),
                    content_path_reported=bool(item.get("content_path")),
                )
            )
        return torrents

    def fetch_trackers(self, torrent_hash: str) -> tuple[str, ...]:
        """Return every announce URL of one torrent, qBittorrent's ``** [DHT] **`` entries included.

        The torrent list's ``tracker`` field is no substitute: it holds only the tracker working at
        that moment. The URLs carry the user's passkey, so an error never quotes the reply.
        """

        self.login()
        api_path = "/api/v2/torrents/trackers"
        try:
            entries = json.loads(self._request("GET", api_path, params={"hash": torrent_hash}))
        except (ValueError, RecursionError):
            entries = None
        if not isinstance(entries, list) or not all(
            isinstance(entry, dict) and isinstance(entry.get("url"), str) for entry in entries
        ):
            raise self._unexpected_reply(api_path)
        return tuple(entry["url"] for entry in entries)

    def remove_torrent(self, torrent_hash: str) -> None:
        """Remove one torrent *and its data*.

        A return means qBittorrent accepted the request, not that the data is gone: it deletes the
        files afterwards, and it answers the same for a torrent it does not have.
        """

        if not _TORRENT_ID.fullmatch(torrent_hash):
            raise QbittorrentClientError("Refusing to remove a torrent without exactly one valid hash")
        self.login()
        api_path = "/api/v2/torrents/delete"
        # qBittorrent keeps the files for any ``deleteFiles`` but ``true``, and answers with an empty
        # body. Another body is another page, such as a proxy's sign-in form, and nothing was removed.
        if self._request("POST", api_path, form_data={"hashes": torrent_hash, "deleteFiles": "true"}):
            raise self._unexpected_reply(api_path)

    @staticmethod
    def _unexpected_reply(api_path: str) -> QbittorrentClientError:
        """A 200 answer that is not qBittorrent's. It keeps its status, unlike a lost connection."""

        return QbittorrentClientError(f"qBittorrent sent an unexpected reply from {api_path}", status_code=200)
