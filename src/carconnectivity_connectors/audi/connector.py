"""Module implements the connector to interact with the Audi API."""

from __future__ import annotations

import functools
import json
import logging
import netrc
import os
import re
import subprocess
import threading
import time
import traceback
from datetime import datetime, timedelta, timezone
from typing import TYPE_CHECKING

import requests
from carconnectivity.attributes import (
    BooleanAttribute,
    CurrentAttribute,
    DurationAttribute,
    EnumAttribute,
    GenericAttribute,
    LevelAttribute,
    StringAttribute,
    TemperatureAttribute,
)
from carconnectivity.battery import Battery
from carconnectivity.charging import Charging
from carconnectivity.charging_connector import ChargingConnector
from carconnectivity.climatization import Climatization
from carconnectivity.command_impl import (
    ChargingStartStopCommand,
    ClimatizationStartStopCommand,
    HonkAndFlashCommand,
    LockUnlockCommand,
    WakeSleepCommand,
    WindowHeatingStartStopCommand,
)
from carconnectivity.commands import Commands
from carconnectivity.doors import Doors
from carconnectivity.drive import CombustionDrive, DieselDrive, ElectricDrive, GenericDrive
from carconnectivity.enums import ConnectionState
from carconnectivity.errors import (
    APICompatibilityError,
    APIError,
    AuthenticationError,
    CommandError,
    RetrievalError,
    SetterError,
    TemporaryAuthenticationError,
    TooManyRequestsError,
)
from carconnectivity.garage import Garage
from carconnectivity.lights import Lights
from carconnectivity.objects import GenericObject
from carconnectivity.position import Position
from carconnectivity.units import Length, Power, Speed, Temperature
from carconnectivity.util import config_remove_credentials, log_extra_keys, robust_time_parse
from carconnectivity.vehicle import GenericVehicle
from carconnectivity.window_heating import WindowHeatings
from carconnectivity.windows import Windows
from carconnectivity_connectors.base.connector import BaseConnector

# OAuth2 error imports for better error handling
from oauthlib.oauth2.rfc6749.errors import MissingCodeError, MissingTokenError, TokenExpiredError
from urllib3.exceptions import HTTPError as Urllib3HTTPError

from carconnectivity_connectors.audi._version import __version__
from carconnectivity_connectors.audi.auth.session_manager import Service, SessionManager, SessionUser
from carconnectivity_connectors.audi.auth.token_provider import (
    AudiTokenProvider,
    SessionTokenProvider,
    seed_auth0_refresh_token,
    seed_auth0_refresh_token_from_file,
    seed_refresh_token,
    seed_refresh_token_from_file,
)
from carconnectivity_connectors.audi.auth.we_connect_session_audi import WeConnectSession
from carconnectivity_connectors.audi.capability import Capability
from carconnectivity_connectors.audi.charging import AudiCharging, mapping_audi_charging_state
from carconnectivity_connectors.audi.climatization import AudiClimatization
from carconnectivity_connectors.audi import measured_timestamps
from carconnectivity_connectors.audi.command_impl import SpinCommand, UpdateCommand
from carconnectivity_connectors.audi.error_description import describe_endpoint, describe_http_error, describe_update_error
from carconnectivity_connectors.audi.vehicle import (
    AudiCombustionVehicle,
    AudiElectricVehicle,
    AudiHybridVehicle,
    AudiVehicle,
    GarageRawAPI,
)

SUPPORT_IMAGES = False
try:
    import base64
    import io

    from PIL import Image

    SUPPORT_IMAGES = True
    from carconnectivity.attributes import ImageAttribute
except ImportError:
    # PIL is optional - continue without image support if not available
    pass

if TYPE_CHECKING:
    from typing import Any, Callable, Dict, List, Optional, Union

    from carconnectivity.carconnectivity import CarConnectivity

UPDATE_COMMAND_COOLDOWN = 60  # seconds; minimum spacing between manually triggered updates
# Seconds after a successful remote command at which to refresh. The car usually
# uploads its new state 15-40s after a command (wake on 2026-11-30: captured after
# ~15s, not yet on the backend after ~19s); later checks cover slow cars. The schedule
# stops once the car sent data captured after the command AND the backend lists no
# command request as still running (climatisation start: the car first uploads
# settings/battery while the start request is "in_progress", the new state follows).
# The 180-300s steps only run while a command is still in progress (e.g. a slow unlock),
# because the schedule ends as soon as the command has settled.
COMMAND_REFRESH_DELAYS = (20, 40, 60, 90, 120, 180, 240, 300)
# command_in_progress is cleared at the latest this long after the command when the
# backend never listed it as running and the car never reported back.
COMMAND_PROGRESS_TIMEOUT = 150


# Readable reasons for failed command requests ("status" of selectivestatus "requests").
COMMAND_FAILURE_REASONS = {
    "fail_connection_problem": "no connection to the car",
    "fail_ignition_on": "ignition is on",
    "fail_battery_low": "battery too low",
    "fail_charge_plug_not_connected": "charging plug not connected",
}


def describe_failed_request(request: Dict[str, Any], at: datetime) -> str:
    """e.g. '01.12. 00:01 unlock failed: no connection to the car'."""
    status = str(request.get("status", "fail"))
    reason = COMMAND_FAILURE_REASONS.get(status)
    if reason is None:
        reason = status.removeprefix("fail_").replace("_", " ") or "unknown reason"
    operation = request.get("operation") or "command"
    return f"{at.astimezone().strftime('%d.%m. %H:%M')} {operation} failed: {reason}"


def _has_pending_requests(data: Any) -> bool:
    """True if a selectivestatus response lists a command request that has not finished."""
    if isinstance(data, dict):
        requests_list = data.get("requests")
        if isinstance(requests_list, list):
            for request in requests_list:
                status = request.get("status") if isinstance(request, dict) else None
                if not isinstance(status, str) or not (status == "successful" or status.startswith("fail")):
                    return True
        return any(_has_pending_requests(value) for value in data.values())
    if isinstance(data, list):
        return any(_has_pending_requests(value) for value in data)
    return False
LOG: logging.Logger = logging.getLogger("carconnectivity.connectors.audi")
LOG_API: logging.Logger = logging.getLogger("carconnectivity.connectors.audi-api-debug")
LOG_RAW_API: logging.Logger = logging.getLogger("carconnectivity.connectors.audi.rawapi")

measured_timestamps.install()


def _disable_drives_unless_range_job_failed(vehicle: GenericVehicle, data: Dict[str, Any]) -> None:
    """
    Disable the drives only when the vehicle genuinely reports no range data.

    selectivestatus answers a job the backend could not serve (e.g. a 504 from upstream)
    with an ``error`` object instead of a ``value``. That is a transient outage, not a
    vehicle without range data: disabling the drives would publish empty range/level
    values (openHAB shows NULL) until the next successful poll. Keep the previous values
    instead, as ``_log_status_job_errors`` promises.
    """
    fuel_status = data.get("fuelStatus")
    if isinstance(fuel_status, dict):
        range_status = fuel_status.get("rangeStatus")
        if isinstance(fuel_status.get("error"), dict) or (
            isinstance(range_status, dict) and isinstance(range_status.get("error"), dict)
        ):
            return
    vehicle.drives.enabled = False


def parse_timer_update(update: Any) -> List[Dict[str, Any]]:
    """A timer update (JSON text, object or list) as a non-empty list of timer objects."""
    try:
        parsed = json.loads(update) if isinstance(update, str) else update
    except ValueError as err:
        raise SetterError(f"Timer update is not valid JSON: {err}") from err
    updates = [parsed] if isinstance(parsed, dict) else parsed
    if not isinstance(updates, list) or not updates or not all(isinstance(t, dict) for t in updates):
        raise SetterError("Timer update must be a JSON object or a non-empty list of objects")
    return updates


def merge_timer_update(current_json: Optional[str], update: Any) -> List[Dict[str, Any]]:
    """
    Merge a timer update into the car's current timer list (both JSON).

    ``update`` is one timer object or a list of them; each must carry the ``id`` of an existing timer and
    replaces that timer as a whole. Timers not named are sent back exactly as the car reported them.
    """
    if current_json is None:
        raise SetterError("Current timers unknown, wait for the next update")
    current = json.loads(current_json)
    updates = parse_timer_update(update)
    known_ids = {t.get("id") for t in current}
    by_id: Dict[Any, Dict[str, Any]] = {}
    for timer in updates:
        if timer.get("id") not in known_ids:
            raise SetterError(f"Unknown timer id {timer.get('id')!r}, known: {sorted(known_ids)}")
        if not isinstance(timer.get("enabled"), bool):
            raise SetterError(f"Timer {timer['id']}: 'enabled' must be true or false")
        if ("recurringTimer" in timer) == ("singleTimer" in timer):
            raise SetterError(f"Timer {timer['id']}: needs exactly one of recurringTimer or singleTimer")
        by_id[timer["id"]] = timer
    return [by_id.get(t.get("id"), t) for t in current]


def timers_applied(current_json: Optional[str], requested: Dict[Any, Dict[str, Any]]) -> bool:
    """
    True once the car reports every requested timer with the requested switch, time and days.

    Only what a user sets is compared (the car adds or rewrites derived fields such as ``targetTime``).
    """
    if current_json is None:
        return False
    current = {timer.get("id"): timer for timer in json.loads(current_json)}
    for timer_id, wanted in requested.items():
        have = current.get(timer_id)
        if have is None or have.get("enabled") != wanted.get("enabled"):
            return False
        for kind, keys in (("recurringTimer", ("startTime", "recurringOn")), ("singleTimer", ("startDateTime",))):
            if kind in wanted:
                for key in keys:
                    if key in wanted[kind] and (have.get(kind) or {}).get(key) != wanted[kind][key]:
                        return False
    return True


def _refresh_afterwards(prefix: str = ""):
    """Decorate a command hook: a successful command shows progress and schedules refreshes.

    ``prefix`` names the command group for ``command_in_progress`` ("climatisation start");
    hooks for setting changes pass a full label that has no "{command}" part.
    """

    def decorator(handler):
        @functools.wraps(handler)
        def wrapper(self, *args, **kwargs):
            result = handler(self, *args, **kwargs)
            arguments = args[1] if len(args) > 1 else None
            command = arguments.get("command") if isinstance(arguments, dict) else None
            label = f"{prefix} {command}".strip() if command is not None else (prefix or "command")
            self._command_started(label)  # pylint: disable=protected-access
            return result

        return wrapper

    return decorator


def _pending_operations(data: Any) -> List[str]:
    """Labels of running command requests, e.g. ['unlock'] or ['climatisation start']."""
    labels: List[str] = []
    if not isinstance(data, dict):
        return labels
    for domain, content in data.items():
        if not _has_pending_requests(content):
            continue
        for request in _requests_in(content):
            status = request.get("status")
            if isinstance(status, str) and (status == "successful" or status.startswith("fail")):
                continue
            operation = str(request.get("operation") or "command")
            labels.append(operation if domain == "access" else f"{domain} {operation}")
    return labels


def _requests_in(data: Any) -> List[Dict[str, Any]]:
    found: List[Dict[str, Any]] = []
    if isinstance(data, dict):
        requests_list = data.get("requests")
        if isinstance(requests_list, list):
            found.extend(r for r in requests_list if isinstance(r, dict))
        for value in data.values():
            found.extend(_requests_in(value))
    elif isinstance(data, list):
        for value in data:
            found.extend(_requests_in(value))
    return found

# API Enhancement Notes:
# - Added support for 'ready' value in ExternalPower enum (mapped to AVAILABLE)
# - Added handling for 'chargeMode' field in charging status
# - Added handling for 'ledColor' field in plug status
# - Updated log_extra_keys calls to include new API fields


def safe_get_timestamp(
    data_dict: Dict, field_name: str = "carCapturedTimestamp", default_timestamp: Optional[datetime] = None
) -> Optional[datetime]:
    """
    Safely extract timestamp from data dict, with fallback options.

    Args:
        data_dict: Dictionary containing the timestamp field
        field_name: Name of the timestamp field to extract
        default_timestamp: Default timestamp to use if missing

    Returns:
        Parsed datetime or default_timestamp if missing
    """
    if field_name not in data_dict or data_dict[field_name] is None:
        if default_timestamp is not None:
            LOG.debug("Missing %s, using default timestamp", field_name)
            return default_timestamp
        else:
            LOG.warning("Missing %s and no default provided, using current time", field_name)
            return datetime.now(timezone.utc)

    try:
        return robust_time_parse(data_dict[field_name])
    except Exception as e:
        LOG.warning("Failed to parse %s: %s, using current time", field_name, e)
        return datetime.now(timezone.utc)


