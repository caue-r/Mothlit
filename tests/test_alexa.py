"""Air conditioner through Alexa: sign-in, session, state and commands (Amazon simulated)."""

import json
from urllib.parse import parse_qs, urlparse

import httpx
import pytest

from mothlit.devices import AlexaAirConditioner, DeviceError
from mothlit.devices.alexa import (
    AlexaAuthError,
    AlexaClient,
    extract_authorization_code,
    login_url,
    register,
)

AC_ID = "SKILL_abc==_ab75fb7a"

# Summary of the real answers of alexa.amazon.com.br for a Samsung AC linked through the SmartThings skill
CAPABILITIES = [
    {"interfaceName": "Alexa.PowerController"},
    {"interfaceName": "Alexa.ThermostatController"},
    {"interfaceName": "Alexa.ModeController", "instance": "AC.ACMode",
     "configuration": {"supportedModes": [{"value": "ACMode.cool"}, {"value": "ACMode.dry"}, {"value": "ACMode.wind"}]}},
    {"interfaceName": "Alexa.ModeController", "instance": "AC.FanMode",
     "configuration": {"supportedModes": [{"value": "FanMode.auto"}, {"value": "FanMode.low"},
                                          {"value": "FanMode.high"}]}},
]
ENDPOINTS = {"data": {"endpoints": {"items": [
    {"friendlyName": "Quarto", "displayCategories": {"primary": {"value": "LIGHT"}},
     "legacyAppliance": {"applianceId": "SKILL_lamp", "capabilities": []}},
    {"friendlyName": "Ar condicionado Bedroom", "displayCategories": {"primary": {"value": "AIR_CONDITIONER"}},
     "legacyAppliance": {"applianceId": AC_ID, "capabilities": CAPABILITIES}},
    {"friendlyName": "Ar Automático", "displayCategories": {"primary": {"value": "SCENE_TRIGGER"}},
     "legacyAppliance": {"applianceId": "SCENE_auto", "capabilities": [{"interfaceName": "Alexa.SceneController"}]}},
    {"friendlyName": "Boa noite", "displayCategories": {"primary": {"value": "SCENE_TRIGGER"}},
     "legacyAppliance": {"applianceId": "SCENE_night", "capabilities": [{"interfaceName": "Alexa.SceneController"}]}},
]}}}
STATES = [
    {"namespace": "Alexa.PowerController", "name": "powerState", "value": "ON"},
    {"namespace": "Alexa.ThermostatController", "name": "thermostatMode", "value": "COOL"},
    {"namespace": "Alexa.ThermostatController", "name": "targetSetpoint", "value": {"value": 24, "scale": "CELSIUS"}},
    {"namespace": "Alexa.TemperatureSensor", "name": "temperature", "value": {"value": 27, "scale": "CELSIUS"}},
    {"namespace": "Alexa.ModeController", "name": "mode", "instance": "AC.ACMode", "value": "ACMode.cool"},
    {"namespace": "Alexa.ModeController", "name": "mode", "instance": "AC.FanMode", "value": "FanMode.auto"},
]
COOKIES = {"response": {"tokens": {"cookies": {".amazon.com.br": [
    {"Name": "at-acbbr", "Value": "\"secret\""}, {"Name": "session-id", "Value": "123"}]}}}}


class Amazon:
    """MockTransport that plays Amazon: cookie exchange, /api/language (csrf), GraphQL and phoenix."""

    def __init__(self, control=None, expire_once=False):
        self.requests: list[httpx.Request] = []
        self.sign_ins = 0
        self.control = control or {"controlResponses": [{"code": "SUCCESS"}], "errors": []}
        self.expire_once = expire_once

    def __call__(self, req: httpx.Request):
        self.requests.append(req)
        path = req.url.path
        if path == "/ap/exchangetoken/cookies":
            self.sign_ins += 1
            assert parse_qs(req.content.decode())["source_token"] == ["Atnr|tok"]
            return httpx.Response(200, json=COOKIES)
        if path == "/api/language":
            return httpx.Response(200, json={}, headers={"set-cookie": "csrf=777; Domain=.amazon.com.br; Path=/"})
        assert req.headers.get("csrf") == "777"
        if self.expire_once:
            self.expire_once = False
            return httpx.Response(200, text="<html>sign in</html>", headers={"content-type": "text/html"})
        if path == "/nexus/v1/graphql":
            return httpx.Response(200, json=ENDPOINTS)
        if path == "/api/phoenix/state" and req.method == "POST":
            return httpx.Response(200, json={"deviceStates": [
                {"entity": {"entityId": AC_ID}, "capabilityStates": [json.dumps(s) for s in STATES]}], "errors": []})
        if path == "/api/phoenix/state" and req.method == "PUT":
            return httpx.Response(200, json=self.control)
        return httpx.Response(404)

    def bodies(self, method="PUT"):
        return [json.loads(r.content) for r in self.requests if r.method == method and r.url.path == "/api/phoenix/state"]


def ac(amazon: Amazon) -> AlexaAirConditioner:
    return AlexaAirConditioner(AlexaClient("Atnr|tok", transport=httpx.MockTransport(amazon)), AC_ID)


def test_reads_state_with_smartthings_names():
    s = ac(Amazon()).state()
    assert (s.on, s.target_temp, s.room_temp) == (True, 24.0, 27.0)
    assert (s.mode, s.modes) == ("cool", ["auto", "cool", "dry", "wind"])  # auto comes from the scene
    assert (s.fan, s.fans) == ("auto", ["auto", "low", "high"])
    assert s.target_range == (16.0, 30.0, 1.0)
    assert s.label == "Ar condicionado Bedroom"
    assert s.optional_modes == [] and s.oscillations == []
    assert s.capabilities == {"switch", "thermostatCoolingSetpoint", "temperatureMeasurement",
                              "airConditionerMode", "airConditionerFanMode"}


