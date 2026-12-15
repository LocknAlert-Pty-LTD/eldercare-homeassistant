"""Repairs: renewing LocknAlert access before it ends."""

from __future__ import annotations

from homeassistant.components.repairs import RepairsFlow, RepairsFlowResult
from homeassistant.core import HomeAssistant


class AccessEndingRepairFlow(RepairsFlow):
    """Confirm, then start signing in again so the access is renewed."""

    def __init__(self, entry_id: str) -> None:
        """Initialise the flow.

        Args:
            entry_id: The config entry whose access ends soon.
        """
        self._entry_id = entry_id

    async def async_step_init(
        self, user_input: dict[str, str] | None = None
    ) -> RepairsFlowResult:
        """Start the flow at the confirmation.

        Args:
            user_input: Unused.

        Returns:
            The confirmation step.
        """
        del user_input
        return await self.async_step_confirm()

    async def async_step_confirm(
        self, user_input: dict[str, str] | None = None
    ) -> RepairsFlowResult:
        """Ask to sign in again; on confirmation start the reauth flow.

        Args:
            user_input: The (empty) confirmation, if submitted.

        Returns:
            The form, or the finished repair.
        """
        if user_input is None:
            return self.async_show_form(step_id="confirm")
        entry = self.hass.config_entries.async_get_entry(self._entry_id)
        if entry is not None:
            entry.async_start_reauth(self.hass)
        return self.async_create_entry(data={})


async def async_create_fix_flow(
    hass: HomeAssistant, issue_id: str, data: dict[str, str | int | float | None] | None
) -> AccessEndingRepairFlow:
    """Create the flow that fixes an "access ending" issue.

    Args:
        hass: The Home Assistant instance.
        issue_id: The issue being fixed.
        data: The issue's data (holds the entry id).

    Returns:
        The repair flow.
    """
    del hass, issue_id
    return AccessEndingRepairFlow(str((data or {}).get("entry_id", "")))