# pylint: disable=too-many-lines
class Connector(BaseConnector):
    """
    Connector class for Audi API connectivity.
    Args:
        car_connectivity (CarConnectivity): An instance of CarConnectivity.
        config (Dict): Configuration dictionary containing connection details.
    Attributes:
        max_age (Optional[int]): Maximum age for cached data in seconds.
    """

    def __init__(
        self, connector_id: str, car_connectivity: CarConnectivity, config: Dict, initialization: Optional[Dict] = None
    ) -> None:
        BaseConnector.__init__(
            self,
            connector_id=connector_id,
            car_connectivity=car_connectivity,
            config=config,
            log=LOG,
            api_log=LOG_API,
            initialization=initialization,
        )

        self._background_thread: Optional[threading.Thread] = None
        self._stop_event = threading.Event()
        self._wakeup_event = threading.Event()
        # Start of the current update cycle (naive UTC, like the cache dates). Cached
        # responses are only reused within one cycle; see _fetch_data.
        self._cycle_started: Optional[datetime] = None
        self._command_refresh_timer: Optional[threading.Timer] = None
        self._command_sent_at: Optional[datetime] = None
        # Optional extra "the car has applied it" check of the latest command. Only commands whose effect the
        # backend does not list as a running request register one (climate timers); all others leave it None.
        self._command_settled_check: Optional[Callable[[], bool]] = None
        self._command_refresh_lock = threading.Lock()
        self._last_cycle: float = 0.0

        self.connection_state: EnumAttribute = EnumAttribute(
            name="connection_state",
            parent=self,
            value_type=ConnectionState,
            value=ConnectionState.DISCONNECTED,
            tags={"connector_custom"},
            initialization=self.get_initialization("connection_state"),
        )
        # Human-readable reason for the most recent ERROR state; set before connection_state flips to
        # ERROR so consumers reacting to that change already see it. Kept after recovery as a record.
        self.last_error: StringAttribute = StringAttribute(
            name="last_error",
            parent=self,
            value=None,
            tags={"connector_custom"},
            initialization=self.get_initialization("last_error"),
        )
        # Readable result of the most recent failed remote command (lock/unlock, climatisation,
        # charging, ...), e.g. "01.12. 00:01 unlock failed: no connection to the car". Separate from
        # last_error, which explains connection ERROR states.
        self.last_command_error: StringAttribute = StringAttribute(
            name="last_command_error",
            parent=self,
            value=None,
            tags={"connector_custom"},
            initialization=self.get_initialization("last_command_error"),
        )
        # Command currently running at the backend (e.g. "unlock"), None when idle; lets a
        # dashboard show a progress indicator like the app does.
        self.command_in_progress: StringAttribute = StringAttribute(
            name="command_in_progress",
            parent=self,
            value=None,
            tags={"connector_custom"},
        )
        self._command_progress_since: Optional[float] = None
        # requestIds of failed commands already reported; None until the first status fetch,
        # which only records them (the backend keeps listing old failures for a while).
        self._reported_failed_requests: Optional[set] = None
        self.interval: DurationAttribute = DurationAttribute(
            name="interval", parent=self, tags={"connector_custom"}, initialization=self.get_initialization("interval")
        )
        self.interval.minimum = timedelta(seconds=180)
        self.interval._is_changeable = True  # pylint: disable=protected-access

        # self.commands is created by BaseConnector; a second Commands(parent=self) would shadow it for path lookups (MQTT writes)

        # Add global rawAPI endpoints
        self.rawAPI: GenericObject = GenericObject(
            object_id="rawAPI", parent=self, initialization=self.get_initialization("rawAPI")
        )
        self.rawAPI.vehicles = GenericAttribute(
            "vehicles",
            self.rawAPI,
            value=None,
            tags={"connector_custom", "rawapi"},
            initialization=self.get_initialization("rawAPI.vehicles"),
        )
        self.rawAPI.capabilities = GenericAttribute(
            "capabilities",
            self.rawAPI,
            value=None,
            tags={"connector_custom", "rawapi"},
            initialization=self.get_initialization("rawAPI.capabilities"),
        )

        LOG.info("Loading audi connector with config %s", config_remove_credentials(config))

        if "spin" in config and config["spin"] is not None:
            self.active_config["spin"] = config["spin"]
        else:
            self.active_config["spin"] = None

        # Architecture A: an optional refresh_token minted on-device by the genuine myAudi
        # app (which satisfies Google Play Integrity). CARIAD gates only the cold-start
        # token exchange behind attestation; with a refresh_token the connector refreshes
        # itself and drives every API call off-device. Env var provided so the secret need
        # not sit in the config file. It is seeded only when no token is already stored.
        self.active_config["refresh_token"] = config.get("refresh_token") or os.environ.get("AUDI_REFRESH_TOKEN")
        # A file to read the refresh token from (the easy re-provision path: drop a new
        # token into this file and restart). Takes precedence so a freshly provided file
        # replaces a dead stored token; see seed_refresh_token_from_file.
        self.active_config["refresh_token_file"] = config.get("refresh_token_file") or os.environ.get(
            "AUDI_REFRESH_TOKEN_FILE"
        )

        # Auth0 flow (the supported off-device path since 2026-10, when CARIAD began
        # enforcing Play Integrity attestation on the IDK refresh grant too). The myAudi
        # app's Auth0 login (group.identity.vwgroup.io) is un-attested and its tokens are
        # accepted by the CARIAD vehicle API directly. Obtain the refresh token once with
        # tools/audi_auth0_login.py. These keys take precedence over the IDK refresh_token
        # keys above and mark the session so refresh() routes to the Auth0 endpoint.
        self.active_config["auth0_refresh_token"] = config.get("auth0_refresh_token") or os.environ.get(
            "AUDI_AUTH0_REFRESH_TOKEN"
        )
        self.active_config["auth0_refresh_token_file"] = config.get("auth0_refresh_token_file") or os.environ.get(
            "AUDI_AUTH0_REFRESH_TOKEN_FILE"
        )

        self.active_config["username"] = None
        self.active_config["password"] = None
        if "username" in config and "password" in config:
            self.active_config["username"] = config["username"]
            self.active_config["password"] = config["password"]
        else:
            if "netrc" in config:
                self.active_config["netrc"] = config["netrc"]
            else:
                self.active_config["netrc"] = os.path.join(os.path.expanduser("~"), ".netrc")
            try:
                secrets = netrc.netrc(file=self.active_config["netrc"])
                secret: tuple[str, str, str] | None = secrets.authenticators("audi")
                if secret is None:
                    raise AuthenticationError(
                        f'Authentication using {self.active_config["netrc"]} failed: audi not found in netrc'
                    )
                self.active_config["username"], account, self.active_config["password"] = secret

                if self.active_config["spin"] is None and account is not None:
                    try:
                        self.active_config["spin"] = account
                    except ValueError as err:
                        LOG.error("Could not parse spin from netrc: %s", err)
            except netrc.NetrcParseError as err:
                LOG.error("Authentification using %s failed: %s", self.active_config["netrc"], err)
                raise AuthenticationError(f'Authentication using {self.active_config["netrc"]} failed: {err}') from err
            except TypeError as err:
                if "username" not in config:
                    raise AuthenticationError(
                        f'"audi" entry was not found in {self.active_config["netrc"]} netrc-file.'
                        " Create it or provide username and password in config"
                    ) from err
            except FileNotFoundError as err:
                raise AuthenticationError(
                    f'{self.active_config["netrc"]} netrc-file was not found. Create it '
                    f"or provide username and password in config"
                ) from err

        self.active_config["interval"] = 300
        if "interval" in config:
            self.active_config["interval"] = config["interval"]
            if self.active_config["interval"] < 180:
                raise ValueError("Intervall must be at least 180 seconds")
        self.active_config["max_age"] = self.active_config["interval"] - 1
        if "max_age" in config:
            self.active_config["max_age"] = config["max_age"]
        self.interval._set_value(timedelta(seconds=self.active_config["interval"]))  # pylint: disable=protected-access
        self.active_config["online_timeout"] = self.active_config["interval"] + 60
        if "online_timeout" in config:
            self.active_config["online_timeout"] = config["online_timeout"]
        self.online_timeout: timedelta = timedelta(seconds=self.active_config["online_timeout"])

        if self.active_config["username"] is None or self.active_config["password"] is None:
            raise AuthenticationError("Username or password not provided")

        self._manager: SessionManager = SessionManager(
            tokenstore=car_connectivity.get_tokenstore(), cache=car_connectivity.get_cache()
        )
        session: requests.Session = self._manager.get_session(
            Service.WE_CONNECT, SessionUser(username=self.active_config["username"], password=self.active_config["password"])
        )
        if not isinstance(session, WeConnectSession):
            raise AuthenticationError("Could not create session")
        self.session: WeConnectSession = session
        self.session.retries = 3
        self.session.timeout = 180

        # Log session creation without exposing sensitive information
        username_masked = "***" if self.active_config.get("username") else None
        spin_masked = "***" if self.active_config.get("spin") else None
        LOG.debug(
            "Audi connector session created: username=%s spin=%s timeout=%s",
            username_masked,
            spin_masked,
            self.session.timeout,
        )
        LOG_API.debug("Audi API debug logger initialized")

        # Seed an externally obtained refresh token (Architecture A) before the first
        # refresh, so a fresh install can mint an access token without the dead cold-start
        # flow. Never overwrites a token already restored from the token store.
        # Auth0 tokens take precedence: they drive the un-attested refresh that works
        # off-device, and seeding them marks the session's strategy so refresh() routes
        # to the Auth0 endpoint. An install configured for Auth0 should not also fall
        # back to the dead IDK refresh token, so the IDK seeding is skipped when an Auth0
        # source is configured.
        auth0_configured = bool(
            self.active_config.get("auth0_refresh_token_file") or self.active_config.get("auth0_refresh_token")
        )
        if self.active_config.get("auth0_refresh_token_file"):
            seed_auth0_refresh_token_from_file(self.session, self.active_config["auth0_refresh_token_file"])
        if self.active_config.get("auth0_refresh_token"):
            if seed_auth0_refresh_token(self.session, self.active_config["auth0_refresh_token"]):
                LOG.info("Using the configured Audi Auth0 refresh token for authentication")

        if not auth0_configured:
            if self.active_config.get("refresh_token_file"):
                seed_refresh_token_from_file(self.session, self.active_config["refresh_token_file"])
            if self.active_config.get("refresh_token"):
                if seed_refresh_token(self.session, self.active_config["refresh_token"]):
                    LOG.info("Using the configured Audi refresh token for authentication")

        self._token_provider: AudiTokenProvider = SessionTokenProvider(self.session)

        # Refresh tokens - handle missing refresh token gracefully (Audi-specific)
        try:
            self.session.refresh()
        except Exception as e:
            LOG.warning("Initial token refresh failed, continuing: %s", e)
            # Continue without failing - the session should still work for new requests

        self._elapsed: List[timedelta] = []

    def startup(self) -> None:
        self._background_thread = threading.Thread(target=self._background_loop, daemon=False)
        self._background_thread.name = "carconnectivity.connectors.audi-background"
        self._background_thread.start()
        self.healthy._set_value(value=True)  # pylint: disable=protected-access

    def _background_loop(self) -> None:
        self._stop_event.clear()
        fetch: bool = True
        self.connection_state._set_value(value=ConnectionState.CONNECTING)  # pylint: disable=protected-access
        while not self._stop_event.is_set():
            interval = 300
            self._last_cycle = time.monotonic()
            self._cycle_started = datetime.utcnow()
            try:
                try:
                    if fetch:
                        self.fetch_all()
                        fetch = False
                    else:
                        self.update_vehicles()
                    self.last_update._set_value(value=datetime.now(tz=timezone.utc))  # pylint: disable=protected-access
                    if self.interval.value is not None:
                        interval: float = self.interval.value.total_seconds()
                except Exception as update_err:
                    if self.interval.value is not None:
                        interval: float = self.interval.value.total_seconds()
                    self.last_error._set_value(  # pylint: disable=protected-access
                        value=describe_update_error(update_err, interval)
                    )
                    self.connection_state._set_value(value=ConnectionState.ERROR)  # pylint: disable=protected-access
                    raise
            except TooManyRequestsError as err:
                LOG.error(
                    "Retrieval error during update. Too many requests from your account (%s). Will try again after 15 minutes",
                    str(err),
                )
                self.connection_state._set_value(value=ConnectionState.ERROR)  # pylint: disable=protected-access
                self._stop_event.wait(900)  # rate-limit backoff: manual update triggers must not shorten it
            except RetrievalError as err:
                LOG.error(
                    "Retrieval error during update (%s). Will try again after configured interval of %ss", str(err), interval
                )
                self.connection_state._set_value(value=ConnectionState.ERROR)  # pylint: disable=protected-access
                self._sleep(interval)
            except APICompatibilityError as err:
                LOG.error(
                    "API compatability error during update (%s). Will try again after configured interval of %ss",
                    str(err),
                    interval,
                )
                self.connection_state._set_value(value=ConnectionState.ERROR)  # pylint: disable=protected-access
                self._sleep(interval)
            except TemporaryAuthenticationError as err:
                LOG.error(
                    "Temporary authentification error during update (%s). Will try again after configured interval of %ss",
                    str(err),
                    interval,
                )
                self.connection_state._set_value(value=ConnectionState.ERROR)  # pylint: disable=protected-access
                self._sleep(interval)
            except (MissingTokenError, MissingCodeError, TokenExpiredError) as err:
                LOG.error(
                    "OAuth authentication error during update (%s). This usually happens in "
                    "headless environments when tokens expire. Will try again after configured "
                    "interval of %ss",
                    str(err),
                    interval,
                )
                self.connection_state._set_value(value=ConnectionState.ERROR)  # pylint: disable=protected-access
                # Persist current state to try to save any valid tokens
                try:
                    self.persist()
                except Exception as persist_err:
                    LOG.warning("Failed to persist tokens after OAuth error: %s", str(persist_err))
                self._sleep(interval)
            except (requests.RequestException, Urllib3HTTPError, OSError) as err:
                # Safety net: a network problem no inner handler translated is never a
                # reason to stop the connector for good.
                LOG.error(
                    "Network error during update (%s: %s). Will try again after configured interval of %ss",
                    type(err).__name__,
                    str(err),
                    interval,
                )
                self.connection_state._set_value(value=ConnectionState.ERROR)  # pylint: disable=protected-access
                self._sleep(interval)
            except Exception as err:
                LOG.critical("Critical error during update: %s", traceback.format_exc())
                self.healthy._set_value(value=False)  # pylint: disable=protected-access
                self.connection_state._set_value(value=ConnectionState.ERROR)  # pylint: disable=protected-access
                raise err
            else:
                self.connection_state._set_value(value=ConnectionState.CONNECTED)  # pylint: disable=protected-access
                # Persist tokens after successful update to ensure they're saved
                try:
                    self.persist()
                except Exception as persist_err:
                    LOG.warning("Failed to persist tokens after successful update: %s", str(persist_err))
                self._sleep(interval)
        # When leaving the loop, set the connection state to disconnected
        self.connection_state._set_value(value=ConnectionState.DISCONNECTED)  # pylint: disable=protected-access

    def _sleep(self, seconds: float) -> None:
        """Sleep until the next cycle; returns early on a manual update trigger or shutdown."""
        self._wakeup_event.wait(seconds)
        self._wakeup_event.clear()

    def __on_update(
        self, update_command: UpdateCommand, command_arguments: Union[str, Dict[str, Any]]
    ) -> Union[str, Dict[str, Any]]:
        del update_command
        if not isinstance(command_arguments, dict) or "command" not in command_arguments:
            raise CommandError("Command argument missing")
        if time.monotonic() - self._last_cycle < UPDATE_COMMAND_COOLDOWN:
            LOG.info("Ignoring update command, last update was less than %ss ago", UPDATE_COMMAND_COOLDOWN)
            return command_arguments
        LOG.info("Update command received, refreshing now")
        self._wakeup_event.set()
        return command_arguments

    def _report_failed_commands(self, vin: str, data: Dict[str, Any]) -> bool:
        """Report finished command requests once per requestId.

        A failure is published to last_command_error; a success clears it, so the
        dashboard shows "No error" again once the car accepts commands. Requests already
        listed at startup are only recorded. Returns True if a new failure was reported.
        """
        finished = [
            r
            for r in _requests_in(data)
            if isinstance(r.get("status"), str) and (r["status"] == "successful" or r["status"].startswith("fail"))
        ]
        if self._reported_failed_requests is None:
            self._reported_failed_requests = {r.get("requestId") for r in finished}
            return False
        reported = False
        for request in finished:
            request_id = request.get("requestId")
            if request_id in self._reported_failed_requests:
                continue
            self._reported_failed_requests.add(request_id)
            if request["status"] == "successful":
                LOG.info("Command %s for %s succeeded", request.get("operation", "command"), vin)
                if not reported:
                    self._clear_command_error()
                continue
            message = describe_failed_request(request, datetime.now(tz=timezone.utc))
            LOG.warning("Command for %s failed: %s (%s)", vin, message, request.get("info", ""))
            self.last_command_error._set_value(message)  # pylint: disable=protected-access
            reported = True
        return reported

    def _clear_command_error(self) -> None:
        # Publish an empty string rather than None: after a restart the attribute starts
        # out None while the broker still holds the old error as a retained message, and
        # None -> None publishes nothing, so the stale error stayed on the dashboard.
        if self.last_command_error.value != "":
            LOG.info("Clearing last command error after a successful command")
            self.last_command_error._set_value("")  # pylint: disable=protected-access

    def _command_started(self, label: str, settled_check: Optional[Callable[[], bool]] = None) -> None:
        """A command was accepted by the backend: show it as running and refresh soon.

        ``settled_check`` (optional) must also return True before the command counts as done; without it
        the command is done once the car reported after it and no request is still running.
        """
        self._command_progress_since = time.monotonic()
        self.command_in_progress._set_value(label)  # pylint: disable=protected-access
        self._schedule_refresh_after_command(settled_check)

    def _settled_check_passes(self) -> bool:
        """True unless the latest command registered an extra check that does not pass yet."""
        check = self._command_settled_check
        if check is None:
            return True
        try:
            return bool(check())
        except Exception as err:  # pylint: disable=broad-exception-caught
            LOG.debug("Command settled check failed: %s", err)
            return False

    def _update_command_progress(self, vehicle: AudiVehicle, data: Dict[str, Any], failure_reported: bool) -> None:
        """Keep command_in_progress in line with the backend's running requests."""
        pending = _pending_operations(data)
        if pending:
            if self.command_in_progress.value is None:  # e.g. started from the app
                self._command_progress_since = time.monotonic()
            self.command_in_progress._set_value(", ".join(pending))  # pylint: disable=protected-access
            return
        if self.command_in_progress.value is None:
            return
        sent_at = self._command_sent_at
        car_reported = (
            sent_at is not None
            and vehicle.last_measurement is not None
            and vehicle.last_measurement > sent_at
            and self._settled_check_passes()
        )
        since = self._command_progress_since
        timed_out = since is None or time.monotonic() - since > COMMAND_PROGRESS_TIMEOUT
        if car_reported or failure_reported or timed_out:
            self.command_in_progress._set_value(None)  # pylint: disable=protected-access
            self._command_progress_since = None
            if car_reported and not failure_reported:
                self._clear_command_error()
        if failure_reported:
            self._end_command_refresh_schedule()

    def _end_command_refresh_schedule(self) -> None:
        """Stop further post-command refreshes (e.g. the command failed: nothing more to wait for)."""
        with self._command_refresh_lock:
            if self._command_refresh_timer is not None:
                self._command_refresh_timer.cancel()
                self._command_refresh_timer = None
                LOG.info("Command failed, refresh schedule done")

    def _schedule_refresh_after_command(self, settled_check: Optional[Callable[[], bool]] = None) -> None:
        """Start the post-command refresh schedule; a newer command restarts it (and replaces any check)."""
        with self._command_refresh_lock:
            self._command_sent_at = datetime.now(tz=timezone.utc)
            self._command_settled_check = settled_check
            self._start_command_refresh_timer(0)
        LOG.debug("Command sent, refreshing after %ss", COMMAND_REFRESH_DELAYS[0])

    def _start_command_refresh_timer(self, step: int) -> None:
        """Arm the timer for schedule step ``step``; caller holds ``_command_refresh_lock``."""
        if self._command_refresh_timer is not None:
            self._command_refresh_timer.cancel()
        previous = COMMAND_REFRESH_DELAYS[step - 1] if step > 0 else 0
        timer = threading.Timer(COMMAND_REFRESH_DELAYS[step] - previous, self._refresh_after_command, args=[step])
        timer.daemon = True
        timer.name = "carconnectivity.connectors.audi-command-refresh"
        timer.start()  # its callback blocks on the lock we hold, so publishing after start is safe
        self._command_refresh_timer = timer

    def _command_settled(self) -> bool:
        """The car sent data captured after the command and no command request is still running."""
        sent_at = self._command_sent_at
        if sent_at is None:
            return False
        fresh = False
        for vehicle in self.car_connectivity.garage.list_vehicles():
            if self not in vehicle.managing_connectors:
                continue
            raw_api = getattr(vehicle, "rawAPI", None)
            if raw_api is not None and _has_pending_requests(raw_api.selectivestatus.value):
                return False
            last_measurement = getattr(vehicle, "last_measurement", None)
            if last_measurement is not None and last_measurement > sent_at:
                fresh = True
        return fresh and self._settled_check_passes()

    def _refresh_after_command(self, step: int = 0) -> None:
        with self._command_refresh_lock:
            if self._stop_event.is_set():
                self._command_refresh_timer = None
                return
            if self._command_settled():
                LOG.info("Car reported its state after the command, refresh schedule done")
                self._command_refresh_timer = None
                return
            LOG.info("Refreshing %ss after command", COMMAND_REFRESH_DELAYS[step])
            self._wakeup_event.set()
            if step + 1 < len(COMMAND_REFRESH_DELAYS):
                self._start_command_refresh_timer(step + 1)
            else:
                self._command_refresh_timer = None

    def persist(self) -> None:
        """
        Persists the current state using the manager's persist method.

        This method calls the `persist` method of the `_manager` attribute to save the current state.
        """
        self._manager.persist()

    def shutdown(self) -> None:
        """
        Shuts down the connector by persisting current state, closing the session,
        and cleaning up resources.

        This method performs the following actions:
        1. Persists the current state.
        2. Closes the session.
        3. Sets the session and manager to None.
        4. Calls the shutdown method of the base connector.

        Returns:
            None
        """
        # Disable and remove all vehicles managed soley by this connector
        for vehicle in self.car_connectivity.garage.list_vehicles():
            timer = getattr(vehicle, "online_timeout_timer", None)
            if self in vehicle.managing_connectors and timer is not None:
                timer.cancel()
                vehicle.online_timeout_timer = None
            if len(vehicle.managing_connectors) == 1 and self in vehicle.managing_connectors:
                self.car_connectivity.garage.remove_vehicle(vehicle.id)
                vehicle.enabled = False
        self._stop_event.set()
        self._wakeup_event.set()
        with self._command_refresh_lock:
            if self._command_refresh_timer is not None:
                self._command_refresh_timer.cancel()
        self.session.close()
        if self._background_thread is not None:
            self._background_thread.join()
        self.persist()
        BaseConnector.shutdown(self)

    def fetch_all(self) -> None:
        """
        Fetches all necessary data for the connector.

        This method calls the `fetch_vehicles` method to retrieve vehicle data.
        """
        # Add spin command
        if self.commands is not None and not self.commands.contains_command("spin"):
            spin_command = SpinCommand(parent=self.commands)
            spin_command._add_on_set_hook(self.__on_spin)  # pylint: disable=protected-access
            spin_command.enabled = True
            self.commands.add_command(spin_command)
        # Add update command (registered here, not in __init__, so the MQTT plugin sees it being added)
        if self.commands is not None and not self.commands.contains_command("update"):
            update_command = UpdateCommand(parent=self.commands)
            update_command._add_on_set_hook(self.__on_update)  # pylint: disable=protected-access
            update_command.enabled = True
            self.commands.add_command(update_command)
        self.fetch_vehicles()
        self.car_connectivity.transaction_end()

    def update_vehicles(self) -> None:
        """
        Updates the status of all vehicles in the garage managed by this connector.

        This method iterates through all vehicle VINs in the garage, and for each vehicle that is
        managed by this connector and is an instance of AudiVehicle, it updates the vehicle's status
        by fetching data from various APIs. If the vehicle is an instance of AudiElectricVehicle,
        it also fetches charging information.

        Returns:
            None
        """
        garage: Garage = self.car_connectivity.garage
        for vin in set(garage.list_vehicle_vins()):
            vehicle_to_update: Optional[GenericVehicle] = garage.get_vehicle(vin)
            if (
                vehicle_to_update is not None
                and isinstance(vehicle_to_update, AudiVehicle)
                and vehicle_to_update.is_managed_by_connector(self)
            ):
                self.fetch_vehicle_status(vehicle_to_update)

                capability_parking_position: Optional[Capability] = vehicle_to_update.capabilities.get_capability(
                    "parkingPosition"
                )
                if (
                    capability_parking_position is not None
                    and capability_parking_position.enabled
                    and len(capability_parking_position.status.value) == 0
                ):
                    self.fetch_parking_position(vehicle_to_update)

                # Fetch vehicle images from owners manual (only if not already fetched)
                # Check if car_picture image is missing to trigger fetch
                if (
                    vehicle_to_update.rawAPI.vehicle_images.value is None
                    or "car_picture" not in vehicle_to_update.images.images
                ):
                    self.fetch_vehicle_images(vehicle_to_update)

                self.decide_state(vehicle_to_update)

    def fetch_vehicles(self) -> None:
        """
        Fetches the list of vehicles from the Audi Connect API and updates the garage with new vehicles.
        This method sends a request to the Audi Connect API to retrieve the list of vehicles associated
        with the user's account.
        If new vehicles are found in the response, they are added to the garage.

        Returns:
            None
        """
        garage: Garage = self.car_connectivity.garage

        # Add garage-level rawAPI if it doesn't exist
        if not hasattr(garage, "rawAPI"):
            garage.rawAPI = GarageRawAPI(garage)

        url = "https://emea.bff.cariad.digital/vehicle/v1/vehicles"
        LOG.debug("Fetching vehicle list from %s", url)
        LOG_API.debug("Fetching vehicle list from API endpoint %s", url)
        data: Dict[str, Any] | None = self._fetch_data(url, session=self.session)

        seen_vehicle_vins: set[str] = set()
        if data is not None:
            if "data" in data and data["data"] is not None:
                for vehicle_dict in data["data"]:
                    if "vin" in vehicle_dict and vehicle_dict["vin"] is not None:
                        if vehicle_dict["vin"] in self.active_config["hide_vins"]:
                            LOG.info("Vehicle %s filtered out due to configuration", vehicle_dict["vin"])
                            continue
                        seen_vehicle_vins.add(vehicle_dict["vin"])
                        vehicle: Optional[AudiVehicle] = garage.get_vehicle(
                            vehicle_dict["vin"]
                        )  # pyright: ignore[reportAssignmentType]
                        if vehicle is None:
                            vehicle = AudiVehicle(
                                vin=vehicle_dict["vin"],
                                garage=garage,
                                managing_connector=self,
                                initialization=garage.get_initialization(vehicle_dict["vin"]),
                            )
                            garage.add_vehicle(vehicle_dict["vin"], vehicle)

                        if "nickname" in vehicle_dict and vehicle_dict["nickname"] is not None:
                            vehicle.name._set_value(vehicle_dict["nickname"])  # pylint: disable=protected-access
                        else:
                            vehicle.name._set_value(None)  # pylint: disable=protected-access

                        if "model" in vehicle_dict and vehicle_dict["model"] is not None:
                            vehicle.model._set_value(vehicle_dict["model"])  # pylint: disable=protected-access
                        else:
                            vehicle.model._set_value(None)  # pylint: disable=protected-access

                        if "capabilities" in vehicle_dict and vehicle_dict["capabilities"] is not None:
                            found_capabilities = set()
                            for capability_dict in vehicle_dict["capabilities"]:
                                if "id" in capability_dict and capability_dict["id"] is not None:
                                    capability_id = capability_dict["id"]
                                    found_capabilities.add(capability_id)
                                    if vehicle.capabilities.has_capability(capability_id):
                                        capability: Capability = vehicle.capabilities.get_capability(
                                            capability_id
                                        )  # pyright: ignore[reportAssignmentType]
                                    else:
                                        capability = Capability(
                                            capability_id=capability_id,
                                            capabilities=vehicle.capabilities,
                                            initialization=vehicle.capabilities.get_initialization(capability_id),
                                        )
                                        vehicle.capabilities.add_capability(capability_id, capability)
                                    if "expirationDate" in capability_dict and capability_dict["expirationDate"] is not None:
                                        expiration_date: datetime = robust_time_parse(capability_dict["expirationDate"])
                                        capability.expiration_date._set_value(
                                            expiration_date
                                        )  # pylint: disable=protected-access
                                    else:
                                        capability.expiration_date._set_value(None)  # pylint: disable=protected-access
                                    if (
                                        "userDisablingAllowed" in capability_dict
                                        and capability_dict["userDisablingAllowed"] is not None
                                    ):
                                        # pylint: disable-next=protected-access
                                        capability.user_disabling_allowed._set_value(capability_dict["userDisablingAllowed"])
                                    else:
                                        capability.user_disabling_allowed._set_value(None)  # pylint: disable=protected-access
                                    if "status" in capability_dict and capability_dict["status"] is not None:
                                        statuses = capability_dict["status"]
                                        if isinstance(statuses, list):
                                            for status in statuses:
                                                if status in [item.value for item in Capability.Status]:
                                                    capability.status.value.append(Capability.Status(status))
                                                else:
                                                    LOG_API.warning("Capability status unkown %s", status)
                                                    capability.status.value.append(Capability.Status.UNKNOWN)
                                        else:
                                            LOG_API.warning("Capability status not a list in %s", statuses)
                                    else:
                                        capability.status.value.clear()
                                    log_extra_keys(
                                        LOG_API,
                                        "capability",
                                        capability_dict,
                                        {"id", "expirationDate", "userDisablingAllowed", "status"},
                                    )
                                else:
                                    raise APIError("Could not fetch capabilities, capability ID missing")
                            for capability_id in vehicle.capabilities.capabilities.keys() - found_capabilities:
                                vehicle.capabilities.remove_capability(capability_id)
                        else:
                            vehicle.capabilities.clear_capabilities()

                        capability_wakeup: Optional[Capability] = vehicle.capabilities.get_capability("vehicleWakeUpTrigger")
                        if (
                            capability_wakeup is not None
                            and capability_wakeup.enabled
                            and len(capability_wakeup.status.value) == 0
                        ):
                            if (
                                vehicle.commands is not None
                                and vehicle.commands.commands is not None
                                and not vehicle.commands.contains_command("wake-sleep")
                            ):
                                wake_sleep_command = WakeSleepCommand(parent=vehicle.commands)
                                wake_sleep_command._add_on_set_hook(self.__on_wake_sleep)  # pylint: disable=protected-access
                                wake_sleep_command.enabled = True
                                vehicle.commands.add_command(wake_sleep_command)

                        # Add honkAndFlash command if necessary capabilities are available
                        capability_honk_and_flash: Optional[Capability] = vehicle.capabilities.get_capability("honkAndFlash")
                        if (
                            capability_honk_and_flash is not None
                            and capability_honk_and_flash.enabled
                            and len(capability_honk_and_flash.status.value) == 0
                        ):
                            if (
                                vehicle.commands is not None
                                and vehicle.commands.commands is not None
                                and not vehicle.commands.contains_command("honk-flash")
                            ):
                                honk_flash_command = HonkAndFlashCommand(parent=vehicle.commands, with_duration=True)
                                honk_flash_command._add_on_set_hook(self.__on_honk_flash)  # pylint: disable=protected-access
                                honk_flash_command.enabled = True
                                vehicle.commands.add_command(honk_flash_command)

                        # Add lock and unlock command
                        capability_access: Optional[Capability] = vehicle.capabilities.get_capability("access")
                        if (
                            capability_access is not None
                            and capability_access.enabled
                            and len(capability_access.status.value) == 0
                        ):
                            if (
                                vehicle.doors is not None
                                and vehicle.doors.commands is not None
                                and vehicle.doors.commands.commands is not None
                                and not vehicle.doors.commands.contains_command("lock-unlock")
                            ):
                                lock_unlock_command = LockUnlockCommand(parent=vehicle.doors.commands)
                                lock_unlock_command._add_on_set_hook(self.__on_lock_unlock)  # pylint: disable=protected-access
                                lock_unlock_command.enabled = True
                                vehicle.doors.commands.add_command(lock_unlock_command)

                        if SUPPORT_IMAGES:
                            # Try multiple vehicle images URL patterns with proper parameters and headers
                            vin = vehicle_dict["vin"]

                            # Headers combining OAuth authentication with browser-like properties
                            image_headers = {
                                "Accept": "image/avif,image/webp,image/png,image/svg+xml,image/*;q=0.8,*/*;q=0.5",
                                "User-Agent": "Mozilla/5.0 (X11; Linux x86_64; rv:143.0) Gecko/20100101 Firefox/143.0",
                                "Accept-Language": "en-US,en;q=0.9",
                                "Accept-Encoding": "gzip, deflate, br",
                                "Referer": "https://my.audi.com/",
                                "Sec-Fetch-Dest": "image",
                                "Sec-Fetch-Mode": "no-cors",
                                "Sec-Fetch-Site": "cross-site",
                            }

                            # FALLBACK: Try the confirmed working media.audi.com with OAuth authentication
                            # This endpoint was proven to return actual vehicle images from website traffic
                            image_url = f"https://media.audi.com/is/image/audi/global/assets/vehicles/{vin}?width=800"

                            LOG.debug("Trying vehicle images URL: %s", image_url)
                            # Use direct HTTP request for binary image data (not JSON API)
                            try:
                                image_response = self.session.get(image_url, headers=image_headers, stream=True)
                                if image_response.status_code == requests.codes["ok"]:
                                    img = Image.open(image_response.raw)
                                    LOG.info("Successfully loaded vehicle image from %s", image_url)

                                    # Cache the image if caching is enabled
                                    if self.session.cache is not None:
                                        buffered = io.BytesIO()
                                        img.save(buffered, format="PNG")
                                        img_str = base64.b64encode(buffered.getvalue()).decode("utf-8")
                                        self.session.cache[image_url] = (img_str, str(datetime.utcnow()))

                                    # Store the image in the vehicle
                                    vehicle._car_images["media_audi_image"] = img  # pylint: disable=protected-access

                                    # Set as the main car picture
                                    if "car_picture" in vehicle.images.images:
                                        vehicle.images.images["car_picture"]._set_value(
                                            img
                                        )  # pylint: disable=protected-access
                                    else:
                                        vehicle.images.images["car_picture"] = ImageAttribute(
                                            name="car_picture",
                                            parent=vehicle.images,
                                            value=img,
                                            tags={"carconnectivity"},
                                        )
                                    LOG.info("Vehicle image successfully set for VIN %s", vin)
                                elif image_response.status_code == requests.codes["unauthorized"]:
                                    LOG.info("Server asks for new authorization for image download")
                                    self.session.login()
                                    # Retry after login
                                    image_response = self.session.get(image_url, headers=image_headers, stream=True)
                                    if image_response.status_code == requests.codes["ok"]:
                                        img = Image.open(image_response.raw)
                                        LOG.info(
                                            "Successfully loaded vehicle image from %s after re-authentication", image_url
                                        )

                                        # Cache and store the image
                                        if self.session.cache is not None:
                                            buffered = io.BytesIO()
                                            img.save(buffered, format="PNG")
                                            img_str = base64.b64encode(buffered.getvalue()).decode("utf-8")
                                            self.session.cache[image_url] = (img_str, str(datetime.utcnow()))

                                        vehicle._car_images["media_audi_image"] = img  # pylint: disable=protected-access
                                        if "car_picture" in vehicle.images.images:
                                            vehicle.images.images["car_picture"]._set_value(
                                                img
                                            )  # pylint: disable=protected-access
                                        else:
                                            vehicle.images.images["car_picture"] = ImageAttribute(
                                                name="car_picture",
                                                parent=vehicle.images,
                                                value=img,
                                                tags={"carconnectivity"},
                                            )
                                        LOG.info("Vehicle image successfully set for VIN %s after re-authentication", vin)
                                    else:
                                        LOG.warning(
                                            "Failed to load vehicle image from %s even after " "re-authentication: %s",
                                            image_url,
                                            image_response.status_code,
                                        )
                                else:
                                    LOG.warning(
                                        "Failed to load vehicle image from %s: HTTP %s", image_url, image_response.status_code
                                    )
                            except requests.exceptions.ConnectionError as connection_error:
                                LOG.warning("Connection error while fetching vehicle image: %s", connection_error)
                            except requests.exceptions.ChunkedEncodingError as chunked_encoding_error:
                                LOG.warning("Chunked encoding error while fetching vehicle image: %s", chunked_encoding_error)
                            except requests.exceptions.ReadTimeout as timeout_error:
                                LOG.warning("Timeout while fetching vehicle image: %s", timeout_error)
                            except requests.exceptions.RetryError as retry_error:
                                LOG.warning("Retry error while fetching vehicle image: %s", retry_error)
                            except Exception as e:
                                LOG.warning("Unexpected error while processing vehicle image: %s", e)
                    else:
                        raise APIError("Could not fetch vehicle data, VIN missing")
        for vin in set(garage.list_vehicle_vins()) - seen_vehicle_vins:
            vehicle_to_remove = garage.get_vehicle(vin)
            if vehicle_to_remove is not None and vehicle_to_remove.is_managed_by_connector(self):
                garage.remove_vehicle(vin)
        self.update_vehicles()

    def decide_state(self, vehicle: AudiVehicle) -> None:
        """
        Decides the state of the vehicle based on the current data.

        Args:
            vehicle (AudiVehicle): The Audi vehicle object.
        """
        if vehicle is not None:
            if (
                vehicle.connection_state is not None
                and vehicle.connection_state.enabled
                and vehicle.connection_state.value == GenericVehicle.ConnectionState.OFFLINE
            ):
                vehicle.state._set_value(GenericVehicle.State.OFFLINE, measured=vehicle.connection_state.last_updated)
            elif vehicle.is_active is not None and vehicle.is_active.enabled and vehicle.is_active.value:
                vehicle.state._set_value(
                    GenericVehicle.State.IGNITION_ON, measured=vehicle.is_active.last_updated
                )  # pylint: disable=protected-access
            elif (
                vehicle.position is not None
                and vehicle.position.enabled
                and vehicle.position.position_type is not None
                and vehicle.position.position_type.enabled
                and vehicle.position.position_type.value == Position.PositionType.PARKING
            ):
                vehicle.state._set_value(
                    GenericVehicle.State.PARKED, measured=vehicle.position.position_type.last_updated
                )  # pylint: disable=protected-access
            else:
                vehicle.state._set_value(GenericVehicle.State.UNKNOWN)  # pylint: disable=protected-access

    def fetch_vehicle_status(self, vehicle: AudiVehicle) -> None:
        """
        Fetches the status of a vehicle from the Audi API.

        Args:
            vehicle (GenericVehicle): The vehicle object containing the VIN.

        Returns:
            None
        """
        vin = vehicle.vin.value
        if vin is None:
            raise ValueError("vehicle.vin cannot be None")
        known_capabilities: list[str] = [
            "access",
            "activeventilation",
            "automation",
            "auxiliaryheating",
            "userCapabilities",
            "charging",
            "chargingProfiles",
            "batteryChargingCare",
            "climatisation",
            "climatisationTimers",
            "departureTimers",
            "fuelStatus",
            "vehicleLights",
            "lvBattery",
            "readiness",
            "vehicleHealthInspection",
            "vehicleHealthWarnings",
            "oilLevel",
            "measurements",
            "batterySupport",
        ]
        jobs: list[str] = []
        for capability_id in known_capabilities:
            capability: Optional[Capability] = vehicle.capabilities.get_capability(capability_id)
            if capability is not None and capability.enabled and len(capability.status.value) == 0:
                jobs.append(capability_id)
        if len(jobs) == 0:
            LOG.warning("No capabilities enabled for vehicle %s", vin)
            return

        url = f"https://emea.bff.cariad.digital/vehicle/v1/vehicles/{vin}/selectivestatus?jobs=" + ",".join(jobs)
        LOG.debug("Fetching selectivestatus for VIN %s with jobs=%s", vin, jobs)
        LOG_API.debug("Requesting selectivestatus URL: %s", url)
        data: Dict[str, Any] | None = self._fetch_data(url, self.session)
        if data is not None:
            self._log_status_job_errors(vin, data)
            failure_reported = self._report_failed_commands(vin, data)
            try:
                self._process_vehicle_status_data(vehicle, data)
            except APIError as e:
                if "carCapturedTimestamp missing" in str(e):
                    LOG.warning("Timestamp issue in vehicle status data for %s: %s", vin, e)
                    LOG.info("Continuing with partial data processing...")
                    # Try to process what we can without strict timestamp requirements
                    try:
                        self._process_vehicle_status_data_lenient(vehicle, data)
                    except Exception as fallback_error:
                        LOG.error("Fallback processing also failed for %s: %s", vin, fallback_error)
                else:
                    raise e
            except Exception as e:
                LOG.error("Unexpected error processing vehicle status for %s: %s", vin, e)
                raise e
            # processing may have replaced the vehicle object (type promotion)
            current = self.car_connectivity.garage.get_vehicle(vin) or vehicle
            self._update_command_progress(current, data, failure_reported)

    def _log_status_job_errors(self, vin: str, data: Dict[str, Any]) -> None:
        """
        Report the status jobs the backend answered with an error instead of data.

        selectivestatus is a multi-status response: every requested job carries either a
        value or its own error object, and a job in error is simply skipped during
        processing. Without this the skip is invisible - the affected attributes just
        stop updating and nothing in the log explains why (see issue #32).

        Args:
            vin (str): The VIN the status was requested for.
            data (Dict[str, Any]): The parsed selectivestatus response.
        """
        failed: Dict[str, str] = {}
        for job, content in data.items():
            if not isinstance(content, dict):
                continue
            # The error sits either directly on the job or on one of its sub-jobs.
            candidates = {job: content} if isinstance(content.get("error"), dict) else content
            for sub_job, sub_content in candidates.items():
                if not isinstance(sub_content, dict) or not isinstance(sub_content.get("error"), dict):
                    continue
                error: Dict[str, Any] = sub_content["error"]
                message = error.get("message") or error.get("info") or "unknown error"
                failed[sub_job if sub_job == job else f"{job}/{sub_job}"] = f"{message} (code {error.get('code')})"

        if not failed:
            return

        LOG.warning(
            "Audi backend returned an error for %d of %d status jobs for %s: %s. "
            "The affected attributes keep their previous values until it recovers.",
            len(failed),
            len(data),
            vin,
            ", ".join(sorted(failed)),
        )
        for job, detail in sorted(failed.items()):
            LOG.info("Status job %s for %s failed: %s", job, vin, detail)

    def _process_vehicle_status_data(self, vehicle: AudiVehicle, data: Dict[str, Any]) -> None:
        """Process vehicle status data with strict timestamp validation"""
        vin = vehicle.vin.value
        if vin is None:
            return

        # Ensure missing timestamps do not abort processing: backfill carCapturedTimestamp where absent
        def _backfill_timestamps(obj: Any) -> None:
            # Walk nested dicts/lists and if an object has a 'value' dict, ensure it contains a timestamp
            if isinstance(obj, dict):
                # If this dict looks like a job wrapper with 'value' object, backfill timestamp there
                if "value" in obj and isinstance(obj["value"], dict):
                    val = obj["value"]
                    if "carCapturedTimestamp" not in val or val["carCapturedTimestamp"] is None:
                        # Use current UTC ISO timestamp as fallback
                        val["carCapturedTimestamp"] = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
                # Recurse deeper
                for k, v in list(obj.items()):
                    _backfill_timestamps(v)
            elif isinstance(obj, list):
                for item in obj:
                    _backfill_timestamps(item)

        try:
            _backfill_timestamps(data)
        except Exception:
            # Non-fatal; continue with original data if backfill fails
            LOG.debug("Timestamp backfill failed, continuing without modification")

        # Process fuelStatus -> rangeStatus (primaryEngine/secondaryEngine data)
        if "fuelStatus" in data and data["fuelStatus"] is not None:
            if "rangeStatus" in data["fuelStatus"] and data["fuelStatus"]["rangeStatus"] is not None:
                if "value" in data["fuelStatus"]["rangeStatus"] and data["fuelStatus"]["rangeStatus"]["value"] is not None:
                    range_status = data["fuelStatus"]["rangeStatus"]["value"]
                    if "carCapturedTimestamp" not in range_status or range_status["carCapturedTimestamp"] is None:
                        raise APIError("Could not fetch vehicle status, carCapturedTimestamp missing")
                    captured_at: datetime = robust_time_parse(range_status["carCapturedTimestamp"])
                    self._update_online_tracking(vehicle=vehicle, last_measurement=captured_at)

                    # Handle vehicle type promotion
                    if "carType" in range_status and range_status["carType"] is not None:
                        try:
                            car_type = GenericVehicle.Type(range_status["carType"])
                            if car_type == GenericVehicle.Type.ELECTRIC and not isinstance(vehicle, AudiElectricVehicle):
                                LOG.debug("Promoting %s to AudiElectricVehicle object for %s", vehicle.__class__.__name__, vin)
                                vehicle = AudiElectricVehicle(garage=self.car_connectivity.garage, origin=vehicle)
                                self.car_connectivity.garage.replace_vehicle(vin, vehicle)
                            elif car_type in [
                                GenericVehicle.Type.FUEL,
                                GenericVehicle.Type.GASOLINE,
                                GenericVehicle.Type.PETROL,
                                GenericVehicle.Type.DIESEL,
                                GenericVehicle.Type.CNG,
                                GenericVehicle.Type.LPG,
                            ] and not isinstance(vehicle, AudiCombustionVehicle):
                                # try to work around bug in API that shows hybrid cars as combustion cars
                                if car_type == GenericVehicle.Type.GASOLINE and vehicle.capabilities.has_capability(
                                    "charging"
                                ):
                                    car_type = GenericVehicle.Type.HYBRID
                                    if not isinstance(vehicle, AudiHybridVehicle):
                                        LOG.debug(
                                            "Promoting %s to AudiHybridVehicle object for %s", vehicle.__class__.__name__, vin
                                        )
                                        vehicle = AudiHybridVehicle(garage=self.car_connectivity.garage, origin=vehicle)
                                        self.car_connectivity.garage.replace_vehicle(vin, vehicle)
                                else:
                                    LOG.debug(
                                        "Promoting %s to AudiCombustionVehicle object for %s", vehicle.__class__.__name__, vin
                                    )
                                    vehicle = AudiCombustionVehicle(garage=self.car_connectivity.garage, origin=vehicle)
                                    self.car_connectivity.garage.replace_vehicle(vin, vehicle)
                            elif car_type == GenericVehicle.Type.HYBRID and not isinstance(vehicle, AudiHybridVehicle):
                                LOG.debug("Promoting %s to AudiHybridVehicle object for %s", vehicle.__class__.__name__, vin)
                                vehicle = AudiHybridVehicle(garage=self.car_connectivity.garage, origin=vehicle)
                                self.car_connectivity.garage.replace_vehicle(vin, vehicle)
                            vehicle.type._set_value(car_type)  # pylint: disable=protected-access
                        except ValueError:
                            LOG_API.warning("Unknown car type %s", range_status["carType"])

                    # Process primary and secondary engines (THIS IS THE KEY SECTION!)
                    drive_ids: set[str] = {"primary", "secondary"}
                    total_range: float = 0
                    for drive_id in drive_ids:
                        if f"{drive_id}Engine" in range_status and range_status[f"{drive_id}Engine"] is not None:
                            try:
                                engine_type: GenericDrive.Type = GenericDrive.Type(range_status[f"{drive_id}Engine"]["type"])
                            except ValueError:
                                LOG_API.warning("Unknown engine_type type %s", range_status[f"{drive_id}Engine"]["type"])
                                engine_type: GenericDrive.Type = GenericDrive.Type.UNKNOWN

                            if drive_id in vehicle.drives.drives:
                                drive: GenericDrive = vehicle.drives.drives[drive_id]
                            else:
                                if engine_type == GenericDrive.Type.ELECTRIC:
                                    drive = ElectricDrive(
                                        drive_id=drive_id,
                                        drives=vehicle.drives,
                                        initialization=vehicle.drives.get_initialization(drive_id),
                                    )
                                elif engine_type == GenericDrive.Type.DIESEL:
                                    drive = DieselDrive(
                                        drive_id=drive_id,
                                        drives=vehicle.drives,
                                        initialization=vehicle.drives.get_initialization(drive_id),
                                    )
                                elif engine_type in [
                                    GenericDrive.Type.FUEL,
                                    GenericDrive.Type.GASOLINE,
                                    GenericDrive.Type.PETROL,
                                    GenericDrive.Type.CNG,
                                    GenericDrive.Type.LPG,
                                ]:
                                    drive = CombustionDrive(
                                        drive_id=drive_id,
                                        drives=vehicle.drives,
                                        initialization=vehicle.drives.get_initialization(drive_id),
                                    )
                                else:
                                    drive = GenericDrive(
                                        drive_id=drive_id,
                                        drives=vehicle.drives,
                                        initialization=vehicle.drives.get_initialization(drive_id),
                                    )
                                drive.type._set_value(engine_type)  # pylint: disable=protected-access
                                vehicle.drives.add_drive(drive)

                            # Process fuel/battery levels
                            if (
                                "currentSOC_pct" in range_status[f"{drive_id}Engine"]
                                and range_status[f"{drive_id}Engine"]["currentSOC_pct"] is not None
                            ):
                                # pylint: disable-next=protected-access
                                drive.level._set_value(
                                    value=range_status[f"{drive_id}Engine"]["currentSOC_pct"], measured=captured_at
                                )
                                drive.level.precision = 1
                            elif (
                                "currentFuelLevel_pct" in range_status[f"{drive_id}Engine"]
                                and range_status[f"{drive_id}Engine"]["currentFuelLevel_pct"] is not None
                            ):
                                # pylint: disable-next=protected-access
                                drive.level._set_value(
                                    value=range_status[f"{drive_id}Engine"]["currentFuelLevel_pct"], measured=captured_at
                                )
                                drive.level.precision = 1
                            else:
                                drive.level._set_value(None, measured=captured_at)  # pylint: disable=protected-access

                            # Process remaining range
                            if (
                                "remainingRange_km" in range_status[f"{drive_id}Engine"]
                                and range_status[f"{drive_id}Engine"]["remainingRange_km"] is not None
                            ):
                                # pylint: disable-next=protected-access
                                drive.range._set_value(
                                    value=range_status[f"{drive_id}Engine"]["remainingRange_km"],
                                    measured=captured_at,
                                    unit=Length.KM,
                                )
                                drive.range.precision = 1
                                total_range += range_status[f"{drive_id}Engine"]["remainingRange_km"]
                            else:
                                drive.range._set_value(
                                    None, measured=captured_at, unit=Length.KM
                                )  # pylint: disable=protected-access

                            log_extra_keys(
                                LOG_API,
                                f"{drive_id}Engine",
                                range_status[f"{drive_id}Engine"],
                                {"type", "currentSOC_pct", "currentFuelLevel_pct", "remainingRange_km"},
                            )

                    # Handle total range
                    if "totalRange_km" in range_status and range_status["totalRange_km"] is not None:
                        # pylint: disable-next=protected-access
                        vehicle.drives.total_range._set_value(
                            value=range_status["totalRange_km"], measured=captured_at, unit=Length.KM
                        )
                        vehicle.drives.total_range.precision = 1
                    else:
                        if total_range > 0:
                            # pylint: disable-next=protected-access
                            vehicle.drives.total_range._set_value(value=total_range, measured=captured_at, unit=Length.KM)
                        else:
                            vehicle.drives.total_range._set_value(None)  # pylint: disable=protected-access

                    log_extra_keys(
                        LOG_API,
                        "rangeStatus",
                        range_status,
                        {
                            "carCapturedTimestamp",
                            "carType",
                            "primaryEngine",
                            "secondaryEngine",
                            "totalRange_km",
                            "adBlueRange",
                            "dieselRange",
                        },
                    )
                else:
                    _disable_drives_unless_range_job_failed(vehicle, data)
            else:
                _disable_drives_unless_range_job_failed(vehicle, data)

            # Continue with other processing sections...
            # (The measurements processing, access processing, etc. would go here)
            # For now, let's focus on getting the fuelStatus/rangeStatus working
            if "fuelStatus" in data and data["fuelStatus"] is not None:
                if "rangeStatus" in data["fuelStatus"] and data["fuelStatus"]["rangeStatus"] is not None:
                    if "value" in data["fuelStatus"]["rangeStatus"] and data["fuelStatus"]["rangeStatus"]["value"] is not None:
                        range_status = data["fuelStatus"]["rangeStatus"]["value"]
                        captured_at: datetime = safe_get_timestamp(range_status, "carCapturedTimestamp")
                        if "carType" in range_status and range_status["carType"] is not None:
                            try:
                                car_type = GenericVehicle.Type(range_status["carType"])
                                if car_type == GenericVehicle.Type.ELECTRIC and not isinstance(vehicle, AudiElectricVehicle):
                                    LOG.debug(
                                        "Promoting %s to AudiElectricVehicle object for %s", vehicle.__class__.__name__, vin
                                    )
                                    vehicle = AudiElectricVehicle(garage=self.car_connectivity.garage, origin=vehicle)
                                    self.car_connectivity.garage.replace_vehicle(vin, vehicle)
                                elif car_type in [
                                    GenericVehicle.Type.FUEL,
                                    GenericVehicle.Type.GASOLINE,
                                    GenericVehicle.Type.PETROL,
                                    GenericVehicle.Type.DIESEL,
                                    GenericVehicle.Type.CNG,
                                    GenericVehicle.Type.LPG,
                                ] and not isinstance(vehicle, AudiCombustionVehicle):
                                    # try to work around bug in API that shows hybrid cars as combustion cars
                                    if car_type == GenericVehicle.Type.GASOLINE and vehicle.capabilities.has_capability(
                                        "charging"
                                    ):
                                        car_type = GenericVehicle.Type.HYBRID
                                        if not isinstance(vehicle, AudiHybridVehicle):
                                            LOG.debug(
                                                "Promoting %s to AudiHybridVehicle object for %s",
                                                vehicle.__class__.__name__,
                                                vin,
                                            )
                                            vehicle = AudiHybridVehicle(garage=self.car_connectivity.garage, origin=vehicle)
                                            self.car_connectivity.garage.replace_vehicle(vin, vehicle)
                                    else:
                                        LOG.debug(
                                            "Promoting %s to AudiCombustionVehicle object for %s",
                                            vehicle.__class__.__name__,
                                            vin,
                                        )
                                        vehicle = AudiCombustionVehicle(garage=self.car_connectivity.garage, origin=vehicle)
                                        self.car_connectivity.garage.replace_vehicle(vin, vehicle)
                                elif car_type == GenericVehicle.Type.HYBRID and not isinstance(vehicle, AudiHybridVehicle):
                                    LOG.debug(
                                        "Promoting %s to AudiHybridVehicle object for %s", vehicle.__class__.__name__, vin
                                    )
                                    vehicle = AudiHybridVehicle(garage=self.car_connectivity.garage, origin=vehicle)
                                    self.car_connectivity.garage.replace_vehicle(vin, vehicle)
                                vehicle.type._set_value(car_type)  # pylint: disable=protected-access
                            except ValueError:
                                LOG_API.warning("Unknown car type %s", range_status["carType"])
                        drive_ids: set[str] = {"primary", "secondary"}
                        total_range: float = 0
                        for drive_id in drive_ids:
                            if f"{drive_id}Engine" in range_status and range_status[f"{drive_id}Engine"] is not None:
                                try:
                                    engine_type: GenericDrive.Type = GenericDrive.Type(
                                        range_status[f"{drive_id}Engine"]["type"]
                                    )
                                except ValueError:
                                    LOG_API.warning("Unknown engine_type type %s", range_status[f"{drive_id}Engine"]["type"])
                                    engine_type: GenericDrive.Type = GenericDrive.Type.UNKNOWN

                                if drive_id in vehicle.drives.drives:
                                    drive: GenericDrive = vehicle.drives.drives[drive_id]
                                else:
                                    if engine_type == GenericDrive.Type.ELECTRIC:
                                        drive = ElectricDrive(
                                            drive_id=drive_id,
                                            drives=vehicle.drives,
                                            initialization=vehicle.drives.get_initialization(drive_id),
                                        )
                                    elif engine_type == GenericDrive.Type.DIESEL:
                                        drive = DieselDrive(
                                            drive_id=drive_id,
                                            drives=vehicle.drives,
                                            initialization=vehicle.drives.get_initialization(drive_id),
                                        )
                                    elif engine_type in [
                                        GenericDrive.Type.FUEL,
                                        GenericDrive.Type.GASOLINE,
                                        GenericDrive.Type.PETROL,
                                        GenericDrive.Type.CNG,
                                        GenericDrive.Type.LPG,
                                    ]:
                                        drive = CombustionDrive(
                                            drive_id=drive_id,
                                            drives=vehicle.drives,
                                            initialization=vehicle.drives.get_initialization(drive_id),
                                        )
                                    else:
                                        drive = GenericDrive(
                                            drive_id=drive_id,
                                            drives=vehicle.drives,
                                            initialization=vehicle.drives.get_initialization(drive_id),
                                        )
                                    drive.type._set_value(engine_type)  # pylint: disable=protected-access
                                    vehicle.drives.add_drive(drive)
                                if (
                                    "currentSOC_pct" in range_status[f"{drive_id}Engine"]
                                    and range_status[f"{drive_id}Engine"]["currentSOC_pct"] is not None
                                ):
                                    # pylint: disable-next=protected-access
                                    drive.level._set_value(
                                        value=range_status[f"{drive_id}Engine"]["currentSOC_pct"], measured=captured_at
                                    )
                                    drive.level.precision = 1
                                elif (
                                    "currentFuelLevel_pct" in range_status[f"{drive_id}Engine"]
                                    and range_status[f"{drive_id}Engine"]["currentFuelLevel_pct"] is not None
                                ):
                                    # pylint: disable-next=protected-access
                                    drive.level._set_value(
                                        value=range_status[f"{drive_id}Engine"]["currentFuelLevel_pct"], measured=captured_at
                                    )
                                    drive.level.precision = 1
                                else:
                                    drive.level._set_value(None, measured=captured_at)  # pylint: disable=protected-access
                                if (
                                    "remainingRange_km" in range_status[f"{drive_id}Engine"]
                                    and range_status[f"{drive_id}Engine"]["remainingRange_km"] is not None
                                ):
                                    # pylint: disable-next=protected-access
                                    drive.range._set_value(
                                        value=range_status[f"{drive_id}Engine"]["remainingRange_km"],
                                        measured=captured_at,
                                        unit=Length.KM,
                                    )
                                    drive.range.precision = 1
                                    total_range += range_status[f"{drive_id}Engine"]["remainingRange_km"]
                                else:
                                    drive.range._set_value(
                                        None, measured=captured_at, unit=Length.KM
                                    )  # pylint: disable=protected-access

                                log_extra_keys(
                                    LOG_API,
                                    f"{drive_id}Engine",
                                    range_status[f"{drive_id}Engine"],
                                    {"type", "currentSOC_pct", "currentFuelLevel_pct", "remainingRange_km"},
                                )
                        if "totalRange_km" in range_status and range_status["totalRange_km"] is not None:
                            # pylint: disable-next=protected-access
                            vehicle.drives.total_range._set_value(
                                value=range_status["totalRange_km"], measured=captured_at, unit=Length.KM
                            )
                            vehicle.drives.total_range.precision = 1
                        else:
                            if total_range > 0:
                                # pylint: disable-next=protected-access
                                vehicle.drives.total_range._set_value(value=total_range, measured=captured_at, unit=Length.KM)
                            else:
                                vehicle.drives.total_range._set_value(None)  # pylint: disable=protected-access
                        if "adBlueRange" in range_status and range_status["adBlueRange"] is not None:
                            for drive in vehicle.drives.drives.values():
                                if isinstance(drive, DieselDrive):
                                    # pylint: disable-next=protected-access
                                    drive.adblue_range._set_value(
                                        value=range_status["adBlueRange"], measured=captured_at, unit=Length.KM
                                    )
                                    drive.adblue_range.precision = 1
                        log_extra_keys(
                            LOG_API,
                            "rangeStatus",
                            range_status,
                            {
                                "carCapturedTimestamp",
                                "carType",
                                "primaryEngine",
                                "secondaryEngine",
                                "totalRange_km",
                                "adBlueRange",
                                "dieselRange",
                            },
                        )
                    else:
                        _disable_drives_unless_range_job_failed(vehicle, data)
                else:
                    _disable_drives_unless_range_job_failed(vehicle, data)
            else:
                _disable_drives_unless_range_job_failed(vehicle, data)

            if "measurements" in data and data["measurements"] is not None:
                if "fuelLevelStatus" in data["measurements"] and data["measurements"]["fuelLevelStatus"] is not None:
                    if (
                        "value" in data["measurements"]["fuelLevelStatus"]
                        and data["measurements"]["fuelLevelStatus"]["value"] is not None
                    ):
                        fuel_level_status = data["measurements"]["fuelLevelStatus"]["value"]
                        captured_at: datetime = robust_time_parse(fuel_level_status["carCapturedTimestamp"])
                        self._update_online_tracking(vehicle=vehicle, last_measurement=captured_at)
                        # Check vehicle type and if it does not match the current vehicle type, create a new vehicle
                        # object using copy constructor
                        if "carType" in fuel_level_status and fuel_level_status["carType"] is not None:
                            try:
                                car_type = GenericVehicle.Type(fuel_level_status["carType"])
                                if car_type == GenericVehicle.Type.ELECTRIC and not isinstance(vehicle, AudiElectricVehicle):
                                    LOG.debug(
                                        "Promoting %s to AudiElectricVehicle object for %s", vehicle.__class__.__name__, vin
                                    )
                                    vehicle = AudiElectricVehicle(garage=self.car_connectivity.garage, origin=vehicle)
                                    self.car_connectivity.garage.replace_vehicle(vin, vehicle)
                                elif car_type in [
                                    GenericVehicle.Type.FUEL,
                                    GenericVehicle.Type.GASOLINE,
                                    GenericVehicle.Type.PETROL,
                                    GenericVehicle.Type.DIESEL,
                                    GenericVehicle.Type.CNG,
                                    GenericVehicle.Type.LPG,
                                ] and not isinstance(vehicle, AudiCombustionVehicle):
                                    # try to work around bug in API that shows hybrid cars as combustion cars
                                    if car_type == GenericVehicle.Type.GASOLINE and vehicle.capabilities.has_capability(
                                        "charging"
                                    ):
                                        car_type = GenericVehicle.Type.HYBRID
                                        if not isinstance(vehicle, AudiHybridVehicle):
                                            LOG.debug(
                                                "Promoting %s to AudiHybridVehicle object for %s",
                                                vehicle.__class__.__name__,
                                                vin,
                                            )
                                            vehicle = AudiHybridVehicle(garage=self.car_connectivity.garage, origin=vehicle)
                                            self.car_connectivity.garage.replace_vehicle(vin, vehicle)
                                    else:
                                        LOG.debug(
                                            "Promoting %s to AudiCombustionVehicle object for %s",
                                            vehicle.__class__.__name__,
                                            vin,
                                        )
                                        vehicle = AudiCombustionVehicle(garage=self.car_connectivity.garage, origin=vehicle)
                                        self.car_connectivity.garage.replace_vehicle(vin, vehicle)
                                elif car_type == GenericVehicle.Type.HYBRID and not isinstance(vehicle, AudiHybridVehicle):
                                    LOG.debug(
                                        "Promoting %s to AudiHybridVehicle object for %s", vehicle.__class__.__name__, vin
                                    )
                                    vehicle = AudiHybridVehicle(garage=self.car_connectivity.garage, origin=vehicle)
                                    self.car_connectivity.garage.replace_vehicle(vin, vehicle)
                                vehicle.type._set_value(car_type)  # pylint: disable=protected-access
                            except ValueError:
                                LOG_API.warning("Unknown car type %s", fuel_level_status["carType"])
                        drive_ids: set[str] = {"primary", "secondary"}
                        for drive_id in drive_ids:
                            if (
                                f"{drive_id}EngineType" in fuel_level_status
                                and fuel_level_status[f"{drive_id}EngineType"] is not None
                            ):
                                try:
                                    engine_type: GenericDrive.Type = GenericDrive.Type(
                                        fuel_level_status[f"{drive_id}EngineType"]
                                    )
                                except ValueError:
                                    LOG_API.warning("Unknown engine_type type %s", fuel_level_status[f"{drive_id}EngineType"])
                                    engine_type: GenericDrive.Type = GenericDrive.Type.UNKNOWN

                                if drive_id in vehicle.drives.drives:
                                    drive: GenericDrive = vehicle.drives.drives[drive_id]
                                else:
                                    if engine_type == GenericDrive.Type.ELECTRIC:
                                        drive = ElectricDrive(
                                            drive_id=drive_id,
                                            drives=vehicle.drives,
                                            initialization=vehicle.drives.get_initialization(drive_id),
                                        )
                                    elif engine_type == GenericDrive.Type.DIESEL:
                                        drive = DieselDrive(
                                            drive_id=drive_id,
                                            drives=vehicle.drives,
                                            initialization=vehicle.drives.get_initialization(drive_id),
                                        )
                                    elif engine_type in [
                                        GenericDrive.Type.FUEL,
                                        GenericDrive.Type.GASOLINE,
                                        GenericDrive.Type.PETROL,
                                        GenericDrive.Type.CNG,
                                        GenericDrive.Type.LPG,
                                    ]:
                                        drive = CombustionDrive(
                                            drive_id=drive_id,
                                            drives=vehicle.drives,
                                            initialization=vehicle.drives.get_initialization(drive_id),
                                        )
                                    else:
                                        drive = GenericDrive(
                                            drive_id=drive_id,
                                            drives=vehicle.drives,
                                            initialization=vehicle.drives.get_initialization(drive_id),
                                        )
                                    drive.type._set_value(engine_type)  # pylint: disable=protected-access
                                    vehicle.drives.add_drive(drive)
                        if (
                            "currentSOC_pct" in fuel_level_status
                            and fuel_level_status["currentSOC_pct"] is not None
                            and isinstance(vehicle, AudiElectricVehicle)
                        ):
                            electric_drive: Optional[ElectricDrive] = vehicle.get_electric_drive()
                            if electric_drive is not None:
                                # pylint: disable-next=protected-access
                                electric_drive.level._set_value(
                                    value=fuel_level_status["currentSOC_pct"], measured=captured_at
                                )
                                electric_drive.level.precision = 1
                        if (
                            "currentFuelLevel_pct" in fuel_level_status
                            and fuel_level_status["currentFuelLevel_pct"] is not None
                            and isinstance(vehicle, AudiCombustionVehicle)
                        ):
                            combustion_drive: Optional[CombustionDrive] = vehicle.get_combustion_drive()
                            if combustion_drive is not None:
                                # pylint: disable-next=protected-access
                                combustion_drive.level._set_value(
                                    value=fuel_level_status["currentFuelLevel_pct"], measured=captured_at
                                )
                                combustion_drive.level.precision = 1
                        log_extra_keys(
                            LOG_API,
                            "fuelLevelStatus",
                            fuel_level_status,
                            {
                                "carCapturedTimestamp",
                                "carType",
                                "currentSOC_pct",
                                "currentFuelLevel_pct",
                                "primaryEngineType",
                                "secondaryEngineType",
                            },
                        )
                if "rangeStatus" in data["measurements"] and data["measurements"]["rangeStatus"] is not None:
                    if (
                        "value" in data["measurements"]["rangeStatus"]
                        and data["measurements"]["rangeStatus"]["value"] is not None
                    ):
                        range_status = data["measurements"]["rangeStatus"]["value"]
                        if "carCapturedTimestamp" not in range_status or range_status["carCapturedTimestamp"] is None:
                            raise APIError("Could not fetch vehicle status, carCapturedTimestamp missing")
                        captured_at: datetime = robust_time_parse(range_status["carCapturedTimestamp"])
                        self._update_online_tracking(vehicle=vehicle, last_measurement=captured_at)
                        if "electricRange" in range_status and range_status["electricRange"] is not None:
                            if isinstance(vehicle, AudiElectricVehicle):
                                electric_drive: Optional[ElectricDrive] = vehicle.get_electric_drive()
                                if electric_drive is not None:
                                    # pylint: disable-next=protected-access
                                    electric_drive.range._set_value(
                                        value=range_status["electricRange"], measured=captured_at, unit=Length.KM
                                    )
                                    electric_drive.range.precision = 1
                        if "gasolineRange" in range_status and range_status["gasolineRange"] is not None:
                            if isinstance(vehicle, AudiCombustionVehicle):
                                combustion_drive: Optional[CombustionDrive] = vehicle.get_combustion_drive()
                                if combustion_drive is not None:
                                    # pylint: disable-next=protected-access
                                    combustion_drive.range._set_value(
                                        value=range_status["gasolineRange"], measured=captured_at, unit=Length.KM
                                    )
                                    combustion_drive.range.precision = 1
                        if "totalRange_km" in range_status and range_status["totalRange_km"] is not None:
                            # pylint: disable-next=protected-access
                            vehicle.drives.total_range._set_value(
                                value=range_status["totalRange_km"], measured=captured_at, unit=Length.KM
                            )
                            vehicle.drives.total_range.precision = 1
                        log_extra_keys(
                            LOG_API,
                            "rangeStatus",
                            range_status,
                            {"carCapturedTimestamp", "electricRange", "gasolineRange", "totalRange_km"},
                        )
                if "odometerStatus" in data["measurements"] and data["measurements"]["odometerStatus"] is not None:
                    if (
                        "value" in data["measurements"]["odometerStatus"]
                        and data["measurements"]["odometerStatus"]["value"] is not None
                    ):
                        odometer_status = data["measurements"]["odometerStatus"]["value"]
                        if "carCapturedTimestamp" not in odometer_status or odometer_status["carCapturedTimestamp"] is None:
                            raise APIError("Could not fetch vehicle status, carCapturedTimestamp missing")
                        captured_at: datetime = robust_time_parse(odometer_status["carCapturedTimestamp"])
                        self._update_online_tracking(vehicle=vehicle, last_measurement=captured_at)
                        if "odometer" in odometer_status and odometer_status["odometer"] is not None:
                            # pylint: disable-next=protected-access
                            vehicle.odometer._set_value(
                                value=odometer_status["odometer"], measured=captured_at, unit=Length.KM
                            )
                            vehicle.odometer.precision = 1
                        else:
                            vehicle.odometer._set_value(None, measured=captured_at)  # pylint: disable=protected-access
                        log_extra_keys(LOG_API, "odometerStatus", odometer_status, {"carCapturedTimestamp", "odometer"})
                else:
                    vehicle.odometer._set_value(None)  # pylint: disable=protected-access
                if (
                    "temperatureOutsideStatus" in data["measurements"]
                    and data["measurements"]["temperatureOutsideStatus"] is not None
                ):
                    if (
                        "value" in data["measurements"]["temperatureOutsideStatus"]
                        and data["measurements"]["temperatureOutsideStatus"]["value"] is not None
                    ):
                        temperature_outside_status = data["measurements"]["temperatureOutsideStatus"]["value"]
                        if (
                            "carCapturedTimestamp" not in temperature_outside_status
                            or temperature_outside_status["carCapturedTimestamp"] is None
                        ):
                            raise APIError("Could not fetch vehicle status, carCapturedTimestamp missing")
                        captured_at: datetime = robust_time_parse(temperature_outside_status["carCapturedTimestamp"])
                        self._update_online_tracking(vehicle=vehicle, last_measurement=captured_at)
                        if (
                            "temperatureOutside_K" in temperature_outside_status
                            and temperature_outside_status["temperatureOutside_K"] is not None
                        ):
                            # pylint: disable-next=protected-access
                            vehicle.outside_temperature._set_value(
                                value=temperature_outside_status["temperatureOutside_K"],
                                measured=captured_at,
                                unit=Temperature.K,
                            )
                        else:
                            vehicle.outside_temperature._set_value(
                                None, measured=captured_at
                            )  # pylint: disable=protected-access
                if (
                    "temperatureBatteryStatus" in data["measurements"]
                    and data["measurements"]["temperatureBatteryStatus"] is not None
                ):
                    if (
                        "value" in data["measurements"]["temperatureBatteryStatus"]
                        and data["measurements"]["temperatureBatteryStatus"]["value"] is not None
                    ):
                        temperature_battery_status = data["measurements"]["temperatureBatteryStatus"]["value"]
                        if isinstance(vehicle, AudiElectricVehicle):
                            electric_drive: Optional[ElectricDrive] = vehicle.get_electric_drive()
                            if electric_drive is not None:
                                battery: Battery = electric_drive.battery
                                if (
                                    "carCapturedTimestamp" not in temperature_battery_status
                                    or temperature_battery_status["carCapturedTimestamp"] is None
                                ):
                                    raise APIError("Could not fetch vehicle status, carCapturedTimestamp missing")
                                captured_at: datetime = robust_time_parse(temperature_battery_status["carCapturedTimestamp"])
                                self._update_online_tracking(vehicle=vehicle, last_measurement=captured_at)
                                if (
                                    "temperatureHvBatteryMin_K" in temperature_battery_status
                                    and temperature_battery_status["temperatureHvBatteryMin_K"] is not None
                                ):
                                    # pylint: disable-next=protected-access
                                    battery.temperature_min._set_value(
                                        value=temperature_battery_status["temperatureHvBatteryMin_K"],
                                        measured=captured_at,
                                        unit=Temperature.K,
                                    )
                                else:
                                    battery.temperature_min._set_value(None)  # pylint: disable=protected-access
                                if (
                                    "temperatureHvBatteryMax_K" in temperature_battery_status
                                    and temperature_battery_status["temperatureHvBatteryMax_K"] is not None
                                ):
                                    # pylint: disable-next=protected-access
                                    battery.temperature_max._set_value(
                                        value=temperature_battery_status["temperatureHvBatteryMax_K"],
                                        measured=captured_at,
                                        unit=Temperature.K,
                                    )
                                else:
                                    battery.temperature_max._set_value(None)  # pylint: disable=protected-access
                                if (
                                    battery.temperature_min.enabled
                                    and battery.temperature_min.value is not None
                                    and battery.temperature_max.enabled
                                    and battery.temperature_max.value is not None
                                ):
                                    # pylint: disable-next=protected-access
                                    battery.temperature._set_value(
                                        value=(battery.temperature_min.value + battery.temperature_max.value) / 2,
                                        measured=captured_at,
                                        unit=Temperature.K,
                                    )
                                else:
                                    battery.temperature._set_value(None)  # pylint: disable=protected-access
                                log_extra_keys(
                                    LOG_API,
                                    "temperatureBatteryStatus",
                                    temperature_battery_status,
                                    {"carCapturedTimestamp", "temperatureHvBatteryMin_K", "temperatureHvBatteryMax_K"},
                                )
                log_extra_keys(
                    LOG_API,
                    "measurements",
                    data["measurements"],
                    {
                        "fuelLevelStatus",
                        "odometerStatus",
                        "temperatureOutsideStatus",
                        "temperatureBatteryStatus",
                        "rangeStatus",
                    },
                )
            else:
                vehicle.odometer._set_value(None)  # pylint: disable=protected-access

            if "access" in data and data["access"] is not None:
                if "accessStatus" in data["access"] and data["access"]["accessStatus"] is not None:
                    if "value" in data["access"]["accessStatus"] and data["access"]["accessStatus"]["value"] is not None:
                        access_status = data["access"]["accessStatus"]["value"]
                        if "carCapturedTimestamp" not in access_status or access_status["carCapturedTimestamp"] is None:
                            raise APIError("Could not fetch vehicle status, carCapturedTimestamp missing")
                        captured_at: datetime = robust_time_parse(access_status["carCapturedTimestamp"])
                        self._update_online_tracking(vehicle=vehicle, last_measurement=captured_at)
                        seen_door_ids: set[str] = set()
                        if "doors" in access_status and access_status["doors"] is not None:
                            all_doors_closed = True
                            for door_status in access_status["doors"]:
                                if "name" in door_status and door_status["name"] is not None:
                                    door_id = door_status["name"]
                                    seen_door_ids.add(door_id)
                                    if door_id in vehicle.doors.doors:
                                        door: Doors.Door = vehicle.doors.doors[door_id]
                                    else:
                                        door = Doors.Door(
                                            door_id=door_id,
                                            doors=vehicle.doors,
                                            initialization=vehicle.doors.get_initialization(door_id),
                                        )
                                        vehicle.doors.doors[door_id] = door
                                    if "status" in door_status and door_status["status"] is not None:
                                        if "locked" in door_status["status"]:
                                            door.lock_state._set_value(
                                                Doors.LockState.LOCKED, measured=captured_at
                                            )  # pylint: disable=protected-access
                                        elif "unlocked" in door_status["status"]:
                                            door.lock_state._set_value(
                                                Doors.LockState.UNLOCKED, measured=captured_at
                                            )  # pylint: disable=protected-access
                                        else:
                                            door.lock_state._set_value(
                                                Doors.LockState.UNKNOWN, measured=captured_at
                                            )  # pylint: disable=protected-access
                                        if "open" in door_status["status"]:
                                            all_doors_closed = False
                                            door.open_state._set_value(
                                                Doors.OpenState.OPEN, measured=captured_at
                                            )  # pylint: disable=protected-access
                                        elif "closed" in door_status["status"]:
                                            door.open_state._set_value(
                                                Doors.OpenState.CLOSED, measured=captured_at
                                            )  # pylint: disable=protected-access
                                        elif "unsupported" in door_status["status"]:
                                            door.open_state._set_value(
                                                Doors.OpenState.UNSUPPORTED, measured=captured_at
                                            )  # pylint: disable=protected-access
                                        else:
                                            door.open_state._set_value(
                                                Doors.OpenState.UNKNOWN, measured=captured_at
                                            )  # pylint: disable=protected-access
                                            LOG_API.info("Unknown door status %s", door_status["status"])
                                    else:
                                        door.open_state._set_value(None)  # pylint: disable=protected-access
                                        door.lock_state._set_value(None)  # pylint: disable=protected-access
                                else:
                                    raise APIError("Could not fetch door status, door ID missing")
                                log_extra_keys(LOG_API, "doors", door_status, {"name", "status"})
                            if all_doors_closed:
                                vehicle.doors.open_state._set_value(
                                    Doors.OpenState.CLOSED, measured=captured_at
                                )  # pylint: disable=protected-access
                            else:
                                vehicle.doors.open_state._set_value(
                                    Doors.OpenState.OPEN, measured=captured_at
                                )  # pylint: disable=protected-access
                            if "doorLockStatus" in access_status and access_status["doorLockStatus"] is not None:
                                if access_status["doorLockStatus"] == "locked":
                                    vehicle.doors.lock_state._set_value(
                                        Doors.LockState.LOCKED, measured=captured_at
                                    )  # pylint: disable=protected-access
                                elif access_status["doorLockStatus"] == "unlocked":
                                    vehicle.doors.lock_state._set_value(
                                        Doors.LockState.UNLOCKED, measured=captured_at
                                    )  # pylint: disable=protected-access
                                elif access_status["doorLockStatus"] == "invalid":
                                    vehicle.doors.lock_state._set_value(
                                        Doors.LockState.INVALID, measured=captured_at
                                    )  # pylint: disable=protected-access
                                else:
                                    LOG_API.info("Unknown door lock status %s", access_status["doorLockStatus"])
                                    vehicle.doors.lock_state._set_value(
                                        Doors.LockState.UNKNOWN, measured=captured_at
                                    )  # pylint: disable=protected-access
                            else:
                                vehicle.doors.lock_state._set_value(
                                    None, measured=captured_at
                                )  # pylint: disable=protected-access

                        else:
                            vehicle.doors.open_state._set_value(None)  # pylint: disable=protected-access
                        for door_id in vehicle.doors.doors.keys() - seen_door_ids:
                            vehicle.doors.doors[door_id].enabled = False
                        if "overallStatus" in access_status and access_status["overallStatus"] is not None:
                            if access_status["overallStatus"] == "safe":
                                vehicle.doors.lock_state._set_value(
                                    Doors.LockState.LOCKED, measured=captured_at
                                )  # pylint: disable=protected-access
                            elif access_status["overallStatus"] == "unsafe":
                                vehicle.doors.lock_state._set_value(
                                    Doors.LockState.UNLOCKED, measured=captured_at
                                )  # pylint: disable=protected-access
                        else:
                            vehicle.doors.lock_state._set_value(None)  # pylint: disable=protected-access
                        seen_window_ids: set[str] = set()
                        if "windows" in access_status and access_status["windows"] is not None:
                            all_windows_closed = True
                            for window_status in access_status["windows"]:
                                if "name" in window_status and window_status["name"] is not None:
                                    window_id = window_status["name"]
                                    seen_window_ids.add(window_id)
                                    if window_id in vehicle.windows.windows:
                                        window: Windows.Window = vehicle.windows.windows[window_id]
                                    else:
                                        window = Windows.Window(
                                            window_id=window_id,
                                            windows=vehicle.windows,
                                            initialization=vehicle.windows.get_initialization(window_id),
                                        )
                                        vehicle.windows.windows[window_id] = window
                                    if "status" in window_status and window_status["status"] is not None:
                                        if "closed" in window_status["status"]:
                                            window.open_state._set_value(
                                                Windows.OpenState.CLOSED, measured=captured_at
                                            )  # pylint: disable=protected-access
                                        elif "open" in window_status["status"]:
                                            all_windows_closed = False
                                            window.open_state._set_value(
                                                Windows.OpenState.OPEN, measured=captured_at
                                            )  # pylint: disable=protected-access
                                        elif "unsupported" in window_status["status"]:
                                            # pylint: disable-next=protected-access
                                            window.open_state._set_value(Windows.OpenState.UNSUPPORTED, measured=captured_at)
                                        elif "invalid" in window_status["status"]:
                                            window.open_state._set_value(
                                                Windows.OpenState.INVALID, measured=captured_at
                                            )  # pylint: disable=protected-access
                                        else:
                                            window.open_state._set_value(
                                                Windows.OpenState.UNKNOWN, measured=captured_at
                                            )  # pylint: disable=protected-access
                                            LOG_API.info("Unknown window status %s", window_status["status"])
                                    else:
                                        window.open_state._set_value(
                                            None, measured=captured_at
                                        )  # pylint: disable=protected-access
                                else:
                                    raise APIError("Could not fetch window status, window ID missing")
                            if all_windows_closed:
                                vehicle.windows.open_state._set_value(
                                    Windows.OpenState.CLOSED, measured=captured_at
                                )  # pylint: disable=protected-access
                            else:
                                vehicle.windows.open_state._set_value(
                                    Windows.OpenState.OPEN, measured=captured_at
                                )  # pylint: disable=protected-access
                        else:
                            vehicle.windows.open_state._set_value(None)  # pylint: disable=protected-access
                        for window_id in vehicle.windows.windows.keys() - seen_window_ids:
                            vehicle.windows.windows[window_id].enabled = False
                        log_extra_keys(
                            LOG_API,
                            "accessStatus",
                            access_status,
                            {"carCapturedTimestamp", "doors", "overallStatus", "doorLockStatus", "windows"},
                        )
                log_extra_keys(LOG_API, "access", data["access"], {"accessStatus"})
            else:
                vehicle.doors.lock_state._set_value(None)  # pylint: disable=protected-access
                vehicle.doors.open_state._set_value(None)  # pylint: disable=protected-access
                vehicle.doors.enabled = False
            if "vehicleLights" in data and data["vehicleLights"] is not None:
                if "lightsStatus" in data["vehicleLights"] and data["vehicleLights"]["lightsStatus"] is not None:
                    lights_status = data["vehicleLights"]["lightsStatus"]
                    seen_light_ids: set[str] = set()
                    if "value" in lights_status and lights_status["value"] is not None:
                        lights_status = lights_status["value"]
                        if "carCapturedTimestamp" not in lights_status or lights_status["carCapturedTimestamp"] is None:
                            raise APIError("Could not fetch vehicle status, carCapturedTimestamp missing")
                        captured_at: datetime = robust_time_parse(lights_status["carCapturedTimestamp"])
                        self._update_online_tracking(vehicle=vehicle, last_measurement=captured_at)
                        if "lights" in lights_status and lights_status["lights"] is not None:
                            all_lights_off = True
                            for light_status in lights_status["lights"]:
                                if "name" in light_status and light_status["name"] is not None:
                                    light_id = light_status["name"]
                                    seen_light_ids.add(light_id)
                                    if light_id in vehicle.lights.lights:
                                        light: Lights.Light = vehicle.lights.lights[light_id]
                                    else:
                                        light: Lights.Light = Lights.Light(
                                            light_id=light_id,
                                            lights=vehicle.lights,
                                            initialization=vehicle.lights.get_initialization(light_id),
                                        )
                                        vehicle.lights.lights[light_id] = light
                                    if "status" in light_status and light_status["status"] is not None:
                                        if light_status["status"] == "on":
                                            all_lights_off = False
                                            light.light_state._set_value(
                                                Lights.LightState.ON, measured=captured_at
                                            )  # pylint: disable=protected-access
                                        elif light_status["status"] == "off":
                                            light.light_state._set_value(
                                                Lights.LightState.OFF, measured=captured_at
                                            )  # pylint: disable=protected-access
                                        elif light_status["status"] == "invalid":
                                            light.light_state._set_value(
                                                Lights.LightState.INVALID, measured=captured_at
                                            )  # pylint: disable=protected-access
                                        else:
                                            light.light_state._set_value(
                                                Lights.LightState.UNKNOWN, measured=captured_at
                                            )  # pylint: disable=protected-access
                                            LOG_API.info("Unknown light status %s", light_status["status"])
                                    else:
                                        light.light_state._set_value(
                                            None, measured=captured_at
                                        )  # pylint: disable=protected-access
                                else:
                                    raise APIError("Could not fetch light status, light ID missing")
                                log_extra_keys(LOG_API, "lights", light_status, {"name", "status"})
                            if all_lights_off:
                                vehicle.lights.light_state._set_value(
                                    Lights.LightState.OFF, measured=captured_at
                                )  # pylint: disable=protected-access
                            else:
                                vehicle.lights.light_state._set_value(
                                    Lights.LightState.ON, measured=captured_at
                                )  # pylint: disable=protected-access
                        else:
                            vehicle.lights.light_state._set_value(
                                None, measured=captured_at
                            )  # pylint: disable=protected-access
                        log_extra_keys(LOG_API, "lights", lights_status, {"carCapturedTimestamp", "lights"})
                    for light_id in vehicle.lights.lights.keys() - seen_light_ids:
                        vehicle.lights.lights[light_id].enabled = False
                else:
                    vehicle.lights.light_state._set_value(None)  # pylint: disable=protected-access
                    vehicle.lights.enabled = False
            else:
                vehicle.lights.light_state._set_value(None)  # pylint: disable=protected-access
                vehicle.lights.enabled = False
            if "climatisation" in data and data["climatisation"] is not None:
                if not isinstance(vehicle.climatization, AudiClimatization):
                    vehicle.climatization = AudiClimatization(origin=vehicle.climatization)
                assert isinstance(vehicle.climatization.settings, AudiClimatization.Settings)
                if (
                    vehicle.climatization is not None
                    and vehicle.climatization.commands is not None
                    and not vehicle.climatization.commands.contains_command("start-stop")
                ):
                    start_stop_command = ClimatizationStartStopCommand(parent=vehicle.climatization.commands)
                    start_stop_command._add_on_set_hook(
                        self.__on_air_conditioning_start_stop
                    )  # pylint: disable=protected-access
                    start_stop_command.enabled = True
                    vehicle.climatization.commands.add_command(start_stop_command)
                if "climatisationStatus" in data["climatisation"] and data["climatisation"]["climatisationStatus"] is not None:
                    climatisation_status = data["climatisation"]["climatisationStatus"]
                    if "value" in climatisation_status and climatisation_status["value"] is not None:
                        climatisation_status = climatisation_status["value"]
                        if (
                            "carCapturedTimestamp" not in climatisation_status
                            or climatisation_status["carCapturedTimestamp"] is None
                        ):
                            raise APIError("Could not fetch vehicle status, carCapturedTimestamp missing")
                        captured_at: datetime = robust_time_parse(climatisation_status["carCapturedTimestamp"])
                        self._update_online_tracking(vehicle=vehicle, last_measurement=captured_at)
                        if (
                            "climatisationState" in climatisation_status
                            and climatisation_status["climatisationState"] is not None
                        ):
                            if climatisation_status["climatisationState"] in [
                                item.value for item in AudiClimatization.ClimatizationState
                            ]:
                                climatization_state: AudiClimatization.ClimatizationState = (
                                    AudiClimatization.ClimatizationState(climatisation_status["climatisationState"])
                                )
                            else:
                                LOG_API.info(
                                    "Unknown climatization state %s not in %s",
                                    climatisation_status["climatisationState"],
                                    str(AudiClimatization.ClimatizationState),
                                )
                                climatization_state = AudiClimatization.ClimatizationState.UNKNOWN
                            vehicle.climatization.state._set_value(
                                value=climatization_state, measured=captured_at
                            )  # pylint: disable=protected-access
                        else:
                            vehicle.climatization.state._set_value(
                                None, measured=captured_at
                            )  # pylint: disable=protected-access
                        if (
                            "remainingClimatisationTime_min" in climatisation_status
                            and climatisation_status["remainingClimatisationTime_min"] is not None
                        ):
                            remaining_duration: timedelta = timedelta(
                                minutes=climatisation_status["remainingClimatisationTime_min"]
                            )
                            estimated_date_reached: datetime = captured_at + remaining_duration
                            estimated_date_reached = estimated_date_reached.replace(second=0, microsecond=0)
                            # pylint: disable-next=protected-access
                            vehicle.climatization.estimated_date_reached._set_value(
                                value=estimated_date_reached, measured=captured_at
                            )
                        else:
                            vehicle.climatization.estimated_date_reached._set_value(
                                None, measured=captured_at
                            )  # pylint: disable=protected-access
                        log_extra_keys(
                            LOG_API,
                            "climatisationStatus",
                            climatisation_status,
                            {"carCapturedTimestamp", "climatisationState", "remainingClimatisationTime_min"},
                        )
                else:
                    vehicle.climatization.state._set_value(None)  # pylint: disable=protected-access
                    vehicle.climatization.estimated_date_reached._set_value(None)  # pylint: disable=protected-access
                if (
                    "climatisationSettings" in data["climatisation"]
                    and data["climatisation"]["climatisationSettings"] is not None
                ):
                    climatisation_settings = data["climatisation"]["climatisationSettings"]
                    if "value" in climatisation_settings and climatisation_settings["value"] is not None:
                        climatisation_settings = climatisation_settings["value"]
                        if (
                            "carCapturedTimestamp" not in climatisation_settings
                            or climatisation_settings["carCapturedTimestamp"] is None
                        ):
                            raise APIError("Could not fetch vehicle status, carCapturedTimestamp missing")
                        captured_at: datetime = robust_time_parse(climatisation_settings["carCapturedTimestamp"])
                        self._update_online_tracking(vehicle=vehicle, last_measurement=captured_at)
                        preferred_unit: Temperature = Temperature.C
                        precision: float = 0.5
                        if "unitInCar" in climatisation_settings and climatisation_settings["unitInCar"] is not None:
                            if climatisation_settings["unitInCar"] == "farenheit":
                                preferred_unit = Temperature.F
                                vehicle.climatization.settings.unit_in_car = Temperature.F
                            elif climatisation_settings["unitInCar"] == "celsius":
                                preferred_unit = Temperature.C
                                vehicle.climatization.settings.unit_in_car = Temperature.C
                            else:
                                LOG_API.info("Unknown unitInCar %s", climatisation_settings["unitInCar"])
                        if preferred_unit == Temperature.C and "targetTemperature_C" in climatisation_settings:
                            target_temperature: Optional[float] = climatisation_settings["targetTemperature_C"]
                            actual_unit: Optional[Temperature] = Temperature.C
                            min_temperature: Optional[float] = 16
                            max_temperature: Optional[float] = 29.5
                        elif preferred_unit == Temperature.F and "targetTemperature_F" in climatisation_settings:
                            target_temperature = climatisation_settings["targetTemperature_F"]
                            actual_unit = Temperature.F
                            min_temperature: Optional[float] = 61
                            max_temperature: Optional[float] = 85
                        elif "targetTemperature_C" in climatisation_settings:
                            target_temperature = climatisation_settings["targetTemperature_C"]
                            actual_unit = Temperature.C
                            min_temperature: Optional[float] = 16
                            max_temperature: Optional[float] = 29.5
                        elif "targetTemperature_F" in climatisation_settings:
                            target_temperature = climatisation_settings["targetTemperature_F"]
                            actual_unit = Temperature.F
                            min_temperature: Optional[float] = 61
                            max_temperature: Optional[float] = 85
                        else:
                            target_temperature = None
                            actual_unit = None
                            min_temperature: Optional[float] = None
                            max_temperature: Optional[float] = None
                        vehicle.climatization.settings.target_temperature._set_value(
                            value=target_temperature,  # pylint: disable=protected-access
                            measured=captured_at,
                            unit=actual_unit,
                        )
                        vehicle.climatization.settings.target_temperature.minimum = min_temperature
                        vehicle.climatization.settings.target_temperature.maximum = max_temperature
                        vehicle.climatization.settings.target_temperature.precision = precision
                        # pylint: disable-next=protected-access
                        vehicle.climatization.settings.target_temperature._add_on_set_hook(
                            self.__on_air_conditioning_settings_change
                        )
                        vehicle.climatization.settings.target_temperature._is_changeable = (
                            True  # pylint: disable=protected-access
                        )
                        if (
                            "climatisationWithoutExternalPower" in climatisation_settings
                            and climatisation_settings["climatisationWithoutExternalPower"] is not None
                        ):
                            vehicle.climatization.settings.climatization_without_external_power._set_value(
                                # pylint: disable=protected-access
                                climatisation_settings["climatisationWithoutExternalPower"],
                                measured=captured_at,
                            )
                            # pylint: disable-next=protected-access
                            vehicle.climatization.settings.climatization_without_external_power._add_on_set_hook(
                                self.__on_air_conditioning_settings_change
                            )
                            vehicle.climatization.settings.climatization_without_external_power._is_changeable = (
                                True  # pylint: disable=protected-access
                            )
                        else:
                            # pylint: disable-next=protected-access
                            vehicle.climatization.settings.climatization_without_external_power._set_value(
                                None, measured=captured_at
                            )
                        if (
                            "climatizationAtUnlock" in climatisation_settings
                            and climatisation_settings["climatizationAtUnlock"] is not None
                        ):
                            vehicle.climatization.settings.climatization_at_unlock._set_value(
                                # pylint: disable=protected-access
                                climatisation_settings["climatizationAtUnlock"],
                                measured=captured_at,
                            )
                            # pylint: disable-next=protected-access
                            vehicle.climatization.settings.climatization_at_unlock._add_on_set_hook(
                                self.__on_air_conditioning_settings_change
                            )
                            vehicle.climatization.settings.climatization_at_unlock._is_changeable = (
                                True  # pylint: disable=protected-access
                            )
                        else:
                            # pylint: disable-next=protected-access
                            vehicle.climatization.settings.climatization_at_unlock._set_value(None, measured=captured_at)
                        if (
                            "windowHeatingEnabled" in climatisation_settings
                            and climatisation_settings["windowHeatingEnabled"] is not None
                        ):
                            vehicle.climatization.settings.window_heating._set_value(  # pylint: disable=protected-access
                                climatisation_settings["windowHeatingEnabled"], measured=captured_at
                            )
                            # pylint: disable-next=protected-access
                            vehicle.climatization.settings.window_heating._add_on_set_hook(
                                self.__on_air_conditioning_settings_change
                            )
                            vehicle.climatization.settings.window_heating._is_changeable = (
                                True  # pylint: disable=protected-access
                            )
                        else:
                            # pylint: disable-next=protected-access
                            vehicle.climatization.settings.window_heating._set_value(None, measured=captured_at)
                        if (
                            "zoneFrontLeftEnabled" in climatisation_settings
                            and climatisation_settings["zoneFrontLeftEnabled"] is not None
                        ):
                            vehicle.climatization.settings.front_zone_left_enabled._set_value(
                                # pylint: disable=protected-access
                                climatisation_settings["zoneFrontLeftEnabled"],
                                measured=captured_at,
                            )
                            # pylint: disable-next=protected-access
                            vehicle.climatization.settings.front_zone_left_enabled._add_on_set_hook(
                                self.__on_air_conditioning_settings_change
                            )
                            vehicle.climatization.settings.front_zone_left_enabled._is_changeable = (
                                True  # pylint: disable=protected-access
                            )
                        else:
                            # pylint: disable-next=protected-access
                            vehicle.climatization.settings.front_zone_left_enabled._set_value(None, measured=captured_at)
                        if (
                            "zoneFrontRightEnabled" in climatisation_settings
                            and climatisation_settings["zoneFrontRightEnabled"] is not None
                        ):
                            vehicle.climatization.settings.front_zone_right_enabled._set_value(
                                # pylint: disable=protected-access
                                climatisation_settings["zoneFrontRightEnabled"],
                                measured=captured_at,
                            )
                            # pylint: disable-next=protected-access
                            vehicle.climatization.settings.front_zone_right_enabled._add_on_set_hook(
                                self.__on_air_conditioning_settings_change
                            )
                            vehicle.climatization.settings.front_zone_right_enabled._is_changeable = (
                                True  # pylint: disable=protected-access
                            )
                        else:
                            # pylint: disable-next=protected-access
                            vehicle.climatization.settings.front_zone_right_enabled._set_value(None, measured=captured_at)
                        if (
                            "zoneRearLeftEnabled" in climatisation_settings
                            and climatisation_settings["zoneRearLeftEnabled"] is not None
                        ):
                            vehicle.climatization.settings.rear_zone_left_enabled._set_value(
                                # pylint: disable=protected-access
                                climatisation_settings["zoneRearLeftEnabled"],
                                measured=captured_at,
                            )
                            # pylint: disable-next=protected-access
                            vehicle.climatization.settings.rear_zone_left_enabled._add_on_set_hook(
                                self.__on_air_conditioning_settings_change
                            )
                            vehicle.climatization.settings.rear_zone_left_enabled._is_changeable = (
                                True  # pylint: disable=protected-access
                            )
                        else:
                            # pylint: disable-next=protected-access
                            vehicle.climatization.settings.rear_zone_left_enabled._set_value(None, measured=captured_at)
                        if (
                            "zoneRearRightEnabled" in climatisation_settings
                            and climatisation_settings["zoneRearRightEnabled"] is not None
                        ):
                            vehicle.climatization.settings.rear_zone_right_enabled._set_value(
                                # pylint: disable=protected-access
                                climatisation_settings["zoneRearRightEnabled"],
                                measured=captured_at,
                            )
                            # pylint: disable-next=protected-access
                            vehicle.climatization.settings.rear_zone_right_enabled._add_on_set_hook(
                                self.__on_air_conditioning_settings_change
                            )
                            vehicle.climatization.settings.rear_zone_right_enabled._is_changeable = (
                                True  # pylint: disable=protected-access
                            )
                        else:
                            # pylint: disable-next=protected-access
                            vehicle.climatization.settings.rear_zone_right_enabled._set_value(None, measured=captured_at)
                        if (
                            vehicle.climatization.settings.front_zone_left_enabled.enabled
                            or vehicle.climatization.settings.front_zone_right_enabled.enabled
                            or vehicle.climatization.settings.rear_zone_left_enabled.enabled
                            or vehicle.climatization.settings.rear_zone_right_enabled.enabled
                        ):
                            if (
                                vehicle.climatization.settings.front_zone_left_enabled.value
                                or vehicle.climatization.settings.front_zone_right_enabled.value
                                or vehicle.climatization.settings.rear_zone_left_enabled.value
                                or vehicle.climatization.settings.rear_zone_right_enabled.value
                            ):
                                vehicle.climatization.settings.seat_heating._set_value(
                                    True, measured=captured_at
                                )  # pylint: disable=protected-access
                            else:
                                vehicle.climatization.settings.seat_heating._set_value(
                                    False, measured=captured_at
                                )  # pylint: disable=protected-access
                        else:
                            vehicle.climatization.settings.seat_heating._set_value(
                                None, measured=captured_at
                            )  # pylint: disable=protected-access
                        if "heaterSource" in climatisation_settings and climatisation_settings["heaterSource"] is not None:
                            if climatisation_settings["heaterSource"] in [
                                item.value for item in Climatization.Settings.HeaterSource
                            ]:
                                vehicle.climatization.settings.heater_source._set_value(  # pylint: disable=protected-access
                                    Climatization.Settings.HeaterSource(climatisation_settings["heaterSource"]),
                                    measured=captured_at,
                                )
                            else:
                                LOG_API.info("Unknown heater source %s", climatisation_settings["heaterSource"])
                                # pylint: disable-next=protected-access
                                vehicle.climatization.settings.heater_source._set_value(
                                    Climatization.Settings.HeaterSource.UNKNOWN, measured=captured_at
                                )
                        else:
                            vehicle.climatization.settings.heater_source._set_value(
                                None, measured=captured_at
                            )  # pylint: disable=protected-access
                        log_extra_keys(
                            LOG_API,
                            "climatisationSettings",
                            climatisation_settings,
                            {
                                "carCapturedTimestamp",
                                "unitInCar",
                                "targetTemperature_C",
                                "targetTemperature_F",
                                "climatisationWithoutExternalPower",
                                "climatizationAtUnlock",
                                "windowHeatingEnabled",
                                "zoneRearLeftEnabled",
                                "zoneRearRightEnabled",
                                "heaterSource",
                            },
                        )
                else:
                    vehicle.climatization.settings.target_temperature._set_value(None)  # pylint: disable=protected-access
                    vehicle.climatization.settings.climatization_without_external_power._set_value(
                        None
                    )  # pylint: disable=protected-access
                    vehicle.climatization.settings.climatization_at_unlock._set_value(None)  # pylint: disable=protected-access
                    vehicle.climatization.settings.window_heating._set_value(None)  # pylint: disable=protected-access
                    vehicle.climatization.settings.front_zone_left_enabled._set_value(None)  # pylint: disable=protected-access
                    vehicle.climatization.settings.front_zone_right_enabled._set_value(
                        None
                    )  # pylint: disable=protected-access
                    vehicle.climatization.settings.rear_zone_left_enabled._set_value(None)  # pylint: disable=protected-access
                    vehicle.climatization.settings.rear_zone_right_enabled._set_value(None)  # pylint: disable=protected-access
                    vehicle.climatization.settings.seat_heating._set_value(None)  # pylint: disable=protected-access
                    vehicle.climatization.settings.heater_source._set_value(None)  # pylint: disable=protected-access

                if "windowHeatingStatus" in data["climatisation"] and data["climatisation"]["windowHeatingStatus"] is not None:
                    if (
                        "value" in data["climatisation"]["windowHeatingStatus"]
                        and data["climatisation"]["windowHeatingStatus"]["value"] is not None
                    ):
                        window_heating_status = data["climatisation"]["windowHeatingStatus"]["value"]
                        if (
                            "carCapturedTimestamp" not in window_heating_status
                            or window_heating_status["carCapturedTimestamp"] is None
                        ):
                            raise APIError("Could not fetch vehicle status, carCapturedTimestamp missing")
                        captured_at: datetime = robust_time_parse(window_heating_status["carCapturedTimestamp"])
                        self._update_online_tracking(vehicle=vehicle, last_measurement=captured_at)
                        if (
                            "windowHeatingStatus" in window_heating_status
                            and window_heating_status["windowHeatingStatus"] is not None
                        ):
                            heating_on: bool = False
                            all_heating_invalid: bool = True
                            for window_heating in window_heating_status["windowHeatingStatus"]:
                                if "windowLocation" in window_heating and window_heating["windowLocation"] is not None:
                                    window_id = window_heating["windowLocation"]
                                    if window_id in vehicle.window_heatings.windows:
                                        window: WindowHeatings.WindowHeating = vehicle.window_heatings.windows[window_id]
                                    else:
                                        window = WindowHeatings.WindowHeating(
                                            window_id=window_id,
                                            window_heatings=vehicle.window_heatings,
                                            initialization=vehicle.window_heatings.get_initialization(window_id),
                                        )
                                        vehicle.window_heatings.windows[window_id] = window
                                    if (
                                        "windowHeatingState" in window_heating
                                        and window_heating["windowHeatingState"] is not None
                                    ):
                                        if window_heating["windowHeatingState"] in [
                                            item.value for item in WindowHeatings.HeatingState
                                        ]:
                                            window_heating_state: WindowHeatings.HeatingState = WindowHeatings.HeatingState(
                                                window_heating["windowHeatingState"]
                                            )
                                            if window_heating_state == WindowHeatings.HeatingState.ON:
                                                heating_on = True
                                            if window_heating_state in [
                                                WindowHeatings.HeatingState.ON,
                                                WindowHeatings.HeatingState.OFF,
                                            ]:
                                                all_heating_invalid = False
                                            window.heating_state._set_value(
                                                window_heating_state, measured=captured_at
                                            )  # pylint: disable=protected-access
                                        else:
                                            LOG_API.info(
                                                "Unknown window heating state %s not in %s",
                                                window_heating["windowHeatingState"],
                                                str(WindowHeatings.HeatingState),
                                            )
                                            # pylint: disable-next=protected-access
                                            window.heating_state._set_value(
                                                WindowHeatings.HeatingState.UNKNOWN, measured=captured_at
                                            )
                                    else:
                                        window.heating_state._set_value(
                                            None, measured=captured_at
                                        )  # pylint: disable=protected-access
                                log_extra_keys(
                                    LOG_API, "windowHeatingStatus", window_heating, {"windowLocation", "windowHeatingState"}
                                )
                            if all_heating_invalid:
                                # pylint: disable-next=protected-access
                                vehicle.window_heatings.heating_state._set_value(
                                    WindowHeatings.HeatingState.INVALID, measured=captured_at
                                )
                            else:
                                if heating_on:
                                    # pylint: disable-next=protected-access
                                    vehicle.window_heatings.heating_state._set_value(
                                        WindowHeatings.HeatingState.ON, measured=captured_at
                                    )
                                else:
                                    # pylint: disable-next=protected-access
                                    vehicle.window_heatings.heating_state._set_value(
                                        WindowHeatings.HeatingState.OFF, measured=captured_at
                                    )
                        if (
                            vehicle.window_heatings is not None
                            and vehicle.window_heatings.commands is not None
                            and not vehicle.window_heatings.commands.contains_command("start-stop")
                        ):
                            start_stop_command = WindowHeatingStartStopCommand(parent=vehicle.window_heatings.commands)
                            start_stop_command._add_on_set_hook(
                                self.__on_window_heating_start_stop
                            )  # pylint: disable=protected-access
                            start_stop_command.enabled = True
                            vehicle.window_heatings.commands.add_command(start_stop_command)
                        log_extra_keys(
                            LOG_API,
                            "windowHeatingStatus",
                            window_heating_status,
                            {"carCapturedTimestamp", "windowHeatingStatus"},
                        )

                log_extra_keys(
                    LOG_API,
                    "climatisation",
                    data["climatisation"],
                    {"climatisationStatus", "climatisationSettings", "windowHeatingStatus"},
                )

            # Process climatisationTimers data
            if "climatisationTimers" in data and data["climatisationTimers"] is not None:
                if (
                    "climatisationTimersStatus" in data["climatisationTimers"]
                    and data["climatisationTimers"]["climatisationTimersStatus"] is not None
                ):
                    if (
                        "value" in data["climatisationTimers"]["climatisationTimersStatus"]
                        and data["climatisationTimers"]["climatisationTimersStatus"]["value"] is not None
                    ):
                        timers_status = data["climatisationTimers"]["climatisationTimersStatus"]["value"]
                        if "carCapturedTimestamp" not in timers_status or timers_status["carCapturedTimestamp"] is None:
                            LOG.warning("Could not fetch climatisation timers, carCapturedTimestamp missing")
                        else:
                            captured_at: datetime = robust_time_parse(timers_status["carCapturedTimestamp"])
                            self._update_online_tracking(vehicle=vehicle, last_measurement=captured_at)
                            if "timers" in timers_status and timers_status["timers"] is not None:
                                # Ensure we have an AudiClimatization object with timers
                                if not isinstance(vehicle.climatization, AudiClimatization):
                                    vehicle.climatization = AudiClimatization(origin=vehicle.climatization)

                                # Update timer data
                                vehicle.climatization.timers.update_timers(timers_status["timers"], captured_at)
                                LOG.debug("Updated %d climatisation timers for vehicle %s", len(timers_status["timers"]), vin)

                                log_extra_keys(
                                    LOG_API,
                                    "climatisationTimers",
                                    timers_status,
                                    {"carCapturedTimestamp", "timers"},
                                )

            departure_timers_job = data.get("departureTimers")
            if isinstance(departure_timers_job, dict):
                # The A6 e-tron (PPE) reports its climate timers here as climatisationTimersStatus
                # (UTC startTime / startDateTime); other cars may use departureTimersStatus.
                for status_key, api_path in (
                    ("climatisationTimersStatus", "climatisation/timers"),
                    ("departureTimersStatus", "departure/timers"),
                ):
                    departure_timers_status = departure_timers_job.get(status_key)
                    if isinstance(departure_timers_status, dict) and isinstance(departure_timers_status.get("value"), dict):
                        if "timers" in departure_timers_status["value"]:
                            self._apply_departure_timers(vehicle, departure_timers_status["value"], api_path)
                            break

            if "charging" in data and data["charging"] is not None:
                if not isinstance(vehicle, AudiElectricVehicle):
                    LOG.debug("Promoting %s to AudiElectricVehicle object for %s", vehicle.__class__.__name__, vin)
                    vehicle = AudiElectricVehicle(garage=self.car_connectivity.garage, origin=vehicle)
                    self.car_connectivity.garage.replace_vehicle(vin, vehicle)
                if (
                    vehicle.charging is not None
                    and vehicle.charging.commands is not None
                    and not vehicle.charging.commands.contains_command("start-stop")
                ):
                    start_stop_command = ChargingStartStopCommand(parent=vehicle.charging.commands)
                    start_stop_command._add_on_set_hook(self.__on_charging_start_stop)  # pylint: disable=protected-access
                    start_stop_command.enabled = True
                    vehicle.charging.commands.add_command(start_stop_command)
                if "chargingStatus" in data["charging"] and data["charging"]["chargingStatus"] is not None:
                    if (
                        "value" in data["charging"]["chargingStatus"]
                        and data["charging"]["chargingStatus"]["value"] is not None
                    ):
                        charging_status = data["charging"]["chargingStatus"]["value"]
                        if "carCapturedTimestamp" not in charging_status or charging_status["carCapturedTimestamp"] is None:
                            raise APIError("Could not fetch vehicle status, carCapturedTimestamp missing")
                        captured_at: datetime = robust_time_parse(charging_status["carCapturedTimestamp"])
                        self._update_online_tracking(vehicle=vehicle, last_measurement=captured_at)
                        if "chargingState" in charging_status and charging_status["chargingState"] is not None:
                            if charging_status["chargingState"] in [item.value for item in AudiCharging.AudiChargingState]:
                                audi_charging_state = AudiCharging.AudiChargingState(charging_status["chargingState"])
                                charging_state: Charging.ChargingState = mapping_audi_charging_state[audi_charging_state]
                            else:
                                LOG_API.info(
                                    "Unkown charging state %s not in %s",
                                    charging_status["chargingState"],
                                    str(AudiCharging.AudiChargingState),
                                )
                                charging_state = Charging.ChargingState.UNKNOWN

                            # pylint: disable-next=protected-access
                            vehicle.charging.state._set_value(value=charging_state, measured=captured_at)
                        else:
                            vehicle.charging.state._set_value(None, measured=captured_at)  # pylint: disable=protected-access
                        if "chargeType" in charging_status and charging_status["chargeType"] is not None:
                            if charging_status["chargeType"] in [item.value for item in Charging.ChargingType]:
                                vehicle.charging.type._set_value(
                                    value=Charging.ChargingType(
                                        charging_status["chargeType"]
                                    ),  # pylint: disable=protected-access
                                    measured=captured_at,
                                )
                            else:
                                LOG_API.debug("Unknown charge type %s, using UNKNOWN", charging_status["chargeType"])
                                vehicle.charging.type._set_value(
                                    Charging.ChargingType.UNKNOWN, measured=captured_at
                                )  # pylint: disable=protected-access
                        else:
                            vehicle.charging.type._set_value(None, measured=captured_at)  # pylint: disable=protected-access

                        # Handle chargeMode (new field from API)
                        if "chargeMode" in charging_status and charging_status["chargeMode"] is not None:
                            charge_mode = charging_status["chargeMode"]
                            LOG_API.debug("Found chargeMode: %s", charge_mode)
                            # You could store this in a custom attribute if needed
                            # For now, we just log it for debugging
                        if "chargePower_kW" in charging_status and charging_status["chargePower_kW"] is not None:
                            vehicle.charging.power._set_value(
                                value=charging_status["chargePower_kW"],  # pylint: disable=protected-access
                                measured=captured_at,
                                unit=Power.KW,
                            )
                        else:
                            vehicle.charging.power._set_value(None, measured=captured_at)  # pylint: disable=protected-access
                        if "chargeRate_kmph" in charging_status and charging_status["chargeRate_kmph"] is not None:
                            vehicle.charging.rate._set_value(
                                value=charging_status["chargeRate_kmph"],  # pylint: disable=protected-access
                                measured=captured_at,
                                unit=Speed.KMH,
                            )
                        else:
                            vehicle.charging.rate._set_value(None, measured=captured_at)  # pylint: disable=protected-access
                        if (
                            "remainingChargingTimeToComplete_min" in charging_status
                            and charging_status["remainingChargingTimeToComplete_min"] is not None
                        ):
                            remaining_duration: timedelta = timedelta(
                                minutes=charging_status["remainingChargingTimeToComplete_min"]
                            )
                            estimated_date_reached: datetime = captured_at + remaining_duration
                            estimated_date_reached = estimated_date_reached.replace(second=0, microsecond=0)
                            vehicle.charging.estimated_date_reached._set_value(
                                value=estimated_date_reached, measured=captured_at  # pylint: disable=protected-access
                            )
                        else:
                            vehicle.charging.estimated_date_reached._set_value(
                                None, measured=captured_at
                            )  # pylint: disable=protected-access
                        log_extra_keys(
                            LOG_API,
                            "chargingStatus",
                            charging_status,
                            {
                                "chargingStatus",
                                "carCapturedTimestamp",
                                "chargingState",
                                "chargePower_kW",
                                "chargeRate_kmph",
                                "remainingChargingTimeToComplete_min",
                                "chargeType",
                                "chargeMode",
                            },
                        )
                if "batteryStatus" in data["charging"] and data["charging"]["batteryStatus"] is not None:
                    battery_status = data["charging"]["batteryStatus"].get("value")
                    if battery_status is not None:
                        self._apply_battery_status(vehicle, battery_status)
                if "chargingSettings" in data["charging"] and data["charging"]["chargingSettings"] is not None:
                    if (
                        "value" in data["charging"]["chargingSettings"]
                        and data["charging"]["chargingSettings"]["value"] is not None
                    ):
                        charging_settings = data["charging"]["chargingSettings"]["value"]
                        if (
                            "carCapturedTimestamp" not in charging_settings
                            or charging_settings["carCapturedTimestamp"] is None
                        ):
                            raise APIError("Could not fetch vehicle status, carCapturedTimestamp missing")
                        captured_at: datetime = robust_time_parse(charging_settings["carCapturedTimestamp"])
                        self._update_online_tracking(vehicle=vehicle, last_measurement=captured_at)
                        if (
                            "maxChargeCurrentAC_A" in charging_settings
                            and charging_settings["maxChargeCurrentAC_A"] is not None
                        ):
                            if isinstance(vehicle.charging.settings, AudiCharging.Settings):
                                vehicle.charging.settings.max_current_in_ampere = True
                            else:
                                raise ValueError("Charging settings not of type AudiCharging.Settings")
                            vehicle.charging.settings.maximum_current.minimum = 6.0
                            vehicle.charging.settings.maximum_current.maximum = 32.0
                            vehicle.charging.settings.maximum_current.precision = 1.0
                            # pylint: disable-next=protected-access
                            vehicle.charging.settings.maximum_current._add_on_set_hook(self.__on_charging_settings_change)
                            vehicle.charging.settings.maximum_current._is_changeable = True  # pylint: disable=protected-access
                            vehicle.charging.settings.maximum_current._set_value(
                                charging_settings["maxChargeCurrentAC_A"],  # pylint: disable=protected-access
                                measured=captured_at,
                            )
                        elif "maxChargeCurrentAC" in charging_settings and charging_settings["maxChargeCurrentAC"] is not None:
                            if isinstance(vehicle.charging.settings, AudiCharging.Settings):
                                vehicle.charging.settings.max_current_in_ampere = False
                            else:
                                raise ValueError("Charging settings not of type AudiCharging.Settings")
                            vehicle.charging.settings.maximum_current.minimum = 6.0
                            vehicle.charging.settings.maximum_current.maximum = 16.0
                            vehicle.charging.settings.maximum_current.precision = 1.0
                            # pylint: disable-next=protected-access
                            vehicle.charging.settings.maximum_current._add_on_set_hook(self.__on_charging_settings_change)
                            vehicle.charging.settings.maximum_current._is_changeable = True  # pylint: disable=protected-access
                            if charging_settings["maxChargeCurrentAC"] == "maximum":
                                vehicle.charging.settings.maximum_current._set_value(
                                    16.0, measured=captured_at  # pylint: disable=protected-access
                                )
                            elif charging_settings["maxChargeCurrentAC"] == "reduced":
                                vehicle.charging.settings.maximum_current._set_value(
                                    6.0, measured=captured_at  # pylint: disable=protected-access
                                )
                            else:
                                LOG_API.info("Unknown max charge current %s", charging_settings["maxChargeCurrentAC"])
                                vehicle.charging.settings.maximum_current._set_value(
                                    None, measured=captured_at
                                )  # pylint: disable=protected-access
                        else:
                            vehicle.charging.settings.maximum_current._set_value(
                                None, measured=captured_at
                            )  # pylint: disable=protected-access
                        if (
                            "autoUnlockPlugWhenChargedAC" in charging_settings
                            and charging_settings["autoUnlockPlugWhenChargedAC"] is not None
                        ):
                            # pylint: disable-next=protected-access
                            vehicle.charging.settings.auto_unlock._add_on_set_hook(self.__on_charging_settings_change)
                            vehicle.charging.settings.auto_unlock._is_changeable = True  # pylint: disable=protected-access
                            if charging_settings["autoUnlockPlugWhenChargedAC"] == "on":
                                vehicle.charging.settings.auto_unlock._set_value(
                                    True, measured=captured_at  # pylint: disable=protected-access
                                )
                            elif charging_settings["autoUnlockPlugWhenChargedAC"] == "off":
                                vehicle.charging.settings.auto_unlock._set_value(
                                    False, measured=captured_at  # pylint: disable=protected-access
                                )
                            else:
                                LOG_API.info(
                                    "Unknown auto unlock plug when charged %s",
                                    charging_settings["autoUnlockPlugWhenChargedAC"],
                                )
                                vehicle.charging.settings.auto_unlock._set_value(
                                    None, measured=captured_at
                                )  # pylint: disable=protected-access
                        else:
                            vehicle.charging.settings.auto_unlock._set_value(
                                None, measured=captured_at
                            )  # pylint: disable=protected-access
                        if "targetSOC_pct" in charging_settings and charging_settings["targetSOC_pct"] is not None:
                            vehicle.charging.settings.target_level.minimum = 50.0
                            vehicle.charging.settings.target_level.maximum = 100.0
                            vehicle.charging.settings.target_level.precision = 10.0
                            # pylint: disable-next=protected-access
                            vehicle.charging.settings.target_level._add_on_set_hook(self.__on_charging_settings_change)
                            vehicle.charging.settings.target_level._is_changeable = True  # pylint: disable=protected-access
                            vehicle.charging.settings.target_level._set_value(
                                charging_settings["targetSOC_pct"], measured=captured_at  # pylint: disable=protected-access
                            )
                        else:
                            vehicle.charging.settings.target_level._set_value(
                                None, measured=captured_at
                            )  # pylint: disable=protected-access
                        log_extra_keys(
                            LOG_API,
                            "chargingSettings",
                            charging_settings,
                            {
                                "carCapturedTimestamp",
                                "maxChargeCurrentAC_A",
                                "maxChargeCurrentAC",
                                "autoUnlockPlugWhenChargedAC",
                                "targetSOC_pct",
                            },
                        )
                else:
                    vehicle.charging.settings.maximum_current._set_value(None)  # pylint: disable=protected-access
                    vehicle.charging.settings.auto_unlock._set_value(None)  # pylint: disable=protected-access
                    vehicle.charging.settings.target_level._set_value(None)  # pylint: disable=protected-access

                if "plugStatus" in data["charging"] and data["charging"]["plugStatus"] is not None:
                    if "value" in data["charging"]["plugStatus"] and data["charging"]["plugStatus"]["value"] is not None:
                        plug_status = data["charging"]["plugStatus"]["value"]
                        if "carCapturedTimestamp" not in plug_status or plug_status["carCapturedTimestamp"] is None:
                            raise APIError("Could not fetch vehicle status, carCapturedTimestamp missing")
                        captured_at: datetime = robust_time_parse(plug_status["carCapturedTimestamp"])
                        self._update_online_tracking(vehicle=vehicle, last_measurement=captured_at)
                        if "plugConnectionState" in plug_status and plug_status["plugConnectionState"] is not None:
                            if plug_status["plugConnectionState"] in [
                                item.value for item in ChargingConnector.ChargingConnectorConnectionState
                            ]:
                                plug_state: ChargingConnector.ChargingConnectorConnectionState = (
                                    ChargingConnector.ChargingConnectorConnectionState(plug_status["plugConnectionState"])
                                )
                            else:
                                LOG_API.info(
                                    "Unknown plug connection state %s not in %s",
                                    plug_status["plugConnectionState"],
                                    str(ChargingConnector.ChargingConnectorConnectionState),
                                )
                                plug_state = ChargingConnector.ChargingConnectorConnectionState.UNKNOWN
                            vehicle.charging.connector.connection_state._set_value(
                                value=plug_state, measured=captured_at  # pylint: disable=protected-access
                            )
                        else:
                            vehicle.charging.connector.connection_state._set_value(None)  # pylint: disable=protected-access
                        if "plugLockState" in plug_status and plug_status["plugLockState"] is not None:
                            if plug_status["plugLockState"] in [
                                item.value for item in ChargingConnector.ChargingConnectorLockState
                            ]:
                                plug_lock_state: ChargingConnector.ChargingConnectorLockState = (
                                    ChargingConnector.ChargingConnectorLockState(plug_status["plugLockState"])
                                )
                            else:
                                LOG_API.info(
                                    "Unknown plug lock state %s not in %s",
                                    plug_status["plugLockState"],
                                    str(ChargingConnector.ChargingConnectorLockState),
                                )
                                plug_lock_state = ChargingConnector.ChargingConnectorLockState.UNKNOWN
                            vehicle.charging.connector.lock_state._set_value(
                                value=plug_lock_state, measured=captured_at  # pylint: disable=protected-access
                            )
                        else:
                            vehicle.charging.connector.lock_state._set_value(None)  # pylint: disable=protected-access
                        if "externalPower" in plug_status and plug_status["externalPower"] is not None:
                            # Map new API values to existing enum values
                            external_power_mapping = {
                                "ready": ChargingConnector.ExternalPower.AVAILABLE,
                                "active": ChargingConnector.ExternalPower.ACTIVE,
                                "available": ChargingConnector.ExternalPower.AVAILABLE,
                                "unavailable": ChargingConnector.ExternalPower.UNAVAILABLE,
                                "invalid": ChargingConnector.ExternalPower.INVALID,
                                "unsupported": ChargingConnector.ExternalPower.UNSUPPORTED,
                            }

                            api_value = plug_status["externalPower"]
                            if api_value in external_power_mapping:
                                external_power = external_power_mapping[api_value]
                            elif api_value in [item.value for item in ChargingConnector.ExternalPower]:
                                external_power = ChargingConnector.ExternalPower(api_value)
                            else:
                                LOG_API.debug(
                                    "Unknown external power %s not in %s, using UNKNOWN",
                                    api_value,
                                    str(ChargingConnector.ExternalPower),
                                )
                                external_power = ChargingConnector.ExternalPower.UNKNOWN
                            vehicle.charging.connector.external_power._set_value(
                                value=external_power, measured=captured_at  # pylint: disable=protected-access
                            )
                        else:
                            vehicle.charging.connector.external_power._set_value(None)  # pylint: disable=protected-access

                        # Handle ledColor (new field from API)
                        if "ledColor" in plug_status and plug_status["ledColor"] is not None:
                            led_color = plug_status["ledColor"]
                            LOG_API.debug("Found LED color: %s", led_color)
                            # Store LED color information for future use
                            # This could be stored in a custom attribute if needed in the future

                        log_extra_keys(
                            LOG_API,
                            "plugStatus",
                            plug_status,
                            {"carCapturedTimestamp", "plugConnectionState", "plugLockState", "externalPower", "ledColor"},
                        )
            if "vehicleHealthInspection" in data and data["vehicleHealthInspection"] is not None:
                if (
                    "maintenanceStatus" in data["vehicleHealthInspection"]
                    and data["vehicleHealthInspection"]["maintenanceStatus"] is not None
                ):
                    if (
                        "value" in data["vehicleHealthInspection"]["maintenanceStatus"]
                        and data["vehicleHealthInspection"]["maintenanceStatus"]["value"] is not None
                    ):
                        maintenance_status = data["vehicleHealthInspection"]["maintenanceStatus"]["value"]
                        if (
                            "carCapturedTimestamp" not in maintenance_status
                            or maintenance_status["carCapturedTimestamp"] is None
                        ):
                            raise APIError("Could not fetch vehicle status, carCapturedTimestamp missing")
                        captured_at: datetime = robust_time_parse(maintenance_status["carCapturedTimestamp"])
                        self._update_online_tracking(vehicle=vehicle, last_measurement=captured_at)
                        if "inspectionDue_days" in maintenance_status and maintenance_status["inspectionDue_days"] is not None:
                            inspection_due: timedelta = timedelta(days=maintenance_status["inspectionDue_days"])
                            inspection_date: datetime = captured_at + inspection_due
                            inspection_date = inspection_date.replace(hour=0, minute=0, second=0, microsecond=0)
                            vehicle.maintenance.inspection_due_at._set_value(
                                value=inspection_date, measured=captured_at
                            )  # pylint: disable=protected-access
                        else:
                            vehicle.maintenance.inspection_due_at._set_value(None)  # pylint: disable=protected-access
                        if "inspectionDue_km" in maintenance_status and maintenance_status["inspectionDue_km"] is not None:
                            # pylint: disable-next=protected-access
                            vehicle.maintenance.inspection_due_after._set_value(
                                value=maintenance_status["inspectionDue_km"], measured=captured_at, unit=Length.KM
                            )
                            vehicle.maintenance.inspection_due_after.precision = 1
                        else:
                            vehicle.maintenance.inspection_due_after._set_value(None)  # pylint: disable=protected-access
                        if "oilServiceDue_days" in maintenance_status and maintenance_status["oilServiceDue_days"] is not None:
                            oil_service_due: timedelta = timedelta(days=maintenance_status["oilServiceDue_days"])
                            oil_service_date: datetime = captured_at + oil_service_due
                            oil_service_date = oil_service_date.replace(hour=0, minute=0, second=0, microsecond=0)
                            vehicle.maintenance.oil_service_due_at._set_value(
                                value=oil_service_date, measured=captured_at
                            )  # pylint: disable=protected-access
                        else:
                            vehicle.maintenance.oil_service_due_at._set_value(None)  # pylint: disable=protected-access
                        if "oilServiceDue_km" in maintenance_status and maintenance_status["oilServiceDue_km"] is not None:
                            # pylint: disable-next=protected-access
                            vehicle.maintenance.oil_service_due_after._set_value(
                                value=maintenance_status["oilServiceDue_km"], measured=captured_at, unit=Length.KM
                            )
                            vehicle.maintenance.oil_service_due_after.precision = 1
                        else:
                            vehicle.maintenance.oil_service_due_after._set_value(None)  # pylint: disable=protected-access
                        if (
                            "mileage_km" in maintenance_status
                            and maintenance_status["mileage_km"] is not None
                            and not vehicle.odometer.enabled
                            and vehicle.odometer is None
                        ):
                            # pylint: disable-next=protected-access
                            vehicle.odometer._set_value(
                                value=maintenance_status["mileage_km"], measured=captured_at, unit=Length.KM
                            )
                            vehicle.odometer.precision = 1

                        log_extra_keys(
                            LOG_API,
                            "maintenanceStatus",
                            maintenance_status,
                            {
                                "carCapturedTimestamp",
                                "inspectionDue_days",
                                "inspectionDue_km",
                                "oilServiceDue_days",
                                "oilServiceDue_km",
                                "mileage_km",
                            },
                        )
                log_extra_keys(LOG_API, "vehicleHealthInspection", data["vehicleHealthInspection"], {"maintenanceStatus"})
            if "readiness" in data and data["readiness"] is not None:
                if "readinessStatus" in data["readiness"] and data["readiness"]["readinessStatus"] is not None:
                    readiness_status = data["readiness"]["readinessStatus"]
                    if "value" in readiness_status and readiness_status["value"] is not None:
                        readiness_status = readiness_status["value"]
                        if "connectionState" in readiness_status and readiness_status["connectionState"] is not None:
                            if (
                                "isOnline" in readiness_status["connectionState"]
                                and readiness_status["connectionState"]["isOnline"] is not None
                            ):
                                if readiness_status["connectionState"]["isOnline"] is True:
                                    vehicle.connection_state._set_value(
                                        GenericVehicle.ConnectionState.REACHABLE
                                    )  # pylint: disable=protected-access
                                else:
                                    vehicle.connection_state._set_value(
                                        GenericVehicle.ConnectionState.OFFLINE
                                    )  # pylint: disable=protected-access
                            else:
                                vehicle.connection_state._set_value(None)  # pylint: disable=protected-access
                            if (
                                "isActive" in readiness_status["connectionState"]
                                and readiness_status["connectionState"]["isActive"] is not None
                            ):
                                vehicle.is_active._set_value(
                                    readiness_status["connectionState"]["isActive"]
                                )  # pylint: disable=protected-access
                            else:
                                vehicle.is_active._set_value(None)  # pylint: disable=protected-access
                            log_extra_keys(
                                LOG_API, "connectionState", readiness_status["connectionState"], {"isOnline", "isActive"}
                            )
                        log_extra_keys(LOG_API, "readinessStatus", readiness_status, {"connectionState"})
            log_extra_keys(
                LOG_API,
                "selectivestatus",
                data,
                {
                    "measurements",
                    "access",
                    "vehicleLights",
                    "climatisation",
                    "vehicleHealthInspection",
                    "charging",
                    "readiness",
                    "fuelStatus",
                    "climatisationTimers",
                },
            )

    def _process_vehicle_status_data_lenient(self, vehicle: AudiVehicle, data: Dict[str, Any]) -> None:
        """Process vehicle status data with lenient timestamp handling - log warnings instead of failing"""
        vin = vehicle.vin.value
        if vin is None:
            return

        LOG.info("Processing vehicle data in lenient mode for %s", vin)

        # Just process basic data that we can extract without strict timestamp requirements
        try:
            # Extract basic information that doesn't require timestamps
            if "readiness" in data and data["readiness"] is not None:
                if "readinessStatus" in data["readiness"] and data["readiness"]["readinessStatus"] is not None:
                    readiness_status = data["readiness"]["readinessStatus"]
                    if "value" in readiness_status and readiness_status["value"] is not None:
                        readiness_status = readiness_status["value"]
                        if "connectionState" in readiness_status and readiness_status["connectionState"] is not None:
                            if (
                                "isOnline" in readiness_status["connectionState"]
                                and readiness_status["connectionState"]["isOnline"] is not None
                            ):
                                if readiness_status["connectionState"]["isOnline"] is True:
                                    vehicle.connection_state._set_value(
                                        GenericVehicle.ConnectionState.REACHABLE
                                    )  # pylint: disable=protected-access
                                else:
                                    vehicle.connection_state._set_value(
                                        GenericVehicle.ConnectionState.OFFLINE
                                    )  # pylint: disable=protected-access

            LOG.info("Successfully processed basic data for %s in lenient mode", vin)

        except Exception as e:
            LOG.warning("Even lenient processing failed for %s: %s", vin, e)
            # Set some basic defaults
            vehicle.connection_state._set_value(GenericVehicle.ConnectionState.UNKNOWN)  # pylint: disable=protected-access

    def fetch_parking_position(self, vehicle: AudiVehicle) -> None:
        """
        Fetches the parking position of the given Audi vehicle and updates the vehicle's position attributes.

        Args:
            vehicle (AudiVehicle): The Audi vehicle object whose parking position is to be fetched.

        Raises:
            ValueError: If the vehicle's VIN is None.
            APIError: If the fetched data does not contain 'carCapturedTimestamp' or it is None.

        Updates:
            vehicle.position.latitude: The latitude of the vehicle's parking position.
            vehicle.position.longitude: The longitude of the vehicle's parking position.
        """
        vin = vehicle.vin.value
        if vin is None:
            raise ValueError("vehicle.vin cannot be None")
        url: str = f"https://emea.bff.cariad.digital/vehicle/v1/vehicles/{vin}/parkingposition"
        # The parking position is optional data from a flaky upstream: it answers 404 when the
        # position is unknown and 5xx ("Bad Gateway", flagged retryable by the backend itself)
        # while the upstream is unavailable. Tolerate both, otherwise a transient gateway error
        # aborts the whole update cycle - including decide_state() and any remaining vehicles.
        data: Dict[str, Any] | None = self._fetch_data(
            url,
            self.session,
            allow_empty=True,
            allow_http_error=True,
            allowed_errors=[
                requests.codes["not_found"],
                requests.codes["bad_gateway"],
                requests.codes["service_unavailable"],
                requests.codes["gateway_timeout"],
            ],
        )
        if data is not None and "data" in data and data["data"] is not None:
            if "carCapturedTimestamp" not in data["data"] or data["data"]["carCapturedTimestamp"] is None:
                raise APIError("Could not fetch vehicle status, carCapturedTimestamp missing")
            captured_at: datetime = robust_time_parse(data["data"]["carCapturedTimestamp"])
            self._update_online_tracking(vehicle=vehicle, last_measurement=captured_at)

            if (
                "lat" in data["data"]
                and data["data"]["lat"] is not None
                and "lon" in data["data"]
                and data["data"]["lon"] is not None
            ):
                vehicle.position.latitude._set_value(
                    data["data"]["lat"], measured=captured_at
                )  # pylint: disable=protected-access
                vehicle.position.latitude.precision = 0.000001
                vehicle.position.longitude._set_value(
                    data["data"]["lon"], measured=captured_at
                )  # pylint: disable=protected-access
                vehicle.position.longitude.precision = 0.000001
                vehicle.position.position_type._set_value(
                    Position.PositionType.PARKING, measured=captured_at
                )  # pylint: disable=protected-access
            else:
                vehicle.position.latitude._set_value(None)  # pylint: disable=protected-access
                vehicle.position.longitude._set_value(None)  # pylint: disable=protected-access
                vehicle.position.position_type._set_value(None)  # pylint: disable=protected-access
        else:
            vehicle.position.latitude._set_value(None)  # pylint: disable=protected-access
            vehicle.position.longitude._set_value(None)  # pylint: disable=protected-access
            vehicle.position.position_type._set_value(None)  # pylint: disable=protected-access

    def fetch_vehicle_images(self, vehicle: AudiVehicle) -> None:
        """
        Fetches vehicle images from the Audi owners manual API.

        This method:
        1. Calls /web/rdw/start with VIN to get authentication tokens (using curl to bypass WAF)
        2. Extracts web_access_token from Set-Cookie headers
        3. Uses the token to call /rdw/res/v1/imagesurl
        4. Stores the image URLs in vehicle.rawAPI.vehicle_images

        Note: Uses curl subprocess to avoid WAF TLS fingerprint detection.
        WAF enforces ~60s cooldown between requests.

        Args:
            vehicle (AudiVehicle): The Audi vehicle object whose images are to be fetched.

        Raises:
            ValueError: If the vehicle's VIN is None.
        """
        vin = vehicle.vin.value
        if vin is None:
            raise ValueError("vehicle.vin cannot be None")

        # Check WAF cooldown (60 seconds between requests)
        if hasattr(self, "_last_owners_manual_request"):
            elapsed = time.time() - self._last_owners_manual_request
            if elapsed < 60:
                LOG.debug("WAF cooldown active for owners manual API (%.0fs remaining), skipping vehicle images", 60 - elapsed)
                return

        try:
            # Step 1: Get authentication token using curl (bypasses Python TLS fingerprint detection)
            start_url = f"https://ownersmanual.audi.com/web/rdw/start?vin={vin}&language=de_DE"

            LOG.debug("Fetching owners manual token for VIN %s (using curl)", vin)

            curl_cmd = [
                "curl",
                "-i",
                "-L",
                "--max-time",
                "10",
                "-A",
                "Mozilla/5.0 (X11; Linux x86_64; rv:143.0) Gecko/20100101 Firefox/143.0",
                start_url,
            ]

            result = subprocess.run(curl_cmd, capture_output=True, text=True, timeout=15, check=False)
            self._last_owners_manual_request = time.time()

            # Check for WAF challenge in response
            if "x-amzn-waf-action: challenge" in result.stdout.lower():
                LOG.info("AWS WAF challenge detected for owners manual API (VIN: %s)", vin)
                LOG.info(
                    "Vehicle images require browser access or cooldown period - visit https://ownersmanual.audi.com manually"
                )
                return

            # Extract web_access_token from Set-Cookie header
            token_match = re.search(r"set-cookie:\s*web_access_token=([^;]+)", result.stdout, re.IGNORECASE)

            if not token_match:
                LOG.warning("Could not retrieve owners manual token for VIN %s", vin)
                LOG.debug("curl exit code: %s, stdout length: %s", result.returncode, len(result.stdout))
                return

            web_access_token = token_match.group(1)

            LOG.debug("Successfully retrieved owners manual token for VIN %s (%s chars)", vin, len(web_access_token))

            # Step 2: Fetch image URLs using the token (back to requests library, token is valid)
            images_url = "https://ownersmanual.audi.com/rdw/res/v1/imagesurl"
            image_headers = {
                "Accept": "application/json, text/plain, */*",
                "User-Agent": "Mozilla/5.0 (X11; Linux x86_64; rv:143.0) Gecko/20100101 Firefox/143.0",
                "Accept-Language": "en-US,en;q=0.9",
                "Authorization": f"Bearer {web_access_token}",
                "x-language": "de_DE",
                "Referer": "https://ownersmanual.audi.com/app/rdw/?language=de_DE",
            }

            LOG.debug("Fetching vehicle images for VIN %s", vin)

            # Use requests for this call (token auth, not cookie-based)
            images_response = requests.get(images_url, headers=image_headers, timeout=10)

            if images_response.status_code == requests.codes["ok"]:
                images_data = images_response.json()

                # Store in vehicle's rawAPI
                vehicle.rawAPI.vehicle_images._set_value(images_data)  # pylint: disable=protected-access

                # Extract URLs and download actual images
                if "urlResult" in images_data:
                    image_urls = {
                        item["config"]: item["url"] for item in images_data["urlResult"] if "config" in item and "url" in item
                    }

                    LOG.info("Successfully fetched %s vehicle image URLs for VIN %s", len(image_urls), vin)
                    LOG.debug("Available image configs: %s", ", ".join(image_urls.keys()))

                    # Download and store actual images if PIL is available
                    if SUPPORT_IMAGES:
                        downloaded_count = 0

                        for config, url in image_urls.items():
                            try:
                                # Download the WebP image
                                img_response = requests.get(url, timeout=10, stream=True)
                                if img_response.status_code == 200:
                                    # Open as PIL Image
                                    img = Image.open(img_response.raw)

                                    # Store in framework's images object
                                    if config not in vehicle.images.images:
                                        from carconnectivity.attributes import ImageAttribute

                                        vehicle.images.images[config] = ImageAttribute(
                                            name=config,
                                            parent=vehicle.images,
                                            value=img,
                                            tags={"connector_custom", "owners_manual"},
                                        )
                                    else:
                                        vehicle.images.images[config]._set_value(img)  # pylint: disable=protected-access

                                    downloaded_count += 1
                                else:
                                    LOG.debug("Failed to download image %s: HTTP %s", config, img_response.status_code)
                            except Exception as e:
                                import traceback

                                LOG.debug("Error downloading image %s: %s\n%s", config, e, traceback.format_exc())

                        # Set car_picture alias: prefer first exterior (abo2n*) image, fallback to any
                        car_picture_config = None
                        # First try: find first image starting with abo2n (exterior images)
                        for config in sorted(image_urls.keys()):
                            if config.startswith("abo2n") and config in vehicle.images.images:
                                car_picture_config = config
                                break

                        # Fallback: use first available image if no abo2n found
                        if car_picture_config is None and vehicle.images.images:
                            car_picture_config = next(iter(sorted(vehicle.images.images.keys())))

                        # Create car_picture as a new ImageAttribute (not just a reference)
                        if car_picture_config and car_picture_config in vehicle.images.images:
                            source_image = vehicle.images.images[car_picture_config]
                            vehicle.images.images["car_picture"] = ImageAttribute(
                                name="car_picture",
                                parent=vehicle.images,
                                value=source_image.value,
                                tags={"connector_custom", "owners_manual", "primary"},
                            )
                            LOG.info("Set car_picture alias to %s", car_picture_config)

                        LOG.info(
                            "Successfully downloaded %s/%s vehicle images for VIN %s", downloaded_count, len(image_urls), vin
                        )
                    else:
                        # PIL not available - skip image downloads
                        LOG.warning("PIL/Pillow not available, skipping image downloads for VIN %s", vin)
                else:
                    LOG.warning("No urlResult found in images response for VIN %s", vin)
            else:
                LOG.warning("Failed to fetch vehicle images for VIN %s: HTTP %s", vin, images_response.status_code)

        except Exception as e:
            LOG.warning("Error fetching vehicle images for VIN %s: %s", vin, e)

    def _update_online_tracking(self, vehicle: AudiVehicle, last_measurement: Optional[datetime]) -> None:
        if last_measurement is not None and (vehicle.last_measurement is None or last_measurement > vehicle.last_measurement):
            if (last_measurement + self.online_timeout) > datetime.now(tz=timezone.utc):
                rest_timeout: timedelta = (last_measurement + self.online_timeout) - datetime.now(tz=timezone.utc)
                # Only set to online if the timeout is greater than 60 seconds
                if rest_timeout.total_seconds() > 60:
                    LOG.info("Vehicle %s is online", vehicle.vin.value)
                    vehicle.connection_state._set_value(
                        GenericVehicle.ConnectionState.ONLINE
                    )  # pylint: disable=protected-access
                    if vehicle.online_timeout_timer is not None:
                        vehicle.online_timeout_timer.cancel()
                    rest_timeout = (last_measurement + self.online_timeout) - datetime.now(tz=timezone.utc)
                    vehicle.online_timeout_timer = threading.Timer(
                        rest_timeout.total_seconds(), self._set_vehicle_offline, args=[vehicle]
                    )
                    # daemon: a pending offline timer must not keep the process alive on shutdown
                    vehicle.online_timeout_timer.daemon = True
                    vehicle.online_timeout_timer.start()
            vehicle.last_measurement = last_measurement

    def _set_vehicle_offline(self, vehicle: AudiVehicle) -> None:
        last_online_measurement: Optional[datetime] = vehicle.last_measurement
        # The car goes offline approximatly 2 minutes after the last measurement
        if last_online_measurement is not None:
            last_online_measurement += timedelta(seconds=120)
        vehicle.connection_state._set_value(
            vehicle.official_connection_state, measured=last_online_measurement
        )  # pylint: disable=protected-access
        vehicle.online_timeout_timer = None
        if vehicle.official_connection_state is not None:
            LOG.info("Vehicle %s went from online to %s", vehicle.vin.value, vehicle.official_connection_state.value)

    def _record_elapsed(self, elapsed: timedelta) -> None:
        """
        Records the elapsed time.

        Args:
            elapsed (timedelta): The elapsed time to record.
        """
        self._elapsed.append(elapsed)

    def _fetch_data(
        self, url, session, force=False, allow_empty=False, allow_http_error=False, allowed_errors=None, headers=None
    ) -> Optional[Dict[str, Any]]:  # noqa: C901
        data: Optional[Dict[str, Any]] = None
        cache_date: Optional[datetime] = None
        if not force and (self.active_config["max_age"] is not None and session.cache is not None and url in session.cache):
            data, cache_date_string = session.cache[url]
            cache_date = datetime.fromisoformat(cache_date_string)
            # Reuse a cached response only within the current cycle. Across cycles it
            # answered every refresh inside max_age (update button, refresh after a
            # command, even a regular poll after such a refresh) with stale data.
            cycle_started = self._cycle_started
            if cycle_started is not None and cache_date < cycle_started:
                data = None
        if (
            data is None
            or self.active_config["max_age"] is None
            or (cache_date is not None and cache_date < (datetime.utcnow() - timedelta(seconds=self.active_config["max_age"])))
        ):
            try:
                LOG.debug("Making HTTP GET request to %s", url)
                status_response: requests.Response = session.get(url, allow_redirects=False, headers=headers)
                LOG.debug(
                    "Received response for %s: status=%s elapsed=%s",
                    url,
                    status_response.status_code,
                    getattr(status_response, "elapsed", None),
                )
                self._record_elapsed(status_response.elapsed)
                if status_response.status_code in (requests.codes["ok"], requests.codes["multiple_status"]):
                    data = status_response.json()
                    # Log raw API response for debugging
                    LOG_RAW_API.debug("RAW API RESPONSE for %s: %s", url, json.dumps(data, indent=2, default=str))
                    # Store raw API response in vehicle rawAPI object if applicable
                    self._store_raw_api_response(url, data)
                    if session.cache is not None:
                        session.cache[url] = (data, str(datetime.utcnow()))
                elif status_response.status_code == requests.codes["no_content"] and allow_empty:
                    data = None
                elif status_response.status_code == requests.codes["too_many_requests"]:
                    raise TooManyRequestsError(
                        "Could not fetch data due to too many requests from your account. "
                        f"Status Code was: {status_response.status_code}"
                    )
                elif status_response.status_code == requests.codes["unauthorized"]:
                    LOG.info("Server asks for new authorization")
                    session.login()
                    status_response = session.get(url, allow_redirects=False)

                    if status_response.status_code in (requests.codes["ok"], requests.codes["multiple_status"]):
                        data = status_response.json()
                        # Log raw API response for debugging
                        LOG_RAW_API.debug(
                            "RAW API RESPONSE for %s (after re-auth): %s", url, json.dumps(data, indent=2, default=str)
                        )
                        # Store raw API response in vehicle rawAPI object if applicable
                        self._store_raw_api_response(url, data)
                        if session.cache is not None:
                            session.cache[url] = (data, str(datetime.utcnow()))
                    elif not allow_http_error or (
                        allowed_errors is not None and status_response.status_code not in allowed_errors
                    ):
                        raise RetrievalError(
                            "Still failing after re-authorization: " + describe_http_error(url, status_response)
                        )
                elif not allow_http_error or (
                    allowed_errors is not None and status_response.status_code not in allowed_errors
                ):
                    raise RetrievalError(describe_http_error(url, status_response))
            except requests.exceptions.ConnectionError as connection_error:
                raise RetrievalError(
                    f"Could not reach Audi server for {describe_endpoint(url)} (network/DNS problem): {connection_error}"
                ) from connection_error
            except requests.exceptions.ChunkedEncodingError as chunked_encoding_error:
                raise RetrievalError(
                    f"Audi server dropped the connection mid-response for {describe_endpoint(url)}: {chunked_encoding_error}"
                ) from chunked_encoding_error
            except requests.exceptions.ReadTimeout as timeout_error:
                raise RetrievalError(
                    f"Audi server did not answer in time for {describe_endpoint(url)}: {timeout_error}"
                ) from timeout_error
            except requests.exceptions.RetryError as retry_error:
                raise RetrievalError(
                    f"Audi server kept failing after retries for {describe_endpoint(url)}: {retry_error}"
                ) from retry_error
            except requests.exceptions.JSONDecodeError as json_error:
                if allow_empty:
                    data = None
                else:
                    raise RetrievalError(
                        f"Audi server sent an unreadable (non-JSON) response for {describe_endpoint(url)}: {json_error}"
                    ) from json_error
        return data

    def get_version(self) -> str:
        return __version__

    def get_type(self) -> str:
        return "carconnectivity-connector-audi"

    def _store_raw_api_response(self, url: str, data: Dict[str, Any]) -> None:
        """
        Store raw API response data in vehicle rawAPI objects for external access.

        Args:
            url: The API endpoint URL
            data: The raw JSON response data
        """
        try:
            # Extract VIN from URL if present
            vin_match = None
            if "/vehicles/" in url:
                # Extract VIN from URLs like /vehicles/{VIN}/selectivestatus
                parts = url.split("/vehicles/")
                if len(parts) > 1:
                    vin_part = parts[1].split("/")[0]
                    if len(vin_part) == 17:  # VIN is 17 characters
                        vin_match = vin_part

            # Determine endpoint type and store data
            if "vehicle/v1/vehicles" in url and "/selectivestatus" in url and vin_match:
                # Selective status endpoint
                vehicle = self.car_connectivity.garage.get_vehicle(vin_match)
                if vehicle and hasattr(vehicle, "rawAPI"):
                    vehicle.rawAPI.selectivestatus._set_value(data)  # pylint: disable=protected-access

            elif "vehicle/v1/vehicles" in url and "/parkingposition" in url and vin_match:
                # Parking position endpoint
                vehicle = self.car_connectivity.garage.get_vehicle(vin_match)
                if vehicle and hasattr(vehicle, "rawAPI"):
                    vehicle.rawAPI.parkingposition._set_value(data)  # pylint: disable=protected-access

            elif "vehicle/v1/vehicles" in url and not vin_match:
                # Vehicle list endpoint - store at garage level only
                if hasattr(self.car_connectivity.garage, "rawAPI"):
                    self.car_connectivity.garage.rawAPI.vehicles._set_value(data)  # pylint: disable=protected-access

            elif vin_match and any(
                endpoint in url for endpoint in ["/renders", "/images", "/media", "vehicle-images", "vehicle-image"]
            ):
                # Vehicle images endpoint (various possible paths)
                vehicle = self.car_connectivity.garage.get_vehicle(vin_match)
                if vehicle and hasattr(vehicle, "rawAPI"):
                    vehicle.rawAPI.vehicle_images._set_value(data)  # pylint: disable=protected-access

        except Exception as e:
            LOG.debug("Could not store raw API response for %s: %s", url, e)

    @_refresh_afterwards("climatisation settings")
    def __on_air_conditioning_settings_change(self, attribute: GenericAttribute, value: Any) -> Any:
        """
        Callback for the climatization setting change.
        """
        if (
            attribute.parent is None
            or not isinstance(attribute.parent, AudiClimatization.Settings)
            or attribute.parent.parent is None
            or attribute.parent.parent.parent is None
            or not isinstance(attribute.parent.parent.parent, AudiVehicle)
        ):
            raise SetterError("Object hierarchy is not as expected")
        settings: AudiClimatization.Settings = attribute.parent
        vehicle: AudiVehicle = attribute.parent.parent.parent
        vin: Optional[str] = vehicle.vin.value
        if vin is None:
            raise SetterError("VIN in object hierarchy missing")
        setting_dict = {}
        if settings.target_temperature.enabled and settings.target_temperature.value is not None:
            # Round target temperature to nearest 0.5
            # Check if the attribute changed is the target_temperature attribute
            precision: float = (
                settings.target_temperature.precision if settings.target_temperature.precision is not None else 0.5
            )
            if isinstance(attribute, TemperatureAttribute) and attribute.id == "target_temperature":
                value = round(value / precision) * precision
                setting_dict["targetTemperature"] = value
            else:
                setting_dict["targetTemperature"] = round(settings.target_temperature.value / precision) * precision
            if settings.unit_in_car == Temperature.C:
                setting_dict["targetTemperatureUnit"] = "celsius"
            elif settings.target_temperature.unit == Temperature.F:
                setting_dict["targetTemperatureUnit"] = "farenheit"
            else:
                setting_dict["targetTemperatureUnit"] = "celsius"
        if isinstance(attribute, BooleanAttribute) and attribute.id == "climatisation_without_external_power":
            setting_dict["climatisationWithoutExternalPower"] = value
        elif (
            settings.climatization_without_external_power.enabled
            and settings.climatization_without_external_power.value is not None
        ):
            setting_dict["climatisationWithoutExternalPower"] = settings.climatization_without_external_power.value
        if isinstance(attribute, BooleanAttribute) and attribute.id == "climatization_at_unlock":
            setting_dict["climatizationAtUnlock"] = value
        elif settings.climatization_at_unlock.enabled and settings.climatization_at_unlock.value is not None:
            setting_dict["climatizationAtUnlock"] = settings.climatization_at_unlock.value
        if isinstance(attribute, BooleanAttribute) and attribute.id == "window_heating":
            setting_dict["windowHeatingEnabled"] = value
        elif settings.window_heating.enabled and settings.window_heating.value is not None:
            setting_dict["windowHeatingEnabled"] = settings.window_heating.value
        if isinstance(attribute, BooleanAttribute) and attribute.id == "front_zone_left_enabled":
            setting_dict["zoneFrontLeftEnabled"] = value
        elif settings.front_zone_left_enabled.enabled and settings.front_zone_left_enabled.value is not None:
            setting_dict["zoneFrontLeftEnabled"] = settings.front_zone_left_enabled.value
        if isinstance(attribute, BooleanAttribute) and attribute.id == "front_zone_right_enabled":
            setting_dict["zoneFrontRightEnabled"] = value
        elif settings.front_zone_right_enabled.enabled and settings.front_zone_right_enabled.value is not None:
            setting_dict["zoneFrontRightEnabled"] = settings.front_zone_right_enabled.value
        if isinstance(attribute, BooleanAttribute) and attribute.id == "rear_zone_left_enabled":
            setting_dict["zoneRearLeftEnabled"] = value
        elif settings.rear_zone_left_enabled.enabled and settings.rear_zone_left_enabled.value is not None:
            setting_dict["zoneRearLeftEnabled"] = settings.rear_zone_left_enabled.value
        if isinstance(attribute, BooleanAttribute) and attribute.id == "rear_zone_right_enabled":
            setting_dict["zoneRearRightEnabled"] = value
        elif settings.rear_zone_right_enabled.enabled and settings.rear_zone_right_enabled.value is not None:
            setting_dict["zoneRearRightEnabled"] = settings.rear_zone_right_enabled.value

        url: str = f"https://emea.bff.cariad.digital/vehicle/v1/vehicles/{vin}/climatisation/settings"
        try:
            settings_response: requests.Response = self.session.put(url, data=json.dumps(setting_dict), allow_redirects=True)
            if settings_response.status_code != requests.codes["ok"]:
                LOG.error("Could not set climatization settings (%s)", settings_response.status_code)
                raise SetterError(f"Could not set value ({settings_response.status_code})")
        except requests.exceptions.ConnectionError as connection_error:
            raise SetterError(
                f"Connection error: {connection_error}."
                " If this happens frequently, please check if other applications communicate with the Audi server."
            ) from connection_error
        except requests.exceptions.ChunkedEncodingError as chunked_encoding_error:
            raise SetterError(f"Error: {chunked_encoding_error}") from chunked_encoding_error
        except requests.exceptions.ReadTimeout as timeout_error:
            raise SetterError(f"Timeout during read: {timeout_error}") from timeout_error
        except requests.exceptions.RetryError as retry_error:
            raise SetterError(f"Retrying failed: {retry_error}") from retry_error
        return value

    @_refresh_afterwards("climatisation")
    def __on_air_conditioning_start_stop(
        self, start_stop_command: ClimatizationStartStopCommand, command_arguments: Union[str, Dict[str, Any]]
    ) -> Union[str, Dict[str, Any]]:
        if (
            start_stop_command.parent is None
            or start_stop_command.parent.parent is None
            or start_stop_command.parent.parent.parent is None
            or not isinstance(start_stop_command.parent.parent.parent, AudiVehicle)
        ):
            raise CommandError("Object hierarchy is not as expected")
        if not isinstance(command_arguments, dict):
            raise CommandError("Command arguments are not a dictionary")
        vehicle: AudiVehicle = start_stop_command.parent.parent.parent
        vin: Optional[str] = vehicle.vin.value
        if vin is None:
            raise CommandError("VIN in object hierarchy missing")
        if "command" not in command_arguments:
            raise CommandError("Command argument missing")
        command_dict = {}
        command_str: Optional[str] = None
        if command_arguments["command"] == ClimatizationStartStopCommand.Command.START:
            command_str = "start"
            if vehicle.climatization.settings is None:
                raise CommandError(
                    "Could not control climatisation, there are no climatisation settings for the vehicle available."
                )
            precision: float = 0.5
            if "target_temperature" in command_arguments:
                # Round target temperature to nearest 0.5
                command_dict["targetTemperature"] = round(command_arguments["target_temperature"] / precision) * precision
            elif (
                vehicle.climatization.settings.target_temperature is not None
                and vehicle.climatization.settings.target_temperature.enabled
                and vehicle.climatization.settings.target_temperature.value is not None
            ):
                if vehicle.climatization.settings.target_temperature.precision is not None:
                    precision: float = vehicle.climatization.settings.target_temperature.precision
                if (
                    isinstance(vehicle.climatization.settings, AudiClimatization.Settings)
                    and vehicle.climatization.settings.unit_in_car is not None
                ):
                    temperature_value: Optional[float] = vehicle.climatization.settings.target_temperature.temperature_in(
                        vehicle.climatization.settings.unit_in_car
                    )
                else:
                    temperature_value = vehicle.climatization.settings.target_temperature.value
                if temperature_value is not None:
                    command_dict["targetTemperature"] = round(temperature_value / precision) * precision
            if "target_temperature_unit" in command_arguments:
                if command_arguments["target_temperature_unit"] == Temperature.C:
                    command_dict["targetTemperatureUnit"] = "celsius"
                elif command_arguments["target_temperature_unit"] == Temperature.F:
                    command_dict["targetTemperatureUnit"] = "farenheit"
                else:
                    command_dict["targetTemperatureUnit"] = "celsius"
            elif (
                isinstance(vehicle.climatization.settings, AudiClimatization.Settings)
                and vehicle.climatization.settings.unit_in_car == Temperature.C
            ):
                command_dict["targetTemperatureUnit"] = "celsius"
            elif (
                isinstance(vehicle.climatization.settings, AudiClimatization.Settings)
                and vehicle.climatization.settings.unit_in_car == Temperature.F
            ):
                command_dict["targetTemperatureUnit"] = "farenheit"
            else:
                command_dict["targetTemperatureUnit"] = "celsius"

            if (
                vehicle.climatization.settings.climatization_without_external_power is not None
                and vehicle.climatization.settings.climatization_without_external_power.enabled
            ):
                command_dict["climatisationWithoutExternalPower"] = (
                    vehicle.climatization.settings.climatization_without_external_power.value
                )
            if (
                vehicle.climatization.settings.window_heating is not None
                and vehicle.climatization.settings.window_heating.enabled
            ):
                command_dict["windowHeatingEnabled"] = vehicle.climatization.settings.window_heating.value
            if (
                vehicle.climatization.settings.climatization_at_unlock is not None
                and vehicle.climatization.settings.climatization_at_unlock.enabled
            ):
                command_dict["climatizationAtUnlock"] = vehicle.climatization.settings.climatization_at_unlock.value
            if isinstance(vehicle.climatization.settings, AudiClimatization.Settings):
                if (
                    vehicle.climatization.settings.front_zone_left_enabled is not None
                    and vehicle.climatization.settings.front_zone_left_enabled.enabled
                ):
                    command_dict["zoneFrontLeftEnabled"] = vehicle.climatization.settings.front_zone_left_enabled.value
                if (
                    vehicle.climatization.settings.front_zone_right_enabled is not None
                    and vehicle.climatization.settings.front_zone_right_enabled.enabled
                ):
                    command_dict["zoneFrontRightEnabled"] = vehicle.climatization.settings.front_zone_right_enabled.value
                if (
                    vehicle.climatization.settings.rear_zone_left_enabled is not None
                    and vehicle.climatization.settings.rear_zone_left_enabled.enabled
                ):
                    command_dict["zoneRearLeftEnabled"] = vehicle.climatization.settings.rear_zone_left_enabled.value
                if (
                    vehicle.climatization.settings.rear_zone_right_enabled is not None
                    and vehicle.climatization.settings.rear_zone_right_enabled.enabled
                ):
                    command_dict["zoneRearRightEnabled"] = vehicle.climatization.settings.rear_zone_right_enabled.value
            if (
                vehicle.climatization.settings.heater_source is not None
                and vehicle.climatization.settings.heater_source.enabled
            ):
                command_dict["heaterSource"] = vehicle.climatization.settings.heater_source.value
        elif command_arguments["command"] == ClimatizationStartStopCommand.Command.STOP:
            command_str = "stop"
        else:
            raise CommandError(f'Unknown command {command_arguments["command"]}')

        url: str = f"https://emea.bff.cariad.digital/vehicle/v1/vehicles/{vin}/climatisation/{command_str}"
        try:
            command_response: requests.Response = self.session.post(url, data=json.dumps(command_dict), allow_redirects=True)
            if command_response.status_code != requests.codes["ok"]:
                LOG.error(
                    "Could not start/stop air conditioning (%s: %s)", command_response.status_code, command_response.text
                )
                raise CommandError(
                    f"Could not start/stop air conditioning ({command_response.status_code}: {command_response.text})"
                )
        except requests.exceptions.ConnectionError as connection_error:
            raise CommandError(
                f"Connection error: {connection_error}."
                " If this happens frequently, please check if other applications communicate with the Audi server."
            ) from connection_error
        except requests.exceptions.ChunkedEncodingError as chunked_encoding_error:
            raise CommandError(f"Error: {chunked_encoding_error}") from chunked_encoding_error
        except requests.exceptions.ReadTimeout as timeout_error:
            raise CommandError(f"Timeout during read: {timeout_error}") from timeout_error
        except requests.exceptions.RetryError as retry_error:
            raise CommandError(f"Retrying failed: {retry_error}") from retry_error
        return command_arguments

    def _on_departure_timers_set(self, attribute: GenericAttribute, value: Any) -> Any:
        """
        Write timers: ``value`` is a JSON timer object or list of them, each replacing the timer with its id.

        The full merged list is PUT, as the backend expects. The published value is left unchanged here; the
        car's own report (after the refresh) is what updates it, so MQTT never shows timers the car did not take.
        """
        departure_timers = attribute.parent
        climatization = departure_timers.parent if departure_timers is not None else None
        vehicle = climatization.parent if climatization is not None else None
        if not isinstance(departure_timers, AudiClimatization.DepartureTimers) or not isinstance(vehicle, AudiVehicle):
            raise SetterError("Object hierarchy is not as expected")
        vin: Optional[str] = vehicle.vin.value
        if vin is None:
            raise SetterError("VIN in object hierarchy missing")
        timers = merge_timer_update(attribute.value, value)
        api_path = getattr(departure_timers, "api_path", "climatisation/timers")
        url = f"https://emea.bff.cariad.digital/vehicle/v1/vehicles/{vin}/{api_path}"
        body = json.dumps({"timers": timers})
        LOG.info("Setting climatisation timers for %s: PUT %s %s", vin, api_path, body)
        try:
            response: requests.Response = self.session.put(url, data=body, allow_redirects=True)
        except requests.exceptions.ConnectionError as connection_error:
            raise SetterError(f"Connection error: {connection_error}") from connection_error
        except requests.exceptions.ChunkedEncodingError as chunked_encoding_error:
            raise SetterError(f"Error: {chunked_encoding_error}") from chunked_encoding_error
        except requests.exceptions.ReadTimeout as timeout_error:
            raise SetterError(f"Timeout during read: {timeout_error}") from timeout_error
        except requests.exceptions.RetryError as retry_error:
            raise SetterError(f"Retrying failed: {retry_error}") from retry_error
        LOG.info("Climatisation timers PUT for %s answered %s: %s", vin, response.status_code, response.text[:500])
        if response.status_code not in (200, 202, 204, 207):
            raise SetterError(f"Could not set climatisation timers ({response.status_code}: {response.text[:200]})")
        # The backend does not list a timer write as a running request and the car's first report after it
        # still carries the old timers (~7s; the new ones follow ~40s after the PUT): keep refreshing until
        # the car reports the timers that were sent.
        requested = {timer["id"]: timer for timer in parse_timer_update(value)}  # only the timers that were sent
        self._command_started("climatisation timers", settled_check=lambda: timers_applied(attribute.value, requested))
        return attribute.value

    def _apply_departure_timers(
        self, vehicle: GenericVehicle, status: Dict[str, Any], api_path: str = "climatisation/timers"
    ) -> None:
        """
        Store the ``departureTimers`` job's timer list as raw JSON on the climatization object.

        The list is logged at INFO whenever it changes. The attribute is writable: a JSON timer object (or a list
        of them) written to it replaces the timers with the same ids and the full list is PUT to ``api_path``.
        """
        vin = vehicle.vin.value
        if status.get("carCapturedTimestamp") is None:
            LOG.warning("Could not fetch departure timers for %s, carCapturedTimestamp missing", vin)
            return
        captured_at: datetime = robust_time_parse(status["carCapturedTimestamp"])
        self._update_online_tracking(vehicle=vehicle, last_measurement=captured_at)
        if not isinstance(vehicle.climatization, AudiClimatization):
            vehicle.climatization = AudiClimatization(origin=vehicle.climatization)
        raw = json.dumps(status.get("timers"), sort_keys=True)
        departure_timers = vehicle.climatization.departure_timers
        departure_timers.api_path = api_path
        attribute = departure_timers.raw_data
        # Writable before the first value: the MQTT plugin subscribes the _writetopic when the attribute is enabled.
        attribute._add_on_set_hook(self._on_departure_timers_set)  # pylint: disable=protected-access
        attribute._is_changeable = True  # pylint: disable=protected-access
        if attribute.value != raw:
            LOG.info("Departure timers for %s (captured %s): %s", vin, captured_at.isoformat(), raw)
        attribute._set_value(value=raw, measured=captured_at)  # pylint: disable=protected-access
        log_extra_keys(LOG_API, "departureTimers", status, {"carCapturedTimestamp", "timers"})

    def _apply_battery_status(self, vehicle: GenericVehicle, battery_status: Dict[str, Any]) -> None:
        """
        Apply ``charging.batteryStatus`` to the electric drive's level and range.

        While the car charges, the backend refreshes only this block's timestamp: the SoC
        inside ``fuelStatus.rangeStatus`` / ``measurements.fuelLevelStatus`` keeps the
        carCapturedTimestamp of the moment the car was parked, so those values are
        discarded as older than what is already stored and the level stays frozen.
        """
        if not isinstance(vehicle, AudiElectricVehicle):
            return
        if battery_status.get("carCapturedTimestamp") is None:
            return
        captured_at: datetime = robust_time_parse(battery_status["carCapturedTimestamp"])
        self._update_online_tracking(vehicle=vehicle, last_measurement=captured_at)
        electric_drive: Optional[ElectricDrive] = vehicle.get_electric_drive()
        if electric_drive is None:
            return
        if battery_status.get("currentSOC_pct") is not None:
            # pylint: disable-next=protected-access
            electric_drive.level._set_value(value=battery_status["currentSOC_pct"], measured=captured_at)
            electric_drive.level.precision = 1
        if battery_status.get("cruisingRangeElectric_km") is not None:
            # pylint: disable-next=protected-access
            electric_drive.range._set_value(
                value=battery_status["cruisingRangeElectric_km"], measured=captured_at, unit=Length.KM
            )
            electric_drive.range.precision = 1
        log_extra_keys(
            LOG_API,
            "batteryStatus",
            battery_status,
            {"carCapturedTimestamp", "currentSOC_pct", "cruisingRangeElectric_km", "navigationTargetSOC_pct"},
        )

    @_refresh_afterwards("")
    def __on_wake_sleep(
        self, wake_sleep_command: WakeSleepCommand, command_arguments: Union[str, Dict[str, Any]]
    ) -> Union[str, Dict[str, Any]]:
        if (
            wake_sleep_command.parent is None
            or wake_sleep_command.parent.parent is None
            or not isinstance(wake_sleep_command.parent.parent, GenericVehicle)
        ):
            raise CommandError("Object hierarchy is not as expected")
        if not isinstance(command_arguments, dict):
            raise CommandError("Command arguments are not a dictionary")
        vehicle: GenericVehicle = wake_sleep_command.parent.parent
        vin: Optional[str] = vehicle.vin.value
        if vin is None:
            raise CommandError("VIN in object hierarchy missing")
        if "command" not in command_arguments:
            raise CommandError("Command argument missing")
        if command_arguments["command"] == WakeSleepCommand.Command.WAKE:
            url = f"https://emea.bff.cariad.digital/vehicle/v1/vehicles/{vin}/vehiclewakeuptrigger"

            try:
                command_response: requests.Response = self.session.post(url, data="{}", allow_redirects=True)
                if command_response.status_code not in (requests.codes["ok"], requests.codes["no_content"]):
                    LOG.error("Could not execute wake command (%s: %s)", command_response.status_code, command_response.text)
                    raise CommandError(
                        f"Could not execute wake command ({command_response.status_code}: {command_response.text})"
                    )
            except requests.exceptions.ConnectionError as connection_error:
                raise CommandError(
                    f"Connection error: {connection_error}."
                    " If this happens frequently, please check if other applications communicate with the Audi server."
                ) from connection_error
            except requests.exceptions.ChunkedEncodingError as chunked_encoding_error:
                raise CommandError(f"Error: {chunked_encoding_error}") from chunked_encoding_error
            except requests.exceptions.ReadTimeout as timeout_error:
                raise CommandError(f"Timeout during read: {timeout_error}") from timeout_error
            except requests.exceptions.RetryError as retry_error:
                raise CommandError(f"Retrying failed: {retry_error}") from retry_error
        elif command_arguments["command"] == WakeSleepCommand.Command.SLEEP:
            raise CommandError("Sleep command not supported by vehicle. Vehicle will put itself to sleep")
        else:
            raise CommandError(f'Unknown command {command_arguments["command"]}')
        return command_arguments

    def __on_honk_flash(
        self, honk_flash_command: HonkAndFlashCommand, command_arguments: Union[str, Dict[str, Any]]
    ) -> Union[str, Dict[str, Any]]:
        if (
            honk_flash_command.parent is None
            or honk_flash_command.parent.parent is None
            or not isinstance(honk_flash_command.parent.parent, GenericVehicle)
        ):
            raise CommandError("Object hierarchy is not as expected")
        if not isinstance(command_arguments, dict):
            raise CommandError("Command arguments are not a dictionary")
        vehicle: GenericVehicle = honk_flash_command.parent.parent
        vin: Optional[str] = vehicle.vin.value
        if vin is None:
            raise CommandError("VIN in object hierarchy missing")
        if "command" not in command_arguments:
            raise CommandError("Command argument missing")
        command_dict = {}
        if command_arguments["command"] in [HonkAndFlashCommand.Command.FLASH, HonkAndFlashCommand.Command.HONK_AND_FLASH]:
            if "duration" in command_arguments:
                command_dict["duration_s"] = command_arguments["duration"]
            else:
                command_dict["duration_s"] = 10
            command_dict["mode"] = command_arguments["command"].value
            command_dict["userPosition"] = {}
            if (
                vehicle.position is None
                or vehicle.position.latitude is None
                or vehicle.position.longitude is None
                or vehicle.position.latitude.value is None
                or vehicle.position.longitude.value is None
                or not vehicle.position.latitude.enabled
                or not vehicle.position.longitude.enabled
            ):
                raise CommandError("Can only execute honk and flash commands if vehicle position is known")
            command_dict["userPosition"]["latitude"] = vehicle.position.latitude.value
            command_dict["userPosition"]["longitude"] = vehicle.position.longitude.value

            url = f"https://emea.bff.cariad.digital/vehicle/v1/vehicles/{vin}/honkandflash"
            try:
                command_response: requests.Response = self.session.post(
                    url, data=json.dumps(command_dict), allow_redirects=True
                )
                if command_response.status_code not in (requests.codes["ok"], requests.codes["no_content"]):
                    LOG.error(
                        "Could not execute honk or flash command (%s: %s)", command_response.status_code, command_response.text
                    )
                    raise CommandError(
                        f"Could not execute honk or flash command ({command_response.status_code}: {command_response.text})"
                    )
            except requests.exceptions.ConnectionError as connection_error:
                raise CommandError(
                    f"Connection error: {connection_error}."
                    " If this happens frequently, please check if other applications communicate with the Audi server."
                ) from connection_error
            except requests.exceptions.ChunkedEncodingError as chunked_encoding_error:
                raise CommandError(f"Error: {chunked_encoding_error}") from chunked_encoding_error
            except requests.exceptions.ReadTimeout as timeout_error:
                raise CommandError(f"Timeout during read: {timeout_error}") from timeout_error
            except requests.exceptions.RetryError as retry_error:
                raise CommandError(f"Retrying failed: {retry_error}") from retry_error
            else:
                raise CommandError(f'Unknown command {command_arguments["command"]}')
        return command_arguments

    @_refresh_afterwards("")
    def __on_lock_unlock(
        self, lock_unlock_command: LockUnlockCommand, command_arguments: Union[str, Dict[str, Any]]
    ) -> Union[str, Dict[str, Any]]:
        if (
            lock_unlock_command.parent is None
            or lock_unlock_command.parent.parent is None
            or lock_unlock_command.parent.parent.parent is None
            or not isinstance(lock_unlock_command.parent.parent.parent, GenericVehicle)
        ):
            raise CommandError("Object hierarchy is not as expected")
        if not isinstance(command_arguments, dict):
            raise SetterError("Command arguments are not a dictionary")
        vehicle: GenericVehicle = lock_unlock_command.parent.parent.parent
        vin: Optional[str] = vehicle.vin.value
        if vin is None:
            raise CommandError("VIN in object hierarchy missing")
        if "command" not in command_arguments:
            raise CommandError("Command argument missing")
        command_dict = {}
        if "spin" in command_arguments:
            command_dict["spin"] = command_arguments["spin"]
        else:
            if self.active_config["spin"] is None:
                raise CommandError("S-PIN is missing, please add S-PIN to your configuration or .netrc file")
            command_dict["spin"] = self.active_config["spin"]
        if command_arguments["command"] == LockUnlockCommand.Command.LOCK:
            url = f"https://emea.bff.cariad.digital/vehicle/v1/vehicles/{vin}/access/lock"
        elif command_arguments["command"] == LockUnlockCommand.Command.UNLOCK:
            url = f"https://emea.bff.cariad.digital/vehicle/v1/vehicles/{vin}/access/unlock"
        else:
            raise CommandError(f'Unknown command {command_arguments["command"]}')
        try:
            command_response: requests.Response = self.session.post(url, data=json.dumps(command_dict), allow_redirects=True)
            if command_response.status_code != requests.codes["ok"]:
                LOG.error("Could not execute locking command (%s: %s)", command_response.status_code, command_response.text)
                raise CommandError(
                    f"Could not execute locking command ({command_response.status_code}: {command_response.text})"
                )
        except requests.exceptions.ConnectionError as connection_error:
            raise CommandError(
                f"Connection error: {connection_error}."
                " If this happens frequently, please check if other applications communicate with the Audi server."
            ) from connection_error
        except requests.exceptions.ChunkedEncodingError as chunked_encoding_error:
            raise CommandError(f"Error: {chunked_encoding_error}") from chunked_encoding_error
        except requests.exceptions.ReadTimeout as timeout_error:
            raise CommandError(f"Timeout during read: {timeout_error}") from timeout_error
        except requests.exceptions.RetryError as retry_error:
            raise CommandError(f"Retrying failed: {retry_error}") from retry_error
        return command_arguments

    def __on_spin(
        self, spin_command: SpinCommand, command_arguments: Union[str, Dict[str, Any]]
    ) -> Union[str, Dict[str, Any]]:
        del spin_command
        if not isinstance(command_arguments, dict):
            raise CommandError("Command arguments are not a dictionary")
        if "command" not in command_arguments:
            raise CommandError("Command argument missing")
        command_dict = {}
        if self.active_config["spin"] is None:
            raise CommandError("S-PIN is missing, please add S-PIN to your configuration or .netrc file")
        if "spin" in command_arguments:
            command_dict["spin"] = command_arguments["spin"]
        else:
            if self.active_config["spin"] is None or self.active_config["spin"] == "":
                raise CommandError("S-PIN is missing, please add S-PIN to your configuration or .netrc file")
            command_dict["spin"] = self.active_config["spin"]
        if command_arguments["command"] == SpinCommand.Command.VERIFY:
            url = "https://emea.bff.cariad.digital/vehicle/v1/spin/verify"
        else:
            raise CommandError(f'Unknown command {command_arguments["command"]}')
        try:
            command_response: requests.Response = self.session.post(url, data=json.dumps(command_dict), allow_redirects=True)
            if command_response.status_code != requests.codes["no_content"]:
                LOG.error("Could not execute spin command (%s: %s)", command_response.status_code, command_response.text)
                raise CommandError(f"Could not execute spin command ({command_response.status_code}: {command_response.text})")
            else:
                LOG.info("Spin verify command executed successfully")
        except requests.exceptions.ConnectionError as connection_error:
            raise CommandError(
                f"Connection error: {connection_error}."
                " If this happens frequently, please check if other applications communicate with the Audi server."
            ) from connection_error
        except requests.exceptions.ChunkedEncodingError as chunked_encoding_error:
            raise CommandError(f"Error: {chunked_encoding_error}") from chunked_encoding_error
        except requests.exceptions.ReadTimeout as timeout_error:
            raise CommandError(f"Timeout during read: {timeout_error}") from timeout_error
        except requests.exceptions.RetryError as retry_error:
            raise CommandError(f"Retrying failed: {retry_error}") from retry_error
        return command_arguments

    @_refresh_afterwards("charging")
    def __on_charging_start_stop(
        self, start_stop_command: ChargingStartStopCommand, command_arguments: Union[str, Dict[str, Any]]
    ) -> Union[str, Dict[str, Any]]:
        if (
            start_stop_command.parent is None
            or start_stop_command.parent.parent is None
            or start_stop_command.parent.parent.parent is None
            or not isinstance(start_stop_command.parent.parent.parent, AudiVehicle)
        ):
            raise CommandError("Object hierarchy is not as expected")
        if not isinstance(command_arguments, dict):
            raise CommandError("Command arguments are not a dictionary")
        vehicle: AudiVehicle = start_stop_command.parent.parent.parent
        vin: Optional[str] = vehicle.vin.value
        if vin is None:
            raise CommandError("VIN in object hierarchy missing")
        if "command" not in command_arguments:
            raise CommandError("Command argument missing")
        try:
            if command_arguments["command"] == ChargingStartStopCommand.Command.START:
                url = f"https://emea.bff.cariad.digital/vehicle/v1/vehicles/{vin}/charging/start"
                command_response: requests.Response = self.session.post(url, data="{}", allow_redirects=True)
            elif command_arguments["command"] == ChargingStartStopCommand.Command.STOP:
                url = f"https://emea.bff.cariad.digital/vehicle/v1/vehicles/{vin}/charging/stop"
                command_response: requests.Response = self.session.post(url, data="{}", allow_redirects=True)
            else:
                raise CommandError(f'Unknown command {command_arguments["command"]}')

            if command_response.status_code != requests.codes["ok"]:
                LOG.error("Could not start/stop charging (%s: %s)", command_response.status_code, command_response.text)
                raise CommandError(f"Could not start/stop charging ({command_response.status_code}: {command_response.text})")
        except requests.exceptions.ConnectionError as connection_error:
            raise CommandError(
                f"Connection error: {connection_error}."
                " If this happens frequently, please check if other applications communicate with the Audi server."
            ) from connection_error
        except requests.exceptions.ChunkedEncodingError as chunked_encoding_error:
            raise CommandError(f"Error: {chunked_encoding_error}") from chunked_encoding_error
        except requests.exceptions.ReadTimeout as timeout_error:
            raise CommandError(f"Timeout during read: {timeout_error}") from timeout_error
        except requests.exceptions.RetryError as retry_error:
            raise CommandError(f"Retrying failed: {retry_error}") from retry_error
        return command_arguments

    @_refresh_afterwards("charging settings")
    def __on_charging_settings_change(self, attribute: GenericAttribute, value: Any) -> Any:
        """
        Callback for the charging setting change.
        """
        if (
            attribute.parent is None
            or not isinstance(attribute.parent, AudiCharging.Settings)
            or attribute.parent.parent is None
            or attribute.parent.parent.parent is None
            or not isinstance(attribute.parent.parent.parent, AudiVehicle)
        ):
            raise SetterError("Object hierarchy is not as expected")
        settings: AudiCharging.Settings = attribute.parent
        vehicle: AudiVehicle = attribute.parent.parent.parent
        vin: Optional[str] = vehicle.vin.value
        if vin is None:
            raise SetterError("VIN in object hierarchy missing")
        setting_dict = {}
        precision: float = settings.maximum_current.precision if settings.maximum_current.precision is not None else 1.0
        if isinstance(attribute, CurrentAttribute) and attribute.id == "maximum_current":
            value = round(value / precision) * precision
            if settings.max_current_in_ampere:
                if value < 5.0:
                    raise SetterError("Maximum current must be greater than 5 amps")
                if value < 10.0:
                    setting_dict["maxChargeCurrentAC_A"] = 5
                    value = 5.0
                elif value < 13.0:
                    setting_dict["maxChargeCurrentAC_A"] = 10
                    value = 10.0
                elif value < 32.0:
                    setting_dict["maxChargeCurrentAC_A"] = 13
                    value = 13.0
                elif value == 32.0:
                    setting_dict["maxChargeCurrentAC_A"] = 32
                    value = 32.0
                else:
                    raise SetterError("Maximum current must be less than 32 amps")
            else:
                if value < 6:
                    raise SetterError("Maximum current must be greater than 6 amps")
                if value < 16:
                    setting_dict["maxChargeCurrentAC"] = "reduced"
                    value = 6.0
                else:
                    setting_dict["maxChargeCurrentAC"] = "maximum"
                    value = 16.0
        elif settings.maximum_current.enabled and settings.maximum_current.value is not None:
            if settings.max_current_in_ampere:
                setting_dict["maxChargeCurrentAC_A"] = round(settings.maximum_current.value / precision) * precision
            else:
                if settings.maximum_current.value < 6:
                    raise SetterError("Maximum current must be greater than 6 amps")
                if settings.maximum_current.value < 16:
                    setting_dict["maxChargeCurrentAC"] = "reduced"
                    settings.maximum_current.value = 6.0
                else:
                    setting_dict["maxChargeCurrentAC"] = "maximum"
                    settings.maximum_current.value = 16.0
        if isinstance(attribute, BooleanAttribute) and attribute.id == "auto_unlock":
            setting_dict["autoUnlockPlugWhenChargedAC"] = "on" if value else "off"
        elif settings.auto_unlock.enabled and settings.auto_unlock.value is not None:
            setting_dict["autoUnlockPlugWhenChargedAC"] = "on" if settings.auto_unlock.value else "off"
        precision: float = settings.target_level.precision if settings.target_level.precision is not None else 10.0
        if isinstance(attribute, LevelAttribute) and attribute.id == "target_level":
            value = round(value / precision) * precision
            setting_dict["targetSOC_pct"] = value
        elif settings.target_level.enabled and settings.target_level.value is not None:
            setting_dict["targetSOC_pct"] = round(settings.target_level.value / precision) * precision

        url: str = f"https://emea.bff.cariad.digital/vehicle/v1/vehicles/{vin}/charging/settings"
        try:
            settings_response: requests.Response = self.session.put(url, data=json.dumps(setting_dict), allow_redirects=True)
            if settings_response.status_code != requests.codes["ok"]:
                LOG.error("Could not set charging settings (%s)", settings_response.status_code)
                raise SetterError(f"Could not set value ({settings_response.status_code})")
        except requests.exceptions.ConnectionError as connection_error:
            raise SetterError(
                f"Connection error: {connection_error}."
                " If this happens frequently, please check if other applications communicate with the Audi server."
            ) from connection_error
        except requests.exceptions.ChunkedEncodingError as chunked_encoding_error:
            raise SetterError(f"Error: {chunked_encoding_error}") from chunked_encoding_error
        except requests.exceptions.ReadTimeout as timeout_error:
            raise SetterError(f"Timeout during read: {timeout_error}") from timeout_error
        except requests.exceptions.RetryError as retry_error:
            raise SetterError(f"Retrying failed: {retry_error}") from retry_error
        return value

    @_refresh_afterwards("window heating")
    def __on_window_heating_start_stop(
        self, start_stop_command: WindowHeatingStartStopCommand, command_arguments: Union[str, Dict[str, Any]]
    ) -> Union[str, Dict[str, Any]]:
        if (
            start_stop_command.parent is None
            or start_stop_command.parent.parent is None
            or start_stop_command.parent.parent.parent is None
            or not isinstance(start_stop_command.parent.parent.parent, AudiVehicle)
        ):
            raise CommandError("Object hierarchy is not as expected")
        if not isinstance(command_arguments, dict):
            raise CommandError("Command arguments are not a dictionary")
        vehicle: AudiVehicle = start_stop_command.parent.parent.parent
        vin: Optional[str] = vehicle.vin.value
        if vin is None:
            raise CommandError("VIN in object hierarchy missing")
        if "command" not in command_arguments:
            raise CommandError("Command argument missing")
        try:
            if command_arguments["command"] == WindowHeatingStartStopCommand.Command.START:
                url = f"https://emea.bff.cariad.digital/vehicle/v1/vehicles/{vin}/windowheating/start"
                command_response: requests.Response = self.session.post(url, data="{}", allow_redirects=True)
            elif command_arguments["command"] == WindowHeatingStartStopCommand.Command.STOP:
                url = f"https://emea.bff.cariad.digital/vehicle/v1/vehicles/{vin}/windowheating/stop"
                command_response: requests.Response = self.session.post(url, data="{}", allow_redirects=True)
            else:
                raise CommandError(f'Unknown command {command_arguments["command"]}')

            if command_response.status_code != requests.codes["ok"]:
                LOG.error("Could not start/stop window heating (%s: %s)", command_response.status_code, command_response.text)
                raise CommandError(
                    f"Could not start/stop window heating ({command_response.status_code}: {command_response.text})"
                )
        except requests.exceptions.ConnectionError as connection_error:
            raise CommandError(
                f"Connection error: {connection_error}."
                " If this happens frequently, please check if other applications communicate with the Audi server."
            ) from connection_error
        except requests.exceptions.ChunkedEncodingError as chunked_encoding_error:
            raise CommandError(f"Error: {chunked_encoding_error}") from chunked_encoding_error
        except requests.exceptions.ReadTimeout as timeout_error:
            raise CommandError(f"Timeout during read: {timeout_error}") from timeout_error
        except requests.exceptions.RetryError as retry_error:
            raise CommandError(f"Retrying failed: {retry_error}") from retry_error
        return command_arguments

    def get_name(self) -> str:
        return "Audi Connector"