def test_signs_in_once_and_sends_csrf_and_cookies():
    amazon = Amazon()
    device = ac(amazon)
    device.state()
    device.turn_on()
    assert amazon.sign_ins == 1
    phoenix = [r for r in amazon.requests if r.url.path == "/api/phoenix/state"]
    assert all("at-acbbr=secret" in r.headers["cookie"] for r in phoenix)  # quotes stripped


def test_commands_build_the_control_parameters():
    amazon = Amazon()
    device = ac(amazon)
    device.turn_off()
    assert device.set_temperature(35) == 30  # clamped to the range
    device.set_mode("dry")
    device.set_fan("high")
    params = [b["controlRequests"][0]["parameters"] for b in amazon.bodies()]
    assert params == [
        {"action": "turnOff"},
        {"action": "setTargetTemperature", "targetTemperature.value": 30, "targetTemperature.scale": "celsius"},
        {"action": "setModeValue", "instance": "AC.ACMode", "mode": "ACMode.dry"},
        {"action": "setModeValue", "instance": "AC.FanMode", "mode": "FanMode.high"},
    ]
    assert all(b["controlRequests"][0]["entityId"] == AC_ID for b in amazon.bodies())


def test_auto_mode_activates_the_scene():
    amazon = Amazon()
    ac(amazon).set_mode("auto")
    [body] = amazon.bodies()
    assert body["controlRequests"][0]["entityId"] == "SCENE_auto"
    assert body["controlRequests"][0]["parameters"] == {"action": "sceneActivate"}


def test_without_a_scene_there_is_no_auto_mode(monkeypatch):
    items = ENDPOINTS["data"]["endpoints"]["items"]
    monkeypatch.setitem(ENDPOINTS["data"]["endpoints"], "items", [i for i in items if i["legacyAppliance"]["applianceId"] != "SCENE_auto"])
    amazon = Amazon()
    device = ac(amazon)
    assert device.state().modes == ["cool", "dry", "wind"]
    with pytest.raises(DeviceError, match="not available through Alexa"):
        device.set_mode("auto")
    assert amazon.bodies() == []


def test_values_alexa_does_not_offer_are_refused_locally():
    amazon = Amazon()
    device = ac(amazon)
    with pytest.raises(DeviceError, match="not available through Alexa"):
        device.set_mode("heat")
    with pytest.raises(DeviceError, match="Swing"):
        device.set_oscillation("all")
    with pytest.raises(DeviceError, match="Extra modes"):
        device.set_optional_mode("sleep")
    assert amazon.bodies() == []


def test_refused_command_raises_a_readable_error():
    amazon = Amazon(control={"controlResponses": [], "errors": [{"code": "ENDPOINT_UNREACHABLE"}]})
    with pytest.raises(DeviceError, match="cannot reach the air conditioner"):
        ac(amazon).turn_on()


def test_expired_session_signs_in_again():
    amazon = Amazon(expire_once=True)
    assert ac(amazon).state().on
    assert amazon.sign_ins == 2


def test_refresh_token_not_accepted():
    def handler(req):
        return httpx.Response(400, json={"response": {"error": {"code": "InvalidToken"}}})

    client = AlexaClient("Atnr|tok", transport=httpx.MockTransport(handler))
    with pytest.raises(AlexaAuthError, match="setup"):
        client.endpoints()


def test_login_url_uses_pkce_and_the_app_device():
    login = login_url()
    params = {k: v[0] for k, v in parse_qs(urlparse(login.url).query).items()}
    assert params["openid.return_to"] == "https://www.amazon.com/ap/maplanding"
    assert params["openid.oa2.code_challenge_method"] == "S256"
    assert params["openid.oa2.client_id"] == f"device:{login.device_id}"
    assert login.device_id.endswith("#A2IVLV5VM2W81".encode().hex())
    assert login_url().verifier != login.verifier


def test_extracts_the_code_from_the_maplanding_address():
    url = "https://www.amazon.com/ap/maplanding?openid.oa2.authorization_code=ANabc123&openid.mode=id_res"
    assert extract_authorization_code(url) == "ANabc123"
    assert extract_authorization_code("  ANxyz ") == "ANxyz"
    with pytest.raises(ValueError):
        extract_authorization_code("https://www.amazon.com/ap/signin?x=1")
    with pytest.raises(ValueError):
        extract_authorization_code("")


def test_register_trades_the_code_for_the_refresh_token():
    sent = {}

    def handler(req):
        sent.update(json.loads(req.content))
        assert req.url == "https://api.amazon.com/auth/register"
        return httpx.Response(200, json={"response": {"success": {"tokens": {"bearer": {
            "access_token": "Atna|x", "refresh_token": "Atnr|new"}}}}})

    login = login_url()
    assert register("ANcode", login, transport=httpx.MockTransport(handler)) == "Atnr|new"
    assert sent["auth_data"]["authorization_code"] == "ANcode"
    assert sent["auth_data"]["code_verifier"] == login.verifier
    assert sent["auth_data"]["client_id"] == login.device_id
    assert sent["registration_data"]["app_name"] == "Mothlit"


def test_register_refused():
    handler = lambda req: httpx.Response(400, json={"response": {"error": {"code": "InvalidValue"}}})  # noqa: E731
    with pytest.raises(DeviceError, match="refused the sign-in"):
        register("ANcode", login_url(), transport=httpx.MockTransport(handler))
