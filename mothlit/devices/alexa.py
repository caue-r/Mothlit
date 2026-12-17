"""Amazon Alexa: sign-in and the smart home API of the Alexa website (unofficial).

Since December 2026 the SmartThings API needs a paid plan, which is not sold in Brazil. Alexa still
reaches the air conditioner through its own SmartThings integration, so Mothlit asks Alexa instead.

There is no official Alexa API for this: these are the endpoints the Alexa website and app use
(the same ones as github.com/Apollon77/alexa-remote), so Amazon can change them without notice.

Sign-in is the one the Alexa app does: an Amazon login page with PKCE that ends on /ap/maplanding with
an authorization code; /auth/register trades it for a refresh token. With the refresh token, each
session gets fresh cookies from /ap/exchangetoken/cookies.
"""

import base64
import hashlib
import json
import logging
import secrets
import threading
from dataclasses import dataclass
from typing import Any
from urllib.parse import parse_qs, urlencode, urlparse

import httpx

from .base import DeviceError

log = logging.getLogger(__name__)

# The login page is always amazon.com for "western" countries; the account's own marketplace
# (amazon.com.br) serves the cookies and the Alexa website.
LOGIN_DOMAIN = "amazon.com"
DEFAULT_MARKETPLACE = "amazon.com.br"
APP_NAME = "Mothlit"
_APP_VERSION = "2.2.651540.0"
_APP_DEVICE_TYPE = "A2IVLV5VM2W81"  # the Alexa app for iOS
_USER_AGENT = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/130.0 Safari/537.36"
_APP_USER_AGENT = f"AmazonWebView/Amazon Alexa/{_APP_VERSION}/iOS/18.3.1/iPhone"

_ENDPOINTS_QUERY = (
    "query { endpoints { items { friendlyName "
    "displayCategories { primary { value } } legacyAppliance { applianceId capabilities } } } }"
)


class AlexaAuthError(DeviceError):
    """Amazon no longer accepts the saved sign-in: run setup again."""


# --- sign-in ---


@dataclass
class LoginRequest:
    url: str
    verifier: str  # PKCE: proves that whoever trades the code is who opened the login page
    device_id: str


def login_url(language: str = "pt_BR") -> LoginRequest:
    """Amazon login page for the browser. When it finishes, the address bar has the authorization code."""
    verifier = _b64url(secrets.token_bytes(32))
    challenge = _b64url(hashlib.sha256(verifier.encode()).digest())
    # Same shape as the Alexa app: hex of 32 hex characters, plus "#" and the app's device type, in hex
    device_id = secrets.token_hex(16).upper().encode().hex() + f"#{_APP_DEVICE_TYPE}".encode().hex()
    params = {
        "openid.return_to": f"https://www.{LOGIN_DOMAIN}/ap/maplanding",
        "openid.assoc_handle": "amzn_dp_project_dee_ios",
        "openid.identity": "http://specs.openid.net/auth/2.0/identifier_select",
        "pageId": "amzn_dp_project_dee_ios",
        "accountStatusPolicy": "P1",
        "openid.claimed_id": "http://specs.openid.net/auth/2.0/identifier_select",
        "openid.mode": "checkid_setup",
        "openid.ns.oa2": f"http://www.{LOGIN_DOMAIN}/ap/ext/oauth/2",
        "openid.oa2.client_id": f"device:{device_id}",
        "openid.ns.pape": "http://specs.openid.net/extensions/pape/1.0",
        "openid.oa2.response_type": "code",
        "openid.ns": "http://specs.openid.net/auth/2.0",
        "openid.pape.max_auth_age": "0",
        "openid.oa2.scope": "device_auth_access",
        "openid.oa2.code_challenge_method": "S256",
        "openid.oa2.code_challenge": challenge,
        "language": language,
    }
    return LoginRequest(f"https://www.{LOGIN_DOMAIN}/ap/signin?{urlencode(params)}", verifier, device_id)


