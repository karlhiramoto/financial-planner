"""Real-estate MCP tools: analytics, the four record validators, and the Real Estate tab mutations.

`get_real_estate_summary`, `manage_real_estate_asset` and the `app_*` property/mortgage/portal/ledger
tools moved verbatim from `main.create_server` (Phase 5.5).
"""

from __future__ import annotations

import re
from datetime import date
from typing import Any, Literal

from pydantic import StrictInt

from ..connector_config import (
    ALLOWED_PORTAL_PARSER_HINTS,
    PORTAL_COUNTRY_GROUP_RE,
    SLUG_RE,
)
from ..connector_config import validate_portal_url as _validate_portal_url
from ..constants import SQLITE_MAX_INT64 as _SQLITE_MAX_INT64
from ..db.repository import (
    ALLOWED_HOA_BILLING_FREQUENCIES,
    ALLOWED_HOA_PAID_BY,
    ALLOWED_PORTAL_KINDS,
    ALLOWED_PROPERTY_LEDGER_ENTRY_TYPES,
    ALLOWED_PROPERTY_ROLES,
    ALLOWED_TAX_INS_PAID_BY,
    normalize_loan_suffix,
    normalize_property_aliases,
    utc_now_iso,
)
from ..engines.net_worth import compute_net_worth_summary
from ..engines.net_worth_history import maybe_refresh_reconstructed_history
from ..engines.real_estate import _normalize_period as normalize_real_estate_period
from ..engines.real_estate import get_real_estate_summary as compute_real_estate_summary
from ..tool_args import parse_non_negative_float as _parse_non_negative_float
from ..tool_args import parse_signed_float as _parse_signed_float
from ..tool_args import parse_strict_bool as _parse_strict_bool
from ..util.currency import SUPPORTED_DISPLAY_CURRENCIES, validate_iso_currency_code
from ..util.dates import ISO_DATE_RE
from ..util.text import CONTROL_CHAR_RE
from . import ToolContext


