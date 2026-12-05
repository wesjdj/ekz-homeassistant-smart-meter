"""Config flow for the EKZ Smart Meter integration."""
from __future__ import annotations

import asyncio
import base64
import binascii
import logging
import re
from typing import Any, Dict, Optional

import voluptuous as vol
from homeassistant import config_entries
from homeassistant.core import callback
from homeassistant.data_entry_flow import FlowResult
from homeassistant.helpers.selector import (
    SelectOptionDict,
    SelectSelector,
    SelectSelectorConfig,
    SelectSelectorMode,
    TextSelector,
    TextSelectorConfig,
    TextSelectorType,
    TimeSelector,
)

from .const import (
    CONF_CLEAR_TOTP_SECRET,
    CONF_INSTALLATION_ID,
    CONF_JITTER_MINUTES,
    CONF_MAX_BACKFILL_DAYS,
    CONF_PASSWORD,
    CONF_RUN_AT_TIME,
    CONF_SMS_CODE,
    CONF_TARIFF_NAMES,
    CONF_TOTP_SECRET,
    CONF_USERNAME,
    DEFAULT_JITTER_MINUTES,
    DEFAULT_MAX_BACKFILL_DAYS,
    DEFAULT_RUN_AT_TIME,
    DOMAIN,
)
from .tariffs import TARIFF_OPTIONS, normalize_tariff_names

_LOGGER = logging.getLogger(__name__)


def _normalize_totp_secret(raw: str) -> str:
    """Accept a base32 TOTP secret (with or without spacing) and return it clean.

    myEKZ presents the TOTP setup page with a QR code and a "can't scan QR
    code" link that reveals the manual-entry secret, typically shown as
    uppercase base32 in space-separated groups. We accept that format as-is
    (spaces/dashes/underscores stripped, case-folded to upper) and raise
    ValueError with a human-readable message if the result isn't valid base32.
    """
    s = (raw or "").strip()
    if not s:
        return ""
    s = re.sub(r"[\s\-_]", "", s).upper()
    if not re.fullmatch(r"[A-Z2-7]+=*", s):
        raise ValueError(
            "TOTP secret contains non-base32 characters; expected A-Z and 2-7 only"
        )
    try:
        padding = "=" * ((8 - len(s) % 8) % 8)
        base64.b32decode(s + padding, casefold=False)
    except binascii.Error as exc:
        raise ValueError(f"TOTP secret is not valid base32: {exc}") from exc
    return s


def _tariff_selector() -> SelectSelector:
    """Multi-select dropdown of every EKZ tariff name documented in the API,
    plus a free-text fallback so users on rare variants (e.g. Einsiedeln `_E`
    suffixes, `_woSDL` / `_inclFees` variants) can still type theirs."""
    return SelectSelector(
        SelectSelectorConfig(
            options=[SelectOptionDict(value=v, label=l) for v, l in TARIFF_OPTIONS],
            multiple=True,
            custom_value=True,
            mode=SelectSelectorMode.DROPDOWN,
        )
    )


def _user_schema(defaults: Optional[Dict[str, Any]] = None) -> vol.Schema:
    d = defaults or {}
    return vol.Schema(
        {
            vol.Required(CONF_USERNAME, default=d.get(CONF_USERNAME, "")): str,
            vol.Required(CONF_PASSWORD, default=d.get(CONF_PASSWORD, "")): str,
            vol.Optional(CONF_TOTP_SECRET, default=d.get(CONF_TOTP_SECRET, "")): str,
            vol.Required(CONF_INSTALLATION_ID, default=d.get(CONF_INSTALLATION_ID, "")): str,
            vol.Optional(
                CONF_TARIFF_NAMES,
                default=normalize_tariff_names(d.get(CONF_TARIFF_NAMES)),
            ): _tariff_selector(),
            vol.Optional(
                CONF_RUN_AT_TIME,
                default=d.get(CONF_RUN_AT_TIME, DEFAULT_RUN_AT_TIME),
            ): TimeSelector(),
            vol.Optional(
                CONF_JITTER_MINUTES,
                default=d.get(CONF_JITTER_MINUTES, DEFAULT_JITTER_MINUTES),
            ): vol.All(int, vol.Range(min=0, max=720)),
            vol.Optional(
                CONF_MAX_BACKFILL_DAYS,
                default=d.get(CONF_MAX_BACKFILL_DAYS, DEFAULT_MAX_BACKFILL_DAYS),
            ): vol.All(int, vol.Range(min=0)),
        }
    )


