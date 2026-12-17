"""Samsung air conditioner adapters: via the SmartThings API or via Alexa."""

import re
import threading
import unicodedata
from dataclasses import dataclass, field

from .alexa import AlexaClient
from .base import DeviceError
from .smartthings import SmartThingsClient

CAP_SWITCH = "switch"
CAP_SETPOINT = "thermostatCoolingSetpoint"
CAP_MODE = "airConditionerMode"
CAP_FAN = "airConditionerFanMode"
CAP_TEMPERATURE = "temperatureMeasurement"
CAP_OSCILLATION = "fanOscillationMode"
CAP_OPTIONAL = "custom.airConditionerOptionalMode"  # Samsung: sleep, quiet, windFree...

DEFAULT_RANGE = (16.0, 30.0, 1.0)


@dataclass
class AcState:
    on: bool
    target_temp: float | None
    target_range: tuple[float, float, float]  # minimum, maximum, step
    room_temp: float | None
    mode: str | None
    modes: list[str] = field(default_factory=list)
    fan: str | None = None
    fans: list[str] = field(default_factory=list)
    capabilities: set[str] = field(default_factory=set)
    oscillation: str | None = None
    oscillations: list[str] = field(default_factory=list)
    optional_mode: str | None = None
    optional_modes: list[str] = field(default_factory=list)
    label: str = ""


class AirConditioner:
    name = "Air conditioner"

    def __init__(self, client: SmartThingsClient, device_id: str, component: str = "main"):
        self._client = client
        self._id = device_id
        self._component = component
        self._capabilities: set[str] | None = None
        self.label = ""
        self._range = DEFAULT_RANGE
        self._lock = threading.Lock()

    def capabilities(self) -> set[str]:
        """Capabilities declared by the device (read once via GET /devices/{id})."""
        if self._capabilities is None:
            data = self._client.device(self._id)
            self.label = data.get("label") or data.get("name") or ""
            for comp in data.get("components", []):
                if comp.get("id") == self._component:
                    self._capabilities = {c["id"] for c in comp.get("capabilities", [])}
                    break
            else:
                raise DeviceError("The air conditioner does not have the expected main component.")
        return self._capabilities

    # --- commands ---

    def turn_on(self) -> None:
        self._execute(CAP_SWITCH, "on")

    def turn_off(self) -> None:
        self._execute(CAP_SWITCH, "off")

    def set_temperature(self, value: float) -> float:
        minimum, maximum, _ = self._range
        value = max(minimum, min(maximum, value))
        # The API accepts a number; we send an integer when there is no fraction (e.g. 24, not 24.0).
        self._execute(CAP_SETPOINT, "setCoolingSetpoint", [int(value) if value == int(value) else value])
        return value

    def set_mode(self, mode: str) -> None:
        self._execute(CAP_MODE, "setAirConditionerMode", [mode])

    def set_fan(self, speed: str) -> None:
        self._execute(CAP_FAN, "setFanMode", [speed])

    def set_oscillation(self, mode: str) -> None:
        self._execute(CAP_OSCILLATION, "setFanOscillationMode", [mode])

    def set_optional_mode(self, mode: str) -> None:
        self._execute(CAP_OPTIONAL, "setAcOptionalMode", [mode])

    # --- reading ---

    def state(self) -> AcState:
        with self._lock:
            caps = set(self.capabilities())
            comp = self._client.status(self._id).get("components", {}).get(self._component, {})

        def value(cap, attribute):
            return ((comp.get(cap) or {}).get(attribute) or {}).get("value")

        # Some capabilities are declared but disabled on this model.
        caps -= set(value("custom.disabledCapabilities", "disabledCapabilities") or [])

        setpoint_range = value(CAP_SETPOINT, "coolingSetpointRange")
        if isinstance(setpoint_range, dict) and "minimum" in setpoint_range and "maximum" in setpoint_range:
            self._range = (float(setpoint_range["minimum"]), float(setpoint_range["maximum"]),
                           float(setpoint_range.get("step") or 1))

        # "available*" changes with the current mode (e.g. in auto the only fan speed is auto);
        # "supported*" is the device's full list.
        modes = value(CAP_MODE, "availableAcModes") or value(CAP_MODE, "supportedAcModes") or []
        fans = value(CAP_FAN, "availableAcFanModes") or value(CAP_FAN, "supportedAcFanModes") or []

        return AcState(
            on=value(CAP_SWITCH, "switch") == "on",
            target_temp=_number(value(CAP_SETPOINT, "coolingSetpoint")),
            target_range=self._range,
            room_temp=_number(value(CAP_TEMPERATURE, "temperature")),
            mode=value(CAP_MODE, "airConditionerMode"),
            modes=list(modes),
            fan=value(CAP_FAN, "fanMode"),
            fans=list(fans),
            capabilities=caps,
            oscillation=value(CAP_OSCILLATION, "fanOscillationMode"),
            oscillations=list(
                value(CAP_OSCILLATION, "availableFanOscillationModes")
                or value(CAP_OSCILLATION, "supportedFanOscillationModes")
                or []
            ),
            optional_mode=value(CAP_OPTIONAL, "acOptionalMode"),
            optional_modes=list(
                value(CAP_OPTIONAL, "availableAcOptionalMode") or value(CAP_OPTIONAL, "supportedAcOptionalMode") or []
            ),
            label=self.label,
        )

    # --- internals ---

    def _execute(self, capability: str, command: str, arguments: list | None = None) -> None:
        with self._lock:
            if capability not in self.capabilities():
                raise DeviceError(f"The air conditioner does not support '{capability}'.")
            self._client.execute(self._id, capability, command, arguments, self._component)


