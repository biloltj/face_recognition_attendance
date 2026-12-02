import getpass
import hashlib
import os
from urllib.parse import quote, urlsplit, urlunsplit
import os
from dotenv import load_dotenv
import cv2
import requests


BASE_URL = os.getenv("BASE_URL")
USERNAME = os.getenv("USERNAME")

# Enable only if your teacher confirmed this media port is forwarded to DSS.
USE_PUBLIC_MEDIA_ADDRESS = True
PUBLIC_IP = os.getenv("PUBLIC_IP")
PUBLIC_PORT = 9100

STREAM_TYPE = "1"  # 1 = main stream, 2 = substream

AUTHORIZE = "/brms/api/v1.0/accounts/authorize"
DEVICE_TREE = "/brms/api/v1.0/tree/devices"
START_VIDEO = "/brms/api/v1.0/MTS/Video/StartVideo"


def md5(text):
    return hashlib.md5(text.encode("utf-8")).hexdigest()


def post(http, path, payload, token=None):
    headers = {"X-Subject-Token": token} if token else {}
    response = http.post(
        BASE_URL.rstrip("/") + path,
        json=payload,
        headers=headers,
        timeout=(5, 15),
        allow_redirects=False,
    )
    try:
        body = response.json()
    except ValueError:
        raise RuntimeError(
            f"{path} returned HTTP {response.status_code} without JSON."
        ) from None

    if not isinstance(body, dict):
        raise RuntimeError(f"{path} returned an unexpected response.")
    return response, body


def login(http, password):
    identity = {"userName": USERNAME, "ipAddress": "", "clientType": "WINPC_V2"}
    response, body = post(http, AUTHORIZE, identity)
    challenge = body.get("data") or body
    realm = challenge.get("realm")
    random_key = challenge.get("randomKey")

    if not realm or not random_key:
        raise RuntimeError(
            f"Login challenge missing realm or randomKey (HTTP {response.status_code})."
        )

    password_hash = md5(password)
    user_hash = md5(USERNAME + password_hash)
    realm_hash = md5(f"{USERNAME}:{realm}:{md5(user_hash)}")
    signature = md5(f"{realm_hash}:{random_key}")

    response, body = post(http, AUTHORIZE, {
        **identity,
        "randomKey": random_key,
        "signature": signature,
        "publicKey": "",
        "userType": "0",
        "loginType": "1",
    })

    token = (
        response.headers.get("X-Subject-Token")
        or body.get("token")
        or (body.get("data") or {}).get("token")
    )
    if response.status_code != 200 or not token:
        raise RuntimeError(
            f"DSS login failed (HTTP {response.status_code}, DSS code {body.get('code')})."
        )
    return token


def api_data(http, path, payload, token):
    response, body = post(http, path, payload, token)
    code = body.get("code")
    if response.status_code != 200 or str(code) != "1000":
        raise RuntimeError(
            f"{path} failed (HTTP {response.status_code}, DSS code {code})."
        )
    return body.get("data") or {}


def list_channels(http, token):
    data = api_data(http, DEVICE_TREE, {
        "deviceCodes": [],
        "categories": [],
        "containVirtualDevice": "0",
        "sourceTypes": [],
        "resourceTypes": [1],
        "filterAreaAuthority": "0",
    }, token)

    channels = {}
    for device in data.get("devices") or []:
        for unit in device.get("units") or []:
            if str(unit.get("unitType")) != "1":
                continue
            for channel in unit.get("channels") or []:
                channel_id = channel.get("channelCode")
                if channel_id:
                    name = (
                        channel.get("channelName")
                        or channel.get("name")
                        or device.get("name")
                        or channel_id
                    )
                    channels[str(channel_id)] = name
    return list(channels.items())


