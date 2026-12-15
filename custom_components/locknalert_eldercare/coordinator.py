"""Keeps the LocknAlert status current: pushed over a websocket, with polling as backup.

While the push socket is connected, every change arrives within moments and
polling slows to a backstop (PUSH_FALLBACK_INTERVAL). When the socket drops,
polling returns to UPDATE_INTERVAL until it reconnects, so the entities never
fall behind by more than that.
"""

from __future__ import annotations

import asyncio
import logging
import random
import time
from typing import override

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import (
    ConfigEntryAuthFailed,
    OAuth2TokenRequestBaseError,
    OAuth2TokenRequestReauthError,
)
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from homeassistant.util import dt as dt_util

from .api import (
    HouseholdStatus,
    LocknAlertApiClient,
    LocknAlertApiError,
    LocknAlertAuthError,
)
from .const import (
    ACCESS_ENDING_WARNING,
    DOMAIN,
    ISSUE_ACCESS_ENDING,
    ISSUE_REAUTH_REQUIRED,
    PUSH_FALLBACK_INTERVAL,
    PUSH_HEALTHY_SECONDS,
    PUSH_RECONNECT_MAX,
    PUSH_RECONNECT_MIN,
    UPDATE_INTERVAL,
)

_LOGGER = logging.getLogger(__name__)

type LocknAlertConfigEntry = ConfigEntry[LocknAlertCoordinator]


