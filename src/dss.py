"""Request live video from Dahua DSS without exposing stream URLs to the dashboard."""

from __future__ import annotations

import hashlib
import os
import re
import socket
import ssl
from dataclasses import dataclass, field
from urllib.parse import quote, urlsplit, urlunsplit

import cv2
import requests

AUTHORIZE = "/brms/api/v1.0/accounts/authorize"
DEVICE_TREE = "/brms/api/v1.0/tree/devices"
START_VIDEO = "/brms/api/v1.0/MTS/Video/StartVideo"
READ_TIMEOUT_MS = 8000


class DSSError(Exception):
    """A safe error message that can be shown to the dashboard operator."""


class DSSChannelUnavailable(DSSError):
    pass


class DSSCertificateError(DSSError):
    pass


class _PinnedCertificateAdapter(requests.adapters.HTTPAdapter):
    def __init__(self, fingerprint: str):
        self.fingerprint = fingerprint
        super().__init__()

    def init_poolmanager(self, connections, maxsize, block=False, **pool_kwargs):
        super().init_poolmanager(
            connections, maxsize, block=block, assert_fingerprint=self.fingerprint, **pool_kwargs,
        )


def _md5(value: str) -> str:
    # Required by the DSS challenge protocol. The requests themselves use verified HTTPS.
    return hashlib.md5(value.encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class DSSClient:
    base_url: str = field(repr=False)
    username: str = field(repr=False)
    password: str = field(repr=False)
    media_address: str | None = field(default=None, repr=False)
    address_index: int = 0
    ca_bundle: str | None = field(default=None, repr=False)
    cert_sha256: str | None = None

    @classmethod
    def from_settings(cls, settings, password: str) -> DSSClient:
        base_url = (settings.get("BASE_URL") or "").rstrip("/")
        username = settings.get("USERNAME")
        try:
            parts = urlsplit(base_url)
            if (
                parts.scheme != "https" or not parts.hostname or parts.username is not None
                or parts.password is not None or parts.path or parts.query or parts.fragment or not username
            ):
                raise ValueError
        except ValueError:
            raise DSSError("Configure a DSS HTTPS server address and username in the server's .env file.") from None

        use_public_address = (settings.get("USE_PUBLIC_MEDIA_ADDRESS") or "").lower() in {"1", "true", "yes", "on"}
        media_address = None
        try:
            address_index = int(settings.get("DSS_ADDRESS_INDEX") or "0")
            if address_index < 0:
                raise ValueError
            if use_public_address:
                host = (settings.get("PUBLIC_IP") or "").strip("[]")
                port = int(settings.get("PUBLIC_PORT") or "9100")
                if not host or any(c.isspace() or c in "/?#@[]" for c in host) or not 1 <= port <= 65535:
                    raise ValueError
                media_address = f"[{host}]:{port}" if ":" in host else f"{host}:{port}"
        except ValueError:
            raise DSSError("Check the DSS media address, port, and address index in the server settings.") from None

        ca_bundle = settings.get("DSS_CA_BUNDLE") or None
        cert_sha256 = settings.get("DSS_CERT_SHA256") or None
        if cert_sha256:
            cert_sha256 = cert_sha256.strip().replace(":", "").lower()
            if not re.fullmatch(r"[0-9a-f]{64}", cert_sha256):
                raise DSSError("DSS_CERT_SHA256 must contain the DSS certificate's SHA-256 fingerprint.")
            if ca_bundle:
                raise DSSError("Configure one DSS trust method: DSS_CA_BUNDLE or DSS_CERT_SHA256.")
        return cls(base_url, username, password, media_address, address_index, ca_bundle, cert_sha256)

    def _http(self):
        http = requests.Session()
        if self.cert_sha256:
            # Pin checks run during the TLS handshake, before DSS receives the request.
            http.trust_env = False
            http.mount("https://", _PinnedCertificateAdapter(self.cert_sha256))
        return http

    def _request(self, send, path, **kwargs):
        try:
            return send(
                self.base_url + path, timeout=(5, 15), allow_redirects=False,
                verify=self.ca_bundle or not self.cert_sha256, **kwargs,
            )
        except requests.exceptions.SSLError:
            if self.cert_sha256:
                message = "DSS HTTPS verification failed. Check that the server still presents the approved certificate."
            else:
                message = "This computer cannot verify the DSS certificate. Configure DSS_CA_BUNDLE or DSS_CERT_SHA256 on the server."
            raise DSSCertificateError(message) from None
        except (requests.RequestException, OSError, ValueError):
            raise DSSError("Could not get a response from DSS. Check the server connection and configuration.") from None

    def check_https(self) -> None:
        """Check the same TLS settings as login, without sending account details."""
        with self._http() as http:
            self._request(http.head, "/")

    def presented_certificate_sha256(self) -> str:
        """Read a candidate certificate fingerprint for an operator to confirm."""
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        context.check_hostname = False
        context.verify_mode = ssl.CERT_NONE
        address = urlsplit(self.base_url)
        try:
            with socket.create_connection((address.hostname, address.port or 443), timeout=5) as connection:
                with context.wrap_socket(connection, server_hostname=address.hostname) as peer:
                    certificate = peer.getpeercert(binary_form=True)
        except (OSError, ValueError):
            raise DSSCertificateError("Could not read the certificate presented by the DSS server.") from None
        if not certificate:
            raise DSSCertificateError("DSS did not present a certificate.")
        return hashlib.sha256(certificate).hexdigest()

    def _post(self, http, path, payload, token=None):
        headers = {"X-Subject-Token": token} if token else {}
        response = self._request(http.post, path, json=payload, headers=headers)
        try:
            body = response.json()
        except ValueError:
            raise DSSError("DSS returned an unexpected response.") from None
        if not isinstance(body, dict):
            raise DSSError("DSS returned an unexpected response.")
        return response, body

    def _login(self, http):
        identity = {"userName": self.username, "ipAddress": "", "clientType": "WINPC_V2"}
        _, body = self._post(http, AUTHORIZE, identity)
        challenge = body.get("data") or body
        if not isinstance(challenge, dict) or not challenge.get("realm") or not challenge.get("randomKey"):
            raise DSSError("DSS did not return a login challenge.")

        realm = challenge["realm"]
        random_key = challenge["randomKey"]
        user_hash = _md5(self.username + _md5(self.password))
        realm_hash = _md5(f"{self.username}:{realm}:{_md5(user_hash)}")
        signature = _md5(f"{realm_hash}:{random_key}")
        response, body = self._post(http, AUTHORIZE, {
            **identity, "randomKey": random_key, "signature": signature,
            "publicKey": "", "userType": "0", "loginType": "1",
        })
        data = body.get("data")
        token = response.headers.get("X-Subject-Token") or body.get("token")
        if not token and isinstance(data, dict):
            token = data.get("token")
        if response.status_code != 200 or not isinstance(token, str) or not token:
            raise DSSError("DSS login failed. Check the account and password.")
        return token

    def _data(self, http, path, payload, token, error):
        response, body = self._post(http, path, payload, token)
        data = body.get("data") or {}
        if response.status_code != 200 or str(body.get("code")) != "1000" or not isinstance(data, dict):
            raise DSSError(error)
        return data

    def _channels(self, http, token) -> dict[str, str]:
        data = self._data(http, DEVICE_TREE, {
            "deviceCodes": [], "categories": [], "containVirtualDevice": "0", "sourceTypes": [],
            "resourceTypes": [1], "filterAreaAuthority": "0",
        }, token, "DSS could not list the available cameras.")
        channels = {}
        for device in data.get("devices") or []:
            for unit in device.get("units") or []:
                if str(unit.get("unitType")) != "1":
                    continue
                for channel in unit.get("channels") or []:
                    channel_id = channel.get("channelCode")
                    if channel_id:
                        channels[str(channel_id)] = str(
                            channel.get("channelName") or channel.get("name") or device.get("name") or channel_id
                        )
        return channels

    def list_channels(self) -> dict[str, str]:
        with self._http() as http:
            return self._channels(http, self._login(http))

    def _stream_url(self, http, token, channel_id: str) -> str:
        data = self._data(http, START_VIDEO, {"data": {
            "channelId": channel_id, "streamType": "1", "dataType": "1",
            "enableRtsps": "0", "enableMulticast": "0", "fakeSdp": "0",
        }}, token, "DSS could not start live video for the selected camera.")
        if str(data.get("protocol")) == "1":
            raise DSSError("DSS returned a protocol the app cannot use for live video.")

        raw_addresses = data.get("url")
        stream_token = data.get("token")
        if not isinstance(raw_addresses, str) or not isinstance(stream_token, str) or not stream_token:
            raise DSSError("DSS did not return a video address and stream token.")
        addresses = [url.strip() for url in raw_addresses.split("|") if url.strip()]
        if not addresses:
            raise DSSError("DSS did not return a video address.")
        if self.address_index >= len(addresses):
            raise DSSError("The configured DSS media address index is unavailable for this camera.")
        try:
            parts = urlsplit(addresses[self.address_index])
            if parts.scheme not in {"rtsp", "rtsps"} or not parts.hostname:
                raise ValueError
            host = self.media_address or parts.netloc
            token_query = "token=" + quote(stream_token, safe="")
            query = "&".join(filter(None, (parts.query, token_query)))
            return urlunsplit((parts.scheme, host, parts.path, query, ""))
        except ValueError:
            raise DSSError("DSS returned an invalid video address.") from None

    def open_camera(self, channel_id: str) -> tuple[cv2.VideoCapture, str]:
        with self._http() as http:
            token = self._login(http)
            channels = self._channels(http, token)
            if channel_id not in channels:
                raise DSSChannelUnavailable("This camera is unavailable to the configured DSS account.")
            url = self._stream_url(http, token, channel_id)

        os.environ.setdefault("OPENCV_FFMPEG_CAPTURE_OPTIONS", "rtsp_transport;tcp")
        # A token is embedded in the RTSP URL. Keep it out of native capture diagnostics.
        os.environ["OPENCV_FFMPEG_LOGLEVEL"] = "-8"  # FFmpeg AV_LOG_QUIET
        logging = cv2 if hasattr(cv2, "getLogLevel") else cv2.utils.logging
        previous_level = logging.getLogLevel()
        logging.setLogLevel(0)
        try:
            capture = cv2.VideoCapture(url, cv2.CAP_FFMPEG, [
                cv2.CAP_PROP_OPEN_TIMEOUT_MSEC, READ_TIMEOUT_MS,
                cv2.CAP_PROP_READ_TIMEOUT_MSEC, READ_TIMEOUT_MS,
            ])
        except cv2.error:
            raise DSSError("Could not open the DSS video stream.") from None
        finally:
            logging.setLogLevel(previous_level)
        return capture, channels[channel_id]