class AlexaAirConditioner:
    """The same air conditioner reached through Alexa's SmartThings integration.

    Alexa offers fewer controls than SmartThings: power, setpoint, mode (no auto) and fan speed.
    Its values ("ACMode.cool", "FanMode.auto") become the SmartThings names the UI knows ("cool", "auto").

    Auto mode comes back through a scene: a manual routine in the SmartThings app that turns the AC on in
    auto (e.g. "Ar auto") shows up in Alexa as a scene, and choosing "auto" activates it.
    """

    name = "Air conditioner"
    kind = "alexa"

    def __init__(self, client: AlexaClient, appliance_id: str):
        self._client = client
        self._id = appliance_id
        self.label = ""
        # instance of each Alexa.ModeController ("AC.ACMode") -> values without the prefix (["cool", ...])
        self._modes: dict[str, tuple[str, list[str]]] | None = None
        self._scenes: dict[str, str] = {}  # mode -> applianceId of the Alexa scene that sets it
        self._lock = threading.Lock()

    def capabilities(self) -> set[str]:
        """The SmartThings names of what Alexa offers, so both adapters describe themselves alike."""
        capabilities = {CAP_SWITCH, CAP_SETPOINT, CAP_TEMPERATURE}
        controllers = self._mode_controllers()
        if "mode" in controllers:
            capabilities.add(CAP_MODE)
        if "fan" in controllers:
            capabilities.add(CAP_FAN)
        return capabilities

    # --- commands ---

    def turn_on(self) -> None:
        self._client.control(self._id, {"action": "turnOn"})

    def turn_off(self) -> None:
        self._client.control(self._id, {"action": "turnOff"})

    def set_temperature(self, value: float) -> float:
        minimum, maximum, _ = DEFAULT_RANGE
        value = max(minimum, min(maximum, value))
        self._client.control(self._id, {"action": "setTargetTemperature",
                                        "targetTemperature.value": int(value) if value == int(value) else value,
                                        "targetTemperature.scale": "celsius"})
        return value

    def set_mode(self, mode: str) -> None:
        self._mode_controllers()
        if mode in self._scenes:
            self._client.control(self._scenes[mode], {"action": "sceneActivate"})
        else:
            self._set_mode_value("mode", mode)

    def set_fan(self, speed: str) -> None:
        self._set_mode_value("fan", speed)

    def set_oscillation(self, mode: str) -> None:
        raise DeviceError("Swing is not available through Alexa.")

    def set_optional_mode(self, mode: str) -> None:
        raise DeviceError("Extra modes are not available through Alexa.")

    # --- reading ---

    def state(self) -> AcState:
        controllers = self._mode_controllers()
        values: dict[tuple[str, str | None], object] = {}
        for s in self._client.state(self._id):
            values[(s.get("name"), s.get("instance"))] = s.get("value")

        def mode_of(kind):
            instance, options = controllers.get(kind, (None, []))
            return _without_prefix(values.get(("mode", instance))), options

        mode, modes = mode_of("mode")
        modes = [m for m in self._scenes if m not in modes] + modes
        fan, fans = mode_of("fan")
        return AcState(
            on=values.get(("powerState", None)) == "ON",
            target_temp=_celsius(values.get(("targetSetpoint", None))),
            target_range=DEFAULT_RANGE,
            room_temp=_celsius(values.get(("temperature", None))),
            mode=mode,
            modes=modes,
            fan=fan,
            fans=fans,
            capabilities=self.capabilities(),
            label=self.label,
        )

    # --- internals ---

    def _mode_controllers(self) -> dict[str, tuple[str, list[str]]]:
        """Reads once which modes and fan speeds Alexa offers for this device."""
        with self._lock:
            if self._modes is None:
                endpoints = self._client.endpoints()
                device = next((d for d in endpoints if d["appliance_id"] == self._id), None)
                if device is None:
                    raise DeviceError("Alexa no longer lists this air conditioner. Run setup again.")
                self.label = device["name"]
                self._modes = {}
                for cap in device["capabilities"]:
                    if cap.get("interfaceName") != "Alexa.ModeController":
                        continue
                    supported = [m.get("value", "") for m in (cap.get("configuration") or {}).get("supportedModes") or []]
                    kind = {"ACMode": "mode", "FanMode": "fan"}.get(supported[0].split(".")[0] if supported else "")
                    if kind:
                        self._modes[kind] = (cap.get("instance"), [_without_prefix(v) for v in supported])
                self._scenes = _mode_scenes(endpoints)
            return self._modes

    def _set_mode_value(self, kind: str, value: str) -> None:
        instance, options = self._mode_controllers().get(kind, (None, []))
        if value not in options:
            raise DeviceError(f"'{value}' is not available through Alexa.")
        prefix = instance.split(".")[-1]  # "AC.ACMode" -> "ACMode"
        self._client.control(self._id, {"action": "setModeValue", "instance": instance, "mode": f"{prefix}.{value}"})