class EkzConfigFlow(config_entries.ConfigFlow, domain=DOMAIN):
    """Initial setup via UI."""

    VERSION = 1

    async def async_step_reauth(
        self, user_input: Optional[Dict[str, Any]] = None
    ) -> FlowResult:
        """Accept the SMS code for the login attempt already in progress."""
        entry = self._get_reauth_entry()
        importer = self.hass.data.get(DOMAIN, {}).get(entry.entry_id)
        if importer is None:
            return self.async_abort(reason="sms_not_pending")

        errors: Dict[str, str] = {}
        if user_input is not None and CONF_SMS_CODE in user_input:
            sms_code = user_input.get(CONF_SMS_CODE, "").strip()
            if not sms_code:
                errors[CONF_SMS_CODE] = "invalid_sms_code"
            elif login_result := importer.submit_sms_code(sms_code):
                if not await asyncio.shield(login_result):
                    return self._show_reauth_menu()
                # The importing thread is blocked inside ekzexport's SMS prompt;
                # releasing it resumes that login without re-entering credentials.
                return self.async_abort(reason="reauth_successful")
            else:
                return self._show_reauth_menu()

        if not importer.sms_code_pending:
            return self._show_reauth_menu()

        return self._show_sms_code_form(errors)

    async def async_step_reauth_run_import(
        self, _user_input: Optional[Dict[str, Any]] = None
    ) -> FlowResult:
        """Start an import so myEKZ can send a fresh SMS code."""
        entry = self._get_reauth_entry()
        importer = self.hass.data.get(DOMAIN, {}).get(entry.entry_id)
        if importer is None:
            return self.async_abort(reason="sms_not_pending")
        if not importer.sms_code_pending:
            self.hass.async_create_background_task(
                importer.async_run(), name=f"ekz-reauth-import-{entry.entry_id}"
            )
        return self._show_sms_code_form()

    async def async_step_reauth_cancel(
        self, _user_input: Optional[Dict[str, Any]] = None
    ) -> FlowResult:
        """Close the SMS reauthentication prompt."""
        return self.async_abort(reason="reauth_cancelled")

    def _show_reauth_menu(self) -> FlowResult:
        """Offer a button to start a fresh import when no code is pending."""
        return self.async_show_menu(
            step_id="reauth",
            menu_options=["reauth_run_import", "reauth_cancel"],
        )

    def _show_sms_code_form(
        self, errors: Optional[Dict[str, str]] = None
    ) -> FlowResult:
        """Show the code-only form while an import waits for SMS 2FA."""
        return self.async_show_form(
            step_id="reauth",
            data_schema=vol.Schema(
                {
                    vol.Required(CONF_SMS_CODE): TextSelector(
                        TextSelectorConfig(type=TextSelectorType.PASSWORD)
                    )
                }
            ),
            errors=errors,
        )

    async def async_step_user(self, user_input: Optional[Dict[str, Any]] = None) -> FlowResult:
        # NOTE: we intentionally don't do a live myEKZ login here. myEKZ's TOTP
        # is single-use per 30-second window, and the coordinator's first real
        # login would land inside the same window and get rejected. We validate
        # only what we can check locally (TOTP shape) and let the initial
        # import's login be the single authoritative credential check; any
        # error surfaces in the integration's log.
        errors: Dict[str, str] = {}
        if user_input is not None:
            try:
                user_input[CONF_TOTP_SECRET] = _normalize_totp_secret(
                    user_input.get(CONF_TOTP_SECRET, "")
                )
            except ValueError as exc:
                _LOGGER.warning("EKZ TOTP secret rejected: %s", exc)
                errors[CONF_TOTP_SECRET] = "invalid_totp"
            else:
                user_input[CONF_TARIFF_NAMES] = normalize_tariff_names(
                    user_input.get(CONF_TARIFF_NAMES)
                )
                await self.async_set_unique_id(user_input[CONF_INSTALLATION_ID])
                self._abort_if_unique_id_configured()
                return self.async_create_entry(
                    title=f"EKZ {user_input[CONF_INSTALLATION_ID]}",
                    data=user_input,
                )
        return self.async_show_form(
            step_id="user", data_schema=_user_schema(user_input), errors=errors
        )

    async def async_step_reconfigure(
        self, user_input: Optional[Dict[str, Any]] = None
    ) -> FlowResult:
        """Update myEKZ credentials without removing the config entry."""
        entry = self._get_reconfigure_entry()
        errors: Dict[str, str] = {}

        if user_input is not None:
            try:
                totp_secret = _normalize_totp_secret(
                    user_input.get(CONF_TOTP_SECRET, "")
                )
            except ValueError as exc:
                _LOGGER.warning("EKZ TOTP secret rejected: %s", exc)
                errors[CONF_TOTP_SECRET] = "invalid_totp"
            else:
                clear_totp_secret = user_input.get(CONF_CLEAR_TOTP_SECRET, False)
                if clear_totp_secret and totp_secret:
                    errors[CONF_CLEAR_TOTP_SECRET] = "totp_secret_conflict"
                else:
                    updated_data = {
                        **entry.data,
                        CONF_USERNAME: user_input[CONF_USERNAME],
                    }
                    if password := user_input.get(CONF_PASSWORD):
                        updated_data[CONF_PASSWORD] = password
                    if clear_totp_secret:
                        updated_data.pop(CONF_TOTP_SECRET, None)
                    elif totp_secret:
                        updated_data[CONF_TOTP_SECRET] = totp_secret

                    # Do not attempt a login here: TOTP codes are time-sensitive,
                    # and SMS challenges cannot be answered by a config flow.
                    # The reloaded import is the authoritative credential check.
                    return self.async_update_reload_and_abort(
                        entry,
                        data=updated_data,
                        reason="reconfigure_successful",
                    )

        schema = vol.Schema(
            {
                vol.Required(
                    CONF_USERNAME, default=entry.data.get(CONF_USERNAME, "")
                ): str,
                vol.Optional(CONF_PASSWORD): TextSelector(
                    TextSelectorConfig(type=TextSelectorType.PASSWORD)
                ),
                vol.Optional(CONF_TOTP_SECRET): TextSelector(
                    TextSelectorConfig(type=TextSelectorType.PASSWORD)
                ),
                vol.Optional(CONF_CLEAR_TOTP_SECRET, default=False): bool,
            }
        )
        return self.async_show_form(
            step_id="reconfigure", data_schema=schema, errors=errors
        )

    @staticmethod
    @callback
    def async_get_options_flow(
        config_entry: config_entries.ConfigEntry,
    ) -> "EkzOptionsFlow":
        # Newer HA (2024.12+) injects `config_entry` as a read-only property on
        # OptionsFlow; older versions expected us to stash it in __init__. Not
        # overriding __init__ works on both.
        return EkzOptionsFlow()