def extract_authorization_code(text: str) -> str:
    """Accepts the address of the page the login ends on (…/ap/maplanding?…) or just the code."""
    text = text.strip()
    if not text:
        raise ValueError("nothing was pasted.")
    if text.startswith("http"):
        params = parse_qs(urlparse(text).query)
        code = (params.get("openid.oa2.authorization_code") or [""])[0]
        if not code:
            raise ValueError("this address has no authorization code. Copy it after the login finishes.")
        return code
    return text


def register(code: str, login: LoginRequest, transport: httpx.BaseTransport | None = None) -> str:
    """Registers Mothlit as a device of the account and returns the refresh token."""
    body = {
        "requested_extensions": ["device_info", "customer_info"],
        "cookies": {"website_cookies": [], "domain": f".{LOGIN_DOMAIN}"},
        "registration_data": {
            "domain": "Device",
            "app_version": _APP_VERSION,
            "device_type": _APP_DEVICE_TYPE,
            "device_name": f"%FIRST_NAME%'s%DUPE_STRATEGY_1ST%{APP_NAME}",
            "os_version": "18.3.1",
            "device_serial": secrets.token_hex(16),
            "device_model": "iPhone",
            "app_name": APP_NAME,
            "software_version": "1",
        },
        "auth_data": {
            "client_id": login.device_id,
            "authorization_code": code,
            "code_verifier": login.verifier,
            "code_algorithm": "SHA-256",
            "client_domain": "DeviceLegacy",
        },
        "requested_token_type": ["bearer", "mac_dms", "website_cookies"],
    }
    headers = {"User-Agent": _APP_USER_AGENT, "Accept": "application/json",
               "x-amzn-identity-auth-domain": f"api.{LOGIN_DOMAIN}"}
    try:
        with httpx.Client(transport=transport, timeout=20) as http:
            response = http.post(f"https://api.{LOGIN_DOMAIN}/auth/register", json=body, headers=headers)
    except httpx.HTTPError as e:
        raise DeviceError("No connection to Amazon. Check the internet.") from e
    try:
        return response.json()["response"]["success"]["tokens"]["bearer"]["refresh_token"]
    except (ValueError, KeyError, TypeError):
        log.warning("Alexa registration refused (HTTP %s)", response.status_code)
        raise DeviceError("Amazon refused the sign-in. Open a new login link and try again.") from None


# --- smart home API ---