# Words in a scene name that say which mode it sets ("Ar auto", "Ar-condicionado automático")
SCENE_MODE_WORDS = {"auto": ("auto", "automatico")}


def _mode_scenes(endpoints: list[dict]) -> dict[str, str]:
    scenes = {}
    for d in endpoints:
        if d["category"] != "SCENE_TRIGGER" or not d["appliance_id"]:
            continue
        words = set(re.split(r"[^a-z0-9]+", _plain(d["name"])))
        for mode, keywords in SCENE_MODE_WORDS.items():
            if mode not in scenes and words & set(keywords):
                scenes[mode] = d["appliance_id"]
    return scenes


def _plain(text: str) -> str:
    """ "Automático" -> "automatico" """
    return unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode().lower()


def _without_prefix(value) -> str | None:
    """ "ACMode.cool" -> "cool" """
    return value.split(".", 1)[-1] if isinstance(value, str) else None


def _celsius(value) -> float | None:
    """Alexa sends temperatures as {"value": 24, "scale": "CELSIUS"}."""
    if isinstance(value, dict) and isinstance(value.get("value"), (int, float)):
        number = float(value["value"])
        return (number - 32) * 5 / 9 if value.get("scale") == "FAHRENHEIT" else number
    return None


def _number(value) -> float | None:
    return float(value) if isinstance(value, (int, float)) else None