def register(ctx: ToolContext) -> None:
    mcp = ctx.mcp
    runtime = ctx.runtime
    _app_tool = ctx.app_tool

    @mcp.tool(name="get_real_estate_summary", title="Get Real Estate & Mortgage Analytics")
    def get_real_estate_summary(
        property_id: str | None = None,
        currency: str = "USD",
        period: str = "TTM",
    ) -> dict[str, Any]:
        """Analyze Primary Residence equity/payoff (excluded from rental NOI) and Managed/Self-Managed rental metrics across TTM, YTD, YYYY, or ALL."""
        return compute_real_estate_summary(
            runtime.repo,
            property_id=property_id,
            currency=currency,
            period=period,
        )

    def _validate_clean_slug(raw: Any, label: str) -> str:
        if not isinstance(raw, str):
            raise ValueError(f"{label} must be a 2-49 char lowercase slug (a-z, 0-9, _, -).")
        slug = raw.strip().lower().replace(" ", "_")
        if not SLUG_RE.match(slug):
            raise ValueError(f"{label} must be a 2-49 char lowercase slug (a-z, 0-9, _, -).")
        return slug

    def _validate_opt_text(raw: Any, label: str, *, max_len: int = 120) -> str | None:
        if raw is None:
            return None
        if not isinstance(raw, str):
            raise ValueError(f"{label} must be a string or null.")
        if CONTROL_CHAR_RE.search(raw):
            raise ValueError(f"{label} cannot contain control characters.")
        cleaned = raw.strip()
        if not cleaned:
            return None
        if len(cleaned) > max_len:
            raise ValueError(f"{label} must be <= {max_len} characters.")
        return cleaned

    def _validate_opt_iso_date(raw: Any, label: str) -> str | None:
        cleaned = _validate_opt_text(raw, label, max_len=32)
        if cleaned is None:
            return None
        if not ISO_DATE_RE.match(cleaned):
            raise ValueError(f"{label} must be YYYY-MM-DD.")
        try:
            date.fromisoformat(cleaned)
        except ValueError as exc:
            raise ValueError(f"{label} must be a valid YYYY-MM-DD calendar date.") from exc
        return cleaned

    def _validate_portal_upsert(payload: dict[str, Any]) -> dict[str, Any]:
        if not isinstance(payload, dict):
            raise ValueError("Portal payload must be an object.")
        portal_id = _validate_clean_slug(payload.get("id"), "Portal id")
        allowed_hints = ALLOWED_PORTAL_PARSER_HINTS

        linked_prop_ids: list[str] | None = None
        if "linked_property_ids" in payload and payload["linked_property_ids"] is not None:
            raw_linked = payload["linked_property_ids"]
            if not isinstance(raw_linked, list) or not all(isinstance(x, str) for x in raw_linked):
                raise ValueError("linked_property_ids must be a list of property ID strings.")
            linked_prop_ids = [x.strip() for x in raw_linked if x.strip()]

        with runtime.repo.immediate_transaction() as conn:
            existing = runtime.repo.get_property_portal(portal_id, conn=conn)

            if existing is None or payload.get("name") is not None:
                name = _validate_opt_text(payload.get("name"), "Portal name", max_len=120)
                if not name:
                    raise ValueError("Portal name cannot be empty.")
            else:
                name = str(existing["name"])

            if existing is None or payload.get("portal_kind") is not None:
                raw_kind = payload.get("portal_kind")
                portal_kind = (
                    "property_manager"
                    if (existing is None and raw_kind is None)
                    else str(raw_kind).strip().lower()
                )
                if portal_kind not in ALLOWED_PORTAL_KINDS:
                    raise ValueError(
                        f"Unsupported portal_kind '{portal_kind}'. Expected one of {sorted(ALLOWED_PORTAL_KINDS)}."
                    )
            else:
                portal_kind = str(existing["portal_kind"])

            if existing is None or payload.get("portal_url") is not None:
                portal_url = _validate_portal_url(payload.get("portal_url"))
                if not portal_url:
                    raise ValueError("portal_url is required and must be a valid http:// or https:// URL.")
            else:
                portal_url = str(existing["portal_url"])

            data: dict[str, Any] = {
                "id": portal_id,
                "name": name,
                "portal_kind": portal_kind,
                "portal_url": portal_url,
                "active": True,
            }

            platform: str | None = existing.get("platform") if existing else None
            if "platform" in payload or existing is None:
                raw_plat = _validate_opt_text(payload.get("platform"), "platform", max_len=40)
                platform = raw_plat.lower() if raw_plat else None
                data["platform"] = platform

            eff_country = str(existing.get("country_group") or "US") if existing else "US"
            if existing is None or payload.get("country_group") is not None:
                raw_cg = payload.get("country_group")
                country_group = "US" if (existing is None and raw_cg is None) else str(raw_cg).strip().upper()
                if not PORTAL_COUNTRY_GROUP_RE.match(country_group):
                    raise ValueError("country_group must be a 2-16 char uppercase code (e.g. 'US', 'ES', 'GLOBAL').")
                eff_country = country_group
                data["country_group"] = country_group
                if country_group == "GLOBAL":
                    data["require_vpn_match"] = False

            if existing is None or payload.get("require_vpn_match") is not None:
                data["require_vpn_match"] = (
                    False
                    if eff_country == "GLOBAL"
                    else (
                        _parse_strict_bool(payload["require_vpn_match"], field="require_vpn_match")
                        if payload.get("require_vpn_match") is not None
                        else True
                    )
                )

            if existing is None or payload.get("parser_hint") is not None:
                raw_hint = payload.get("parser_hint")
                parser_hint = "auto" if (existing is None and raw_hint is None) else str(raw_hint).strip().lower()
                if parser_hint not in allowed_hints:
                    raise ValueError(f"Unsupported parser_hint '{parser_hint}'. Expected one of {sorted(allowed_hints)}.")
                data["parser_hint"] = parser_hint

            if "notes" in payload:
                data["notes"] = _validate_opt_text(payload.get("notes"), "notes", max_len=300)

            # Clear stale cross-kind FKs if portal_kind changed on an existing portal
            if existing is not None and str(existing["portal_kind"]) != portal_kind:
                if existing["portal_kind"] == "property_manager":
                    conn.execute("UPDATE properties SET pm_portal_id = NULL WHERE pm_portal_id = ?", (portal_id,))
                elif existing["portal_kind"] == "hoa":
                    conn.execute("UPDATE properties SET hoa_portal_id = NULL WHERE hoa_portal_id = ?", (portal_id,))
                elif (
                    existing["portal_kind"] in {"mortgage_servicer", "other"}
                    and portal_kind not in {"mortgage_servicer", "other"}
                ):
                    conn.execute("UPDATE mortgages SET portal_id = NULL WHERE portal_id = ?", (portal_id,))

            portal = runtime.repo.upsert_property_portal(data, conn=conn)

            if linked_prop_ids is not None and portal_kind in {"property_manager", "hoa"}:
                for pid in linked_prop_ids:
                    prow = conn.execute(
                        "SELECT property_role FROM properties WHERE id = ? AND active = 1",
                        (pid,),
                    ).fetchone()
                    if prow is None:
                        raise ValueError(f"Linked property '{pid}' not found.")
                    if portal_kind == "property_manager" and str(prow["property_role"]).lower() == "primary_residence":
                        raise ValueError(f"Primary residence '{pid}' cannot be linked to a property manager portal.")
                if portal_kind == "property_manager":
                    conn.execute(
                        "UPDATE properties SET pm_portal_id = NULL WHERE pm_portal_id = ? AND active = 1", (portal_id,)
                    )
                    for pid in linked_prop_ids:
                        conn.execute("UPDATE properties SET pm_portal_id = ? WHERE id = ?", (portal_id, pid))
                        if platform:
                            conn.execute(
                                "UPDATE properties SET property_manager = COALESCE(NULLIF(TRIM(property_manager), ''), ?) WHERE id = ?",
                                (platform, pid),
                            )
                else:
                    conn.execute(
                        "UPDATE properties SET hoa_portal_id = NULL WHERE hoa_portal_id = ? AND active = 1", (portal_id,)
                    )
                    for pid in linked_prop_ids:
                        conn.execute("UPDATE properties SET hoa_portal_id = ? WHERE id = ?", (portal_id, pid))
        return portal

    def _validate_property_upsert(
        payload: dict[str, Any],
        *,
        persist_net_worth: bool = True,
    ) -> dict[str, Any]:
        if not isinstance(payload, dict):
            raise ValueError("Property payload must be an object.")
        prop_id = _validate_clean_slug(payload.get("id"), "Property id")

        with runtime.repo.immediate_transaction() as conn:
            existing = runtime.repo.get_property(prop_id, conn=conn)

            if existing is None or payload.get("name") is not None:
                name = _validate_opt_text(payload.get("name"), "Property name", max_len=120)
                if not name:
                    raise ValueError("Property name cannot be empty.")
            else:
                name = str(existing["name"])

            if existing is None or payload.get("property_role") is not None:
                raw_role = payload.get("property_role")
                role = "managed_rental" if (existing is None and raw_role is None) else str(raw_role).strip().lower()
                if role not in ALLOWED_PROPERTY_ROLES:
                    raise ValueError(
                        f"Unsupported property_role '{role}'. Expected one of {sorted(ALLOWED_PROPERTY_ROLES)}."
                    )
            else:
                role = str(existing["property_role"])

            if existing is None or payload.get("country") is not None:
                raw_country = payload.get("country")
                country = "US" if (existing is None and raw_country is None) else str(raw_country).strip().upper()
                if len(country) != 2 or not country.isalpha():
                    raise ValueError("country must be a 2-letter ISO-3166 code (e.g. 'US', 'ES').")
            else:
                country = str(existing["country"])

            data: dict[str, Any] = {
                "id": prop_id,
                "name": name,
                "property_role": role,
                "country": country,
            }

            today_str = utc_now_iso()[:10]
            if "disposed_date" in payload:
                data["disposed_date"] = _validate_opt_iso_date(payload.get("disposed_date"), "disposed_date")
            effective_disposed = (
                data["disposed_date"]
                if "disposed_date" in data
                else (str(existing.get("disposed_date") or "").strip() or None if existing else None)
            )

            # Unify `active = 0` (sold) and `disposed_date <= today`:
            # - Setting a past/today `disposed_date` automatically marks the property sold (`active = False`)
            #   unless `active=True` is explicitly requested (which rejects a conflicting past `disposed_date`).
            # - Reactivating (`active=True`) automatically clears a past `disposed_date`.
            # - Editing a sold property without specifying `active` preserves `active = False`.
            if payload.get("active") is not None:
                active = _parse_strict_bool(payload["active"], field="active")
                if active and effective_disposed and effective_disposed <= today_str:
                    if "disposed_date" in payload and payload.get("disposed_date") not in (None, ""):
                        raise ValueError(
                            "Cannot set a past or current disposed_date on an active property; omit active or set active=false."
                        )
                    data["disposed_date"] = None
            else:
                active = bool(existing["active"]) if existing is not None else True
                if effective_disposed and effective_disposed <= today_str:
                    active = False

            data["active"] = active

            if existing is None or payload.get("currency") is not None:
                raw_ccy = payload.get("currency")
                ccy = "USD" if (existing is None and raw_ccy is None) else validate_iso_currency_code(raw_ccy)
                data["currency"] = ccy

            if payload.get("estimated_value") is not None:
                data["estimated_value"] = _parse_non_negative_float(
                    payload.get("estimated_value"), field="estimated_value", default=0.0, max_value=1e12
                )
            if payload.get("monthly_rent_target") is not None:
                data["monthly_rent_target"] = _parse_non_negative_float(
                    payload.get("monthly_rent_target"), field="monthly_rent_target", default=0.0, max_value=1e12
                )
            if payload.get("annual_property_tax") is not None:
                data["annual_property_tax"] = _parse_non_negative_float(
                    payload.get("annual_property_tax"), field="annual_property_tax", default=0.0, max_value=1e12
                )
            if payload.get("annual_insurance") is not None:
                data["annual_insurance"] = _parse_non_negative_float(
                    payload.get("annual_insurance"), field="annual_insurance", default=0.0, max_value=1e12
                )
            if payload.get("monthly_hoa") is not None:
                data["monthly_hoa"] = _parse_non_negative_float(
                    payload.get("monthly_hoa"), field="monthly_hoa", default=0.0, max_value=1e12
                )
            if "valuation_as_of" in payload:
                data["valuation_as_of"] = _validate_opt_iso_date(payload.get("valuation_as_of"), "valuation_as_of")
            if "acquired_date" in payload:
                data["acquired_date"] = _validate_opt_iso_date(payload.get("acquired_date"), "acquired_date")
            if "purchase_price_local" in payload:
                raw_pp = payload.get("purchase_price_local")
                data["purchase_price_local"] = (
                    _parse_non_negative_float(raw_pp, field="purchase_price_local", default=0.0, max_value=1e12)
                    if raw_pp not in (None, "")
                    else None
                )
            if "property_manager" in payload:
                data["property_manager"] = _validate_opt_text(payload.get("property_manager"), "property_manager", max_len=80)
            if "hoa_name" in payload:
                data["hoa_name"] = _validate_opt_text(payload.get("hoa_name"), "hoa_name", max_len=120)

            if payload.get("hoa_billing_frequency") is not None:
                hoa_freq = str(payload.get("hoa_billing_frequency")).strip().lower()
                if hoa_freq not in ALLOWED_HOA_BILLING_FREQUENCIES:
                    raise ValueError(f"Unsupported hoa_billing_frequency '{hoa_freq}'.")
                data["hoa_billing_frequency"] = hoa_freq
            if payload.get("hoa_paid_by") is not None:
                hoa_paid_by = str(payload.get("hoa_paid_by")).strip().lower()
                if hoa_paid_by not in ALLOWED_HOA_PAID_BY:
                    raise ValueError(f"Unsupported hoa_paid_by '{hoa_paid_by}'.")
                data["hoa_paid_by"] = hoa_paid_by
            if payload.get("tax_insurance_paid_by") is not None:
                tax_ins_paid_by = str(payload.get("tax_insurance_paid_by")).strip().lower()
                if tax_ins_paid_by not in ALLOWED_TAX_INS_PAID_BY:
                    raise ValueError(f"Unsupported tax_insurance_paid_by '{tax_ins_paid_by}'.")
                data["tax_insurance_paid_by"] = tax_ins_paid_by

            def _validate_portal_fk(
                raw_portal_id: Any,
                *,
                field: str,
                expected_kind: str,
                not_found_label: str,
            ) -> str | None:
                pid = _validate_opt_text(raw_portal_id, field, max_len=60)
                if pid:
                    pt = runtime.repo.get_property_portal(pid, conn=conn)
                    if pt is None or not pt.get("active"):
                        raise ValueError(f"{not_found_label} '{pid}' not found.")
                    if pt["portal_kind"] != expected_kind:
                        raise ValueError(
                            f"Portal '{pid}' has kind '{pt['portal_kind']}', expected '{expected_kind}'."
                        )
                return pid

            if "pm_portal_id" in payload:
                pm_portal_id = _validate_opt_text(payload.get("pm_portal_id"), "pm_portal_id", max_len=60)
                if pm_portal_id and role == "primary_residence":
                    raise ValueError("Primary residences cannot be linked to a property manager portal.")
                data["pm_portal_id"] = _validate_portal_fk(
                    pm_portal_id,
                    field="pm_portal_id",
                    expected_kind="property_manager",
                    not_found_label="Property manager portal",
                )

            switched_to_primary = (
                role == "primary_residence"
                and existing is not None
                and str(existing.get("property_role") or "").strip().lower() != "primary_residence"
            )
            if switched_to_primary:
                # Switching rental -> primary_residence clears stale PM & rent-target fields cleanly
                if "pm_portal_id" not in data:
                    data["pm_portal_id"] = None
                if "property_manager" not in payload:
                    data["property_manager"] = None
                if payload.get("monthly_rent_target") is None:
                    data["monthly_rent_target"] = 0.0

            if "hoa_portal_id" in payload:
                data["hoa_portal_id"] = _validate_portal_fk(
                    payload.get("hoa_portal_id"),
                    field="hoa_portal_id",
                    expected_kind="hoa",
                    not_found_label="HOA portal",
                )

            if "statement_match_aliases" in payload:
                data["statement_match_aliases"] = normalize_property_aliases(payload.get("statement_match_aliases"))

            saved = runtime.repo.upsert_property(data, conn=conn)
            raw_checkpoints = payload.get("valuation_checkpoints")
            if raw_checkpoints is not None:
                if not isinstance(raw_checkpoints, list) or len(raw_checkpoints) > 100:
                    raise ValueError("valuation_checkpoints must be a list of at most 100 objects.")
                prop_ccy_eff = str(saved.get("currency") or "USD").strip().upper()
                for idx, cp in enumerate(raw_checkpoints):
                    if not isinstance(cp, dict):
                        raise ValueError(f"valuation_checkpoints[{idx}] must be an object.")
                    cp_date = _validate_opt_iso_date(cp.get("as_of_date"), f"valuation_checkpoints[{idx}].as_of_date")
                    if not cp_date:
                        raise ValueError(f"valuation_checkpoints[{idx}].as_of_date is required.")
                    cp_val = _parse_non_negative_float(
                        cp.get("value_local"),
                        field=f"valuation_checkpoints[{idx}].value_local",
                        default=0.0,
                        max_value=1e12,
                    )
                    cp_ccy = str(cp.get("currency") or prop_ccy_eff).strip().upper()
                    if len(cp_ccy) != 3 or not (cp_ccy.isascii() and cp_ccy.isalpha()):
                        raise ValueError(f"valuation_checkpoints[{idx}].currency must be a 3-letter ASCII ISO-4217 code.")
                    cp_src = _validate_opt_text(cp.get("source"), "source", max_len=40) or "manual"
                    runtime.repo.upsert_property_valuation(
                        {
                            "property_id": prop_id,
                            "as_of_date": cp_date,
                            "currency": cp_ccy,
                            "value_local": cp_val,
                            "source": cp_src,
                        },
                        conn=conn,
                    )
        if persist_net_worth:
            compute_net_worth_summary(runtime.repo, persist_snapshot=True)
            maybe_refresh_reconstructed_history(runtime.repo)
        return saved

    def _validate_mortgage_upsert(
        payload: dict[str, Any],
        *,
        persist_net_worth: bool = True,
    ) -> dict[str, Any]:
        if not isinstance(payload, dict):
            raise ValueError("Mortgage payload must be an object.")
        mtg_id = _validate_clean_slug(payload.get("id"), "Mortgage id")

        with runtime.repo.immediate_transaction() as conn:
            existing = runtime.repo.get_mortgage(mtg_id, conn=conn)

            if existing is None or payload.get("property_id") is not None:
                prop_id = _validate_opt_text(payload.get("property_id"), "property_id", max_len=60)
                if not prop_id:
                    raise ValueError("property_id is required.")
                if existing is not None and str(existing["property_id"]) != prop_id:
                    raise ValueError(
                        f"Mortgage '{mtg_id}' belongs to property '{existing['property_id']}', "
                        f"and cannot be reassigned to '{prop_id}'."
                    )
            else:
                prop_id = str(existing["property_id"])

            prop_row = runtime.repo.get_property(prop_id, conn=conn)
            if prop_row is None or not prop_row.get("active", True):
                raise ValueError(f"Property '{prop_id}' not found.")

            data: dict[str, Any] = {
                "id": mtg_id,
                "property_id": prop_id,
                "active": True,
            }

            if "servicer" in payload:
                data["servicer"] = _validate_opt_text(payload.get("servicer"), "servicer", max_len=120)
            if "portal_id" in payload:
                portal_id = _validate_opt_text(payload.get("portal_id"), "portal_id", max_len=60)
                if portal_id:
                    pt = runtime.repo.get_property_portal(portal_id, conn=conn)
                    if pt is None or not pt.get("active"):
                        raise ValueError(f"Mortgage portal '{portal_id}' not found.")
                    if pt["portal_kind"] not in {"mortgage_servicer", "other"}:
                        raise ValueError(
                            f"Portal '{portal_id}' has kind '{pt['portal_kind']}', expected 'mortgage_servicer'."
                        )
                data["portal_id"] = portal_id

            if existing is None or payload.get("currency") is not None:
                raw_ccy = payload.get("currency")
                default_prop_ccy = str(prop_row.get("currency") or "USD").strip().upper()
                ccy = default_prop_ccy if (existing is None and raw_ccy is None) else validate_iso_currency_code(raw_ccy)
                data["currency"] = ccy
            if payload.get("principal_balance") is not None:
                data["principal_balance"] = _parse_non_negative_float(
                    payload.get("principal_balance"), field="principal_balance", default=0.0, max_value=1e12
                )
            if payload.get("interest_rate_pct") is not None:
                data["interest_rate_pct"] = _parse_non_negative_float(
                    payload.get("interest_rate_pct"), field="interest_rate_pct", default=0.0, max_value=50.0
                )
            if payload.get("monthly_pi") is not None:
                data["monthly_pi"] = _parse_non_negative_float(
                    payload.get("monthly_pi"), field="monthly_pi", default=0.0, max_value=1e12
                )
            if payload.get("monthly_escrow") is not None:
                data["monthly_escrow"] = _parse_non_negative_float(
                    payload.get("monthly_escrow"), field="monthly_escrow", default=0.0, max_value=1e12
                )
            if "escrow_balance" in payload:
                data["escrow_balance"] = (
                    _parse_signed_float(payload.get("escrow_balance"), field="escrow_balance", min_value=-1e12, max_value=1e12)
                    if payload.get("escrow_balance") not in (None, "")
                    else None
                )
            if "maturity_date" in payload:
                data["maturity_date"] = _validate_opt_iso_date(payload.get("maturity_date"), "maturity_date")
            if "origination_date" in payload:
                data["origination_date"] = _validate_opt_iso_date(payload.get("origination_date"), "origination_date")
            if "original_principal" in payload:
                raw_op = payload.get("original_principal")
                data["original_principal"] = (
                    _parse_non_negative_float(raw_op, field="original_principal", default=0.0, max_value=1e12)
                    if raw_op not in (None, "")
                    else None
                )
            if "balance_as_of" in payload:
                data["balance_as_of"] = _validate_opt_iso_date(payload.get("balance_as_of"), "balance_as_of")
            if "loan_suffix" in payload:
                data["loan_suffix"] = (
                    normalize_loan_suffix(payload.get("loan_suffix"))
                    if payload.get("loan_suffix") not in (None, "")
                    else None
                )
            if payload.get("escrow_includes_tax") is not None:
                data["escrow_includes_tax"] = _parse_strict_bool(
                    payload["escrow_includes_tax"], field="escrow_includes_tax"
                )
            if payload.get("escrow_includes_insurance") is not None:
                data["escrow_includes_insurance"] = _parse_strict_bool(
                    payload["escrow_includes_insurance"], field="escrow_includes_insurance"
                )

            runtime.repo.upsert_mortgage(data, conn=conn)
            saved = runtime.repo.get_mortgage(mtg_id, conn=conn)
            if saved is None:
                raise RuntimeError(f"Mortgage {mtg_id!r} missing after upsert.")
        if persist_net_worth:
            compute_net_worth_summary(runtime.repo, persist_snapshot=True)
            maybe_refresh_reconstructed_history(runtime.repo)
        return saved

    def _validate_ledger_entries_upsert(payload: dict[str, Any]) -> list[int]:
        if not isinstance(payload, dict):
            raise ValueError("Ledger entry payload must be an object.")
        if "entries" in payload and payload["entries"] is not None:
            if not isinstance(payload["entries"], list):
                raise ValueError("entries must be a list of ledger entry objects.")
            raw_items = payload["entries"]
        else:
            raw_items = [payload]
        if not raw_items:
            raise ValueError("Provide at least one property ledger entry.")
        if len(raw_items) > 500:
            raise ValueError("Cannot record more than 500 property ledger entries per call.")

        saved_ids: list[int] = []
        with runtime.repo.immediate_transaction() as conn:
            for item in raw_items:
                if not isinstance(item, dict):
                    raise ValueError("Each ledger entry must be an object.")
                prop_id = _validate_opt_text(item.get("property_id"), "property_id", max_len=60)
                prop_row = runtime.repo.get_property(prop_id, conn=conn) if prop_id else None
                if not prop_id or prop_row is None or not prop_row.get("active", True):
                    raise ValueError(f"Property '{prop_id}' not found.")
                mtg_id = _validate_opt_text(item.get("mortgage_id"), "mortgage_id", max_len=60)
                if mtg_id:
                    mtg_row = runtime.repo.get_mortgage(mtg_id, conn=conn)
                    if mtg_row is None or not mtg_row.get("active", True):
                        raise ValueError(f"Mortgage '{mtg_id}' not found.")
                    if str(mtg_row["property_id"]) != prop_id:
                        raise ValueError(
                            f"Mortgage '{mtg_id}' belongs to property '{mtg_row['property_id']}', not '{prop_id}'."
                        )
                entry_date = _validate_opt_iso_date(item.get("entry_date"), "entry_date")
                if not entry_date:
                    raise ValueError("entry_date (YYYY-MM-DD) is required.")
                raw_pm = item.get("period_month")
                if raw_pm is not None and str(raw_pm).strip():
                    period_month = str(raw_pm).strip()
                    if not re.match(r"^(?:19|20)\d{2}-(?:0[1-9]|1[0-2])$", period_month):
                        raise ValueError("period_month must be YYYY-MM with month 01..12.")
                else:
                    period_month = entry_date[:7]
                entry_type = str(item.get("entry_type") or "").strip().lower()
                if entry_type not in ALLOWED_PROPERTY_LEDGER_ENTRY_TYPES:
                    raise ValueError(f"Unsupported entry_type '{entry_type}'.")
                if entry_type == "rent_credit" and str(prop_row.get("property_role") or "").strip().lower() == "primary_residence":
                    raise ValueError(
                        f"Property '{prop_id}' is a primary_residence and cannot record rental 'rent_credit' entries."
                    )
                default_prop_ccy = str(prop_row.get("currency") or "USD").strip().upper()
                ccy = validate_iso_currency_code(item.get("currency") or default_prop_ccy)
                amt_total = _parse_non_negative_float(
                    item.get("amount_total"), field="amount_total", default=0.0, max_value=1e12
                )
                if amt_total <= 0.0:
                    raise ValueError("amount_total must be > 0.")
                p_amt = _parse_non_negative_float(
                    item.get("principal_amount"), field="principal_amount", default=0.0, max_value=1e12
                )
                i_amt = _parse_non_negative_float(
                    item.get("interest_amount"), field="interest_amount", default=0.0, max_value=1e12
                )
                e_amt = _parse_non_negative_float(
                    item.get("escrow_amount"), field="escrow_amount", default=0.0, max_value=1e12
                )
                f_amt = _parse_non_negative_float(
                    item.get("fee_amount"), field="fee_amount", default=0.0, max_value=1e12
                )
                end_bal = (
                    _parse_signed_float(
                        item.get("ending_balance"), field="ending_balance", min_value=-1e12, max_value=1e12
                    )
                    if item.get("ending_balance") not in (None, "")
                    else None
                )
                payee = _validate_opt_text(item.get("payee"), "payee", max_len=120)
                desc = _validate_opt_text(item.get("description"), "description", max_len=240)
                ext_ref = _validate_opt_text(item.get("external_ref"), "external_ref", max_len=120)
                src = _validate_opt_text(item.get("source"), "source", max_len=40) or "manual"
                entry_id = runtime.repo.upsert_property_ledger_entry(
                    {
                        "property_id": prop_id,
                        "mortgage_id": mtg_id,
                        "entry_date": entry_date,
                        "period_month": period_month,
                        "entry_type": entry_type,
                        "currency": ccy,
                        "amount_total": amt_total,
                        "principal_amount": p_amt,
                        "interest_amount": i_amt,
                        "escrow_amount": e_amt,
                        "fee_amount": f_amt,
                        "ending_balance": end_bal,
                        "payee": payee,
                        "description": desc,
                        "external_ref": ext_ref,
                        "source": src,
                    },
                    conn=conn,
                )
                saved_ids.append(entry_id)
        return saved_ids

    @mcp.tool(name="manage_real_estate_asset", title="Manage Local Real Estate Records")
    def manage_real_estate_asset(
        action: Literal["upsert_property", "upsert_mortgage", "upsert_portal", "record_ledger_entries"],
        payload: dict[str, Any],
    ) -> dict[str, Any]:
        """Strictly local SQLite upsert for properties, mortgages, real estate portals, and verified HOA/mortgage ledger entries.

        For `upsert_property`, `{"id": ..., "active": false}` marks a property as sold and `true` reactivates it.
        """
        with runtime._lifecycle_lock, runtime.shared_ledger("manage_real_estate_asset"):
            if action == "upsert_portal":
                portal = _validate_portal_upsert(payload)
                return {"status": "saved", "action": action, "portal": portal}
            if action == "upsert_property":
                prop = _validate_property_upsert(payload)
                return {"status": "saved", "action": action, "property": prop}
            if action == "upsert_mortgage":
                mtg = _validate_mortgage_upsert(payload)
                return {"status": "saved", "action": action, "mortgage": mtg}
            if action == "record_ledger_entries":
                ids = _validate_ledger_entries_upsert(payload)
                maybe_refresh_reconstructed_history(runtime.repo)
                return {"status": "saved", "action": action, "recorded_count": len(ids), "entry_ids": ids}
            raise ValueError(f"Unsupported action '{action}'.")

    def _real_estate_refresh_bundle(
        currency: str | None,
        period: str = "TTM",
        *,
        persist_snapshot: bool = False,
        refresh_history: bool = False,
    ) -> dict[str, Any]:
        runtime.reload_live_profile_if_changed()
        if refresh_history:
            maybe_refresh_reconstructed_history(runtime.repo)
        req_ccy = (currency or "").strip().upper() or (runtime.profile.base_currency or "USD").strip().upper()
        active_ccy = req_ccy if req_ccy in SUPPORTED_DISPLAY_CURRENCIES else "USD"
        return {
            "real_estate": compute_real_estate_summary(runtime.repo, currency=active_ccy, period=period),
            "net_worth": compute_net_worth_summary(runtime.repo, currency=active_ccy, persist_snapshot=persist_snapshot),
        }

    @_app_tool("app_upsert_property")
    def app_upsert_property(
        payload: dict[str, Any],
        currency: str | None = None,
        period: str = "TTM",
    ) -> dict[str, Any]:
        """Create or update a property (`active=false` marks it sold) and return refreshed real_estate + net_worth."""
        period = normalize_real_estate_period(period)  # validate before mutating
        with runtime._lifecycle_lock, runtime.shared_ledger("app_upsert_property"):
            prop = _validate_property_upsert(payload, persist_net_worth=False)
            return {
                "status": "saved",
                "property": prop,
                **_real_estate_refresh_bundle(currency, period, persist_snapshot=True, refresh_history=True),
            }

    def _delete_re_entity(
        entity_id: str,
        *,
        id_key: str,
        delete_fn: Any,
        currency: str | None,
        period: str,
        refresh_snapshot_and_history: bool,
    ) -> dict[str, Any]:
        norm_period = normalize_real_estate_period(period)
        clean_id = str(entity_id or "").strip()
        if not clean_id:
            raise ValueError(f"{id_key} is required.")
        with runtime._lifecycle_lock, runtime.shared_ledger(f"delete_{id_key}"):
            deleted = bool(delete_fn(clean_id))
            return {
                "status": "deleted" if deleted else "not_found",
                id_key: clean_id,
                **_real_estate_refresh_bundle(
                    currency,
                    norm_period,
                    persist_snapshot=deleted and refresh_snapshot_and_history,
                    refresh_history=deleted and refresh_snapshot_and_history,
                ),
            }

    @_app_tool("app_delete_property")
    def app_delete_property(
        property_id: str,
        currency: str | None = None,
        period: str = "TTM",
    ) -> dict[str, Any]:
        """Delete a property and its cascaded mortgages/cashflows/ledger entries from the local ledger."""
        return _delete_re_entity(
            property_id,
            id_key="property_id",
            delete_fn=lambda pid: runtime.repo.delete_property(pid),
            currency=currency,
            period=period,
            refresh_snapshot_and_history=True,
        )

    @_app_tool("app_upsert_mortgage")
    def app_upsert_mortgage(
        payload: dict[str, Any],
        currency: str | None = None,
        period: str = "TTM",
    ) -> dict[str, Any]:
        """Create or update a mortgage linked to a property and return refreshed real_estate + net_worth."""
        period = normalize_real_estate_period(period)  # validate before mutating
        with runtime._lifecycle_lock, runtime.shared_ledger("app_upsert_mortgage"):
            mtg = _validate_mortgage_upsert(payload, persist_net_worth=False)
            return {
                "status": "saved",
                "mortgage": mtg,
                **_real_estate_refresh_bundle(currency, period, persist_snapshot=True, refresh_history=True),
            }

    @_app_tool("app_delete_mortgage")
    def app_delete_mortgage(
        mortgage_id: str,
        currency: str | None = None,
        period: str = "TTM",
    ) -> dict[str, Any]:
        """Delete a mortgage from the local SQLite ledger."""
        return _delete_re_entity(
            mortgage_id,
            id_key="mortgage_id",
            delete_fn=lambda mid: runtime.repo.delete_mortgage(mid),
            currency=currency,
            period=period,
            refresh_snapshot_and_history=True,
        )

    @_app_tool("app_upsert_property_portal")
    def app_upsert_property_portal(
        payload: dict[str, Any],
        currency: str | None = None,
        period: str = "TTM",
    ) -> dict[str, Any]:
        """Create or update a real estate portal (PM, Mortgage Servicer, or HOA) with optional multi-property links."""
        period = normalize_real_estate_period(period)  # validate before mutating
        with runtime._lifecycle_lock, runtime.shared_ledger("app_upsert_property_portal"):
            portal = _validate_portal_upsert(payload)
            return {"status": "saved", "portal": portal, **_real_estate_refresh_bundle(currency, period)}

    @_app_tool("app_delete_property_portal")
    def app_delete_property_portal(
        portal_id: str,
        currency: str | None = None,
        period: str = "TTM",
    ) -> dict[str, Any]:
        """Delete a real estate portal from the local SQLite ledger (unlinking properties/mortgages cleanly)."""
        return _delete_re_entity(
            portal_id,
            id_key="portal_id",
            delete_fn=lambda pid: runtime.repo.delete_property_portal(pid),
            currency=currency,
            period=period,
            refresh_snapshot_and_history=False,
        )

    @_app_tool("app_upsert_property_ledger_entry")
    def app_upsert_property_ledger_entry(
        payload: dict[str, Any],
        currency: str | None = None,
        period: str = "TTM",
    ) -> dict[str, Any]:
        """Create or update a mortgage, HOA, or direct property expense entry from the Real Estate tab."""
        period = normalize_real_estate_period(period)  # validate before mutating
        with runtime._lifecycle_lock, runtime.shared_ledger("app_upsert_property_ledger_entry"):
            ids = _validate_ledger_entries_upsert(payload)
            return {
                "status": "saved",
                "entry_id": ids[0],
                "recorded_count": len(ids),
                **_real_estate_refresh_bundle(currency, period, refresh_history=True),
            }

    @_app_tool("app_delete_property_ledger_entry")
    def app_delete_property_ledger_entry(
        entry_id: StrictInt,
        currency: str | None = None,
        period: str = "TTM",
    ) -> dict[str, Any]:
        """Delete a property ledger entry by ID from the Real Estate tab."""
        period = normalize_real_estate_period(period)  # validate before mutating
        if isinstance(entry_id, bool) or not isinstance(entry_id, int) or not (1 <= entry_id <= _SQLITE_MAX_INT64):
            raise ValueError("entry_id must be a positive 64-bit integer.")
        with runtime._lifecycle_lock, runtime.shared_ledger("app_delete_property_ledger_entry"):
            deleted = runtime.repo.delete_property_ledger_entry(entry_id)
            return {
                "status": "deleted" if deleted else "not_found",
                "entry_id": entry_id,
                **_real_estate_refresh_bundle(currency, period, refresh_history=deleted),
            }