class AlexaClient:
    """Session on the Alexa website of the account's marketplace. Thread-safe."""

    def __init__(self, refresh_token: str, marketplace: str = DEFAULT_MARKETPLACE,
                 transport: httpx.BaseTransport | None = None, timeout: float = 30.0):
        # Alexa usually answers in ~1 s, but when it asks the device itself it can take 10–15 s
        self._refresh_token = refresh_token
        self._marketplace = marketplace
        self._base = f"https://alexa.{marketplace}"
        self._http = httpx.Client(transport=transport, timeout=timeout, headers={"User-Agent": _USER_AGENT})
        self._signed_in = False
        self._lock = threading.Lock()

    def endpoints(self) -> list[dict[str, Any]]:
        """Smart home devices of the account (name, category, applianceId, capabilities)."""
        data = self._request("POST", "/nexus/v1/graphql", json={"query": _ENDPOINTS_QUERY})
        items = ((data.get("data") or {}).get("endpoints") or {}).get("items")
        if not isinstance(items, list):
            raise DeviceError("Unexpected answer from Alexa when listing the devices.")
        devices = []
        for item in items:
            legacy = item.get("legacyAppliance") or {}
            capabilities = legacy.get("capabilities") or []
            if isinstance(capabilities, str):
                capabilities = json.loads(capabilities)
            devices.append({
                "name": item.get("friendlyName") or "",
                "category": (((item.get("displayCategories") or {}).get("primary")) or {}).get("value"),
                "appliance_id": legacy.get("applianceId"),
                "capabilities": capabilities,
            })
        return devices

    def state(self, appliance_id: str) -> list[dict[str, Any]]:
        """Current capability states (namespace, name, instance, value) as Alexa last read them."""
        data = self._request("POST", "/api/phoenix/state",
                             json={"stateRequests": [{"entityId": appliance_id, "entityType": "APPLIANCE"}]})
        errors = data.get("errors") or []
        states = data.get("deviceStates") or []
        if errors and not states:
            raise DeviceError(_error_message(errors[0]))
        result = []
        for device in states:
            for capability in device.get("capabilityStates") or []:
                result.append(json.loads(capability) if isinstance(capability, str) else capability)
        return result

    def control(self, appliance_id: str, parameters: dict[str, Any]) -> None:
        data = self._request("PUT", "/api/phoenix/state", json={"controlRequests": [
            {"entityId": appliance_id, "entityType": "APPLIANCE", "parameters": parameters}]})
        if any(r.get("code") == "SUCCESS" for r in data.get("controlResponses") or []):
            return
        errors = data.get("errors") or [{}]
        log.warning("Alexa refused %s: %s", parameters.get("action"), errors[0].get("code"))
        raise DeviceError(_error_message(errors[0]))

    def close(self) -> None:
        self._http.close()

    # --- internals ---

    def _request(self, method: str, path: str, **kwargs) -> dict[str, Any]:
        for attempt in range(2):
            with self._lock:
                if not self._signed_in:
                    self._sign_in()
            try:
                response = self._http.request(method, self._base + path, **kwargs)
            except httpx.TimeoutException as e:
                raise DeviceError("Alexa did not respond in time.") from e
            except httpx.HTTPError as e:
                raise DeviceError("No connection to Alexa. Check the internet.") from e
            # An expired session answers 401, or the website's HTML instead of JSON
            expired = response.status_code == 401 or "json" not in response.headers.get("content-type", "")
            if expired and attempt == 0:
                with self._lock:
                    self._signed_in = False
                continue
            break
        if response.status_code == 401:
            raise AlexaAuthError("Alexa refused the saved sign-in. Run 'uv run python -m mothlit setup'.")
        if response.status_code >= 400:
            raise DeviceError(f"Alexa refused the operation (HTTP {response.status_code}).")
        try:
            return response.json()
        except ValueError as e:
            raise DeviceError("Unexpected answer from Alexa.") from e

    def _sign_in(self) -> None:
        """Trades the refresh token for website cookies and gets the anti-CSRF token."""
        try:
            response = self._http.post(
                f"https://api.{self._marketplace}/ap/exchangetoken/cookies",
                headers={"x-amzn-identity-auth-domain": f"api.{self._marketplace}"},
                data={"app_name": "Amazon Alexa", "requested_token_type": "auth_cookies",
                      "domain": f"www.{self._marketplace}", "source_token_type": "refresh_token",
                      "source_token": self._refresh_token})
            cookies = response.json()["response"]["tokens"]["cookies"]
        except httpx.HTTPError as e:
            raise DeviceError("No connection to Amazon. Check the internet.") from e
        except (ValueError, KeyError, TypeError):
            raise AlexaAuthError("Amazon no longer accepts the saved sign-in. "
                                 "Run 'uv run python -m mothlit setup'.") from None
        self._http.cookies.clear()
        host = urlparse(self._base).hostname
        for entries in cookies.values():
            for cookie in entries:
                self._http.cookies.set(cookie["Name"], cookie["Value"].strip('"'), domain=host)
        try:
            self._http.get(self._base + "/api/language")
        except httpx.HTTPError as e:
            raise DeviceError("No connection to Alexa. Check the internet.") from e
        self._http.headers.update({
            "csrf": next((c.value for c in self._http.cookies.jar if c.name == "csrf"), ""),
            "Accept": "application/json; charset=utf-8",
            "Referer": f"{self._base}/spa/index.html",
            "Origin": self._base,
        })
        self._signed_in = True


def _error_message(error: dict[str, Any]) -> str:
    code = error.get("code")
    if code == "ENDPOINT_UNREACHABLE":
        return "Alexa cannot reach the air conditioner right now (is it connected to Wi-Fi?)."
    if code == "NoSuchValueError":
        return "The air conditioner does not accept this value through Alexa."
    return f"Alexa refused the command ({code or 'no details'})."


def _b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).decode().rstrip("=")