class LocknAlertCoordinator(DataUpdateCoordinator[HouseholdStatus]):
    """Fetches one person's alert status (and the household's) on a fixed interval."""

    config_entry: LocknAlertConfigEntry

    def __init__(
        self,
        hass: HomeAssistant,
        entry: LocknAlertConfigEntry,
        client: LocknAlertApiClient,
        serial: str,
        person_ref: str,
    ) -> None:
        """Initialise the coordinator.

        Args:
            hass: The Home Assistant instance.
            entry: The config entry.
            client: The API client.
            serial: The bridge serial the entry is linked to.
            person_ref: The pseudonymous id of the person who linked it.
        """
        super().__init__(
            hass,
            _LOGGER,
            config_entry=entry,
            name=f"{DOMAIN} {serial}",
            update_interval=UPDATE_INTERVAL,
            # Only notify entities when the alert flags actually change
            always_update=False,
        )
        self.client = client
        self.serial = serial
        self.person_ref = person_ref
        # Whether the push socket is connected right now
        self.push_connected = False

    @override
    async def _async_update_data(self) -> HouseholdStatus:
        """Fetch the latest status.

        Returns:
            The household status.

        Raises:
            ConfigEntryAuthFailed: The grant is no longer valid; start reauth.
            UpdateFailed: A temporary problem; keep the last state and retry.
        """
        try:
            status = await self.client.async_get_status()
        except (LocknAlertAuthError, OAuth2TokenRequestReauthError) as err:
            # Say so in Repairs as well as starting the reauth flow
            self._raise_issue(ISSUE_REAUTH_REQUIRED, fixable=False)
            raise ConfigEntryAuthFailed(
                translation_domain=DOMAIN, translation_key="auth_failed"
            ) from err
        except (LocknAlertApiError, OAuth2TokenRequestBaseError) as err:
            raise UpdateFailed(
                translation_domain=DOMAIN, translation_key="update_failed"
            ) from err
        # The grant is bound to one household and one person, so any other
        # serial or person means the reply can't be trusted for this entry
        if status.serial != self.serial or status.person_ref != self.person_ref:
            raise UpdateFailed(
                translation_domain=DOMAIN, translation_key="serial_mismatch"
            )
        # The access works again: no reauth issue
        self._clear_issue(ISSUE_REAUTH_REQUIRED)
        self._check_access_ending(status)
        return status

    def _issue_id(self, issue: str) -> str:
        """Return a repair issue's id for this entry.

        Args:
            issue: The kind of issue.

        Returns:
            The id, e.g. "access_ending_<entry id>".
        """
        return f"{issue}_{self.config_entry.entry_id}"

    def _raise_issue(
        self, issue: str, *, fixable: bool, placeholders: dict[str, str] | None = None
    ) -> None:
        """Create (or update) a repair issue for this entry.

        Args:
            issue: The kind of issue (also its translation key).
            fixable: Whether Repairs offers to fix it (starts the reauth flow).
            placeholders: Values for the issue's text.
        """
        ir.async_create_issue(
            self.hass,
            DOMAIN,
            self._issue_id(issue),
            is_fixable=fixable,
            is_persistent=False,
            severity=ir.IssueSeverity.WARNING,
            translation_key=issue,
            translation_placeholders={"name": self.config_entry.title}
            | (placeholders or {}),
            data={"entry_id": self.config_entry.entry_id},
        )

    def _clear_issue(self, issue: str) -> None:
        """Remove a repair issue for this entry, if there is one.

        Args:
            issue: The kind of issue.
        """
        ir.async_delete_issue(self.hass, DOMAIN, self._issue_id(issue))

    def _check_access_ending(self, status: HouseholdStatus) -> None:
        """Raise a repair issue when the access ends within ACCESS_ENDING_WARNING.

        Args:
            status: The latest status (its access_ends_at, if the API sent one).
        """
        ends = status.access_ends_at
        if ends is not None and ends - dt_util.utcnow() <= ACCESS_ENDING_WARNING:
            self._raise_issue(
                ISSUE_ACCESS_ENDING,
                fixable=True,
                placeholders={"date": dt_util.as_local(ends).date().isoformat()},
            )
        else:
            self._clear_issue(ISSUE_ACCESS_ENDING)

    async def async_run_push(self) -> None:
        """Keep the push socket connected for as long as the entry is loaded.

        Runs as the entry's background task (cancelled when it unloads). Each
        drop falls back to fast polling and reconnects with a doubling delay.
        """
        delay = PUSH_RECONNECT_MIN
        while True:
            started = time.monotonic()
            reconnect_now = False
            try:
                await self.client.async_stream_status(
                    self._handle_push, self._handle_push_connected
                )
            except LocknAlertAuthError, OAuth2TokenRequestReauthError:
                # The API closes the socket when the access token expires
                # (hourly). After a healthy connection, reconnect at once: the
                # token is refreshed first. Otherwise let a poll find out
                # whether the access has really ended (that starts reauth).
                healthy = time.monotonic() - started >= PUSH_HEALTHY_SECONDS
                reconnect_now = healthy
                if not healthy:
                    await self.async_request_refresh()
            except (LocknAlertApiError, OAuth2TokenRequestBaseError) as err:
                _LOGGER.debug("LocknAlert push socket ended: %s", err)
            self._handle_push_disconnected()
            if time.monotonic() - started >= PUSH_HEALTHY_SECONDS:
                delay = PUSH_RECONNECT_MIN
            if reconnect_now:
                continue
            # Jitter, so many installations don't reconnect in step
            await asyncio.sleep(delay * random.uniform(0.8, 1.2))  # noqa: S311 - not security
            delay = min(delay * 2, PUSH_RECONNECT_MAX)

    def _handle_push(self, status: HouseholdStatus) -> None:
        """Apply a pushed status, if it is for this entry's household and person.

        Args:
            status: The pushed status.
        """
        if status.serial != self.serial or status.person_ref != self.person_ref:
            _LOGGER.warning("Ignored a LocknAlert push for another household or person")
            return
        self.async_set_updated_data(status)

    def _handle_push_connected(self) -> None:
        """Slow polling to a backstop while pushes arrive."""
        self.push_connected = True
        self.update_interval = PUSH_FALLBACK_INTERVAL

    def _handle_push_disconnected(self) -> None:
        """Go back to fast polling until the socket reconnects."""
        if self.push_connected:
            self.push_connected = False
            self.update_interval = UPDATE_INTERVAL
            # Poll straight away: changes may have been missed while it dropped
            _ = self.hass.async_create_task(self.async_request_refresh())