def get_stream_url(http, token, channel_id, address_index):
    data = api_data(http, START_VIDEO, {"data": {
        "channelId": channel_id,
        "streamType": STREAM_TYPE,
        "dataType": "1",
        "enableRtsps": "0",
        "enableMulticast": "0",
        "fakeSdp": "0",
    }}, token)

    if str(data.get("protocol")) == "1":
        raise RuntimeError("DSS returned CNM3. Use Dahua DPSDK for CNM3 playback.")

    addresses = [
        address.strip()
        for address in (data.get("url") or "").split("|")
        if address.strip()
    ]
    stream_token = data.get("token")
    if not addresses or not stream_token:
        raise RuntimeError("DSS did not return a media address and stream token.")
    if not 0 <= address_index < len(addresses):
        raise RuntimeError(f"DSS returned {len(addresses)} media address(es).")

    parts = urlsplit(addresses[address_index])
    if parts.scheme not in ("rtsp", "rtsps") or not parts.hostname:
        raise RuntimeError("DSS did not return an RTSP or RTSPS address.")

    host = parts.netloc
    if USE_PUBLIC_MEDIA_ADDRESS:
        host = f"{PUBLIC_IP}:{PUBLIC_PORT}"

    token_query = "token=" + quote(str(stream_token), safe="")
    query = f"{parts.query}&{token_query}" if parts.query else token_query
    final_url = urlunsplit((parts.scheme, host, parts.path, query, ""))
    destination = urlsplit(final_url)
    print(f"RTSP destination: {destination.hostname}, port {destination.port or 554}")
    return final_url

def preview(url):
    os.environ.setdefault("OPENCV_FFMPEG_CAPTURE_OPTIONS", "rtsp_transport;tcp")
    if hasattr(cv2, "setLogLevel"):
        cv2.setLogLevel(0)
    capture = cv2.VideoCapture()

    try:
        if not capture.open(url, cv2.CAP_FFMPEG, [
            cv2.CAP_PROP_OPEN_TIMEOUT_MSEC, 8000,
            cv2.CAP_PROP_READ_TIMEOUT_MSEC, 8000,
        ]):
            raise RuntimeError("Could not open RTSP. Check the DSS media address and port.")

        first_frame = True
        while True:
            ok, frame = capture.read()
            if not ok or frame is None:
                raise RuntimeError("RTSP opened, but OpenCV stopped receiving video frames.")

            if first_frame:
                height, width = frame.shape[:2]
                print(f"First frame received ({width} × {height}). Press Q or Esc to quit.")
                first_frame = False

            cv2.imshow("DSS camera preview", frame)
            if cv2.waitKey(1) & 0xFF in (ord("q"), ord("Q"), 27):
                break
    finally:
        capture.release()
        cv2.destroyAllWindows()


def main():
    password = getpass.getpass("DSS password: ")
    with requests.Session() as http:
        ca_bundle = os.environ.get("DSS_CA_BUNDLE")
        if ca_bundle:
            http.verify = ca_bundle
        elif os.environ.get("DSS_INSECURE_TEST") == "1":
            http.verify = False
            print("Diagnostic mode: HTTPS certificate verification is disabled.")

        print("Logging in to DSS...")
        channels = list_channels(http, login(http, password))
        if not channels:
            raise RuntimeError("DSS returned no video channels. Check Live View permissions.")

        for number, (channel_id, name) in enumerate(channels, start=1):
            print(f"{number}. {name} ({channel_id})")

        selection = int(input("Camera number: "))
        if not 1 <= selection <= len(channels):
            raise RuntimeError("Choose a camera number from the list.")
        address_index = int(input("DSS media address index [0]: ").strip() or "0")

        # Request a fresh API token after waiting for camera selection.
        token = login(http, password)
        channel_id, name = channels[selection - 1]
        print(f"Opening {name}...")
        preview(get_stream_url(http, token, channel_id, address_index))


if __name__ == "__main__":
    try:
        main()
    except requests.exceptions.SSLError:
        raise SystemExit(
            "DSS certificate verification failed. Set DSS_CA_BUNDLE and use "
            "the hostname on the certificate, or use diagnostic mode on your "
            "university's trusted network or VPN."
        ) from None
    except requests.RequestException as error:
        raise SystemExit(f"DSS API request failed ({type(error).__name__}).") from None
    except cv2.error:
        raise SystemExit("OpenCV preview failed. Check desktop and FFmpeg support.") from None
    except (RuntimeError, ValueError) as error:
        raise SystemExit(str(error)) from None
    except KeyboardInterrupt:
        raise SystemExit("\nPreview stopped.") from None