class EkzOptionsFlow(config_entries.OptionsFlow):
    """Edit tariffs / schedule / backfill without re-entering credentials."""

    async def async_step_init(self, user_input: Optional[Dict[str, Any]] = None) -> FlowResult:
        if user_input is not None:
            user_input[CONF_TARIFF_NAMES] = normalize_tariff_names(
                user_input.get(CONF_TARIFF_NAMES)
            )
            return self.async_create_entry(title="", data=user_input)

        current = {
            CONF_TARIFF_NAMES: normalize_tariff_names(
                self.config_entry.options.get(
                    CONF_TARIFF_NAMES, self.config_entry.data.get(CONF_TARIFF_NAMES)
                )
            ),
            CONF_RUN_AT_TIME: self.config_entry.options.get(
                CONF_RUN_AT_TIME,
                self.config_entry.data.get(CONF_RUN_AT_TIME, DEFAULT_RUN_AT_TIME),
            ),
            CONF_JITTER_MINUTES: self.config_entry.options.get(
                CONF_JITTER_MINUTES,
                self.config_entry.data.get(CONF_JITTER_MINUTES, DEFAULT_JITTER_MINUTES),
            ),
            CONF_MAX_BACKFILL_DAYS: self.config_entry.options.get(
                CONF_MAX_BACKFILL_DAYS,
                self.config_entry.data.get(CONF_MAX_BACKFILL_DAYS, DEFAULT_MAX_BACKFILL_DAYS),
            ),
        }
        schema = vol.Schema(
            {
                vol.Optional(
                    CONF_TARIFF_NAMES, default=current[CONF_TARIFF_NAMES]
                ): _tariff_selector(),
                vol.Optional(
                    CONF_RUN_AT_TIME, default=current[CONF_RUN_AT_TIME]
                ): TimeSelector(),
                vol.Optional(
                    CONF_JITTER_MINUTES, default=current[CONF_JITTER_MINUTES]
                ): vol.All(int, vol.Range(min=0, max=720)),
                vol.Optional(
                    CONF_MAX_BACKFILL_DAYS, default=current[CONF_MAX_BACKFILL_DAYS]
                ): vol.All(int, vol.Range(min=0)),
            }
        )
        return self.async_show_form(step_id="init", data_schema=schema)
