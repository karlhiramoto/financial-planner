"""Category-rule MCP App tools: rule upsert/delete, bulk categorization and rule preview.

The category label and transaction-type validators and the four `app_*` category tools moved verbatim
from `main.create_server` (Phase 5.7).
"""

from __future__ import annotations

from typing import Any

from pydantic import StrictBool, StrictInt

from ..constants import SQLITE_MAX_INT64 as _SQLITE_MAX_INT64
from ..engines.spending import (
    ALLOWED_RULE_TX_TYPES,
    BANKING_ACCOUNT_TYPES,
    BROKERAGE_PROTECTED_TX_TYPES,
    apply_categorization_and_dedup,
    compile_safe_category_regex,
    reset_rule_matched_transactions,
)
from ..engines.spending import (
    preview_category_rule as compute_category_rule_preview,
)
from ..tool_args import resolve_spending_window as _resolve_spending_window
from . import ToolContext


def register(ctx: ToolContext) -> None:
    runtime = ctx.runtime
    _app_tool = ctx.app_tool

    def _validate_category_label(raw: str) -> str:
        if not isinstance(raw, str):
            raise ValueError("category must be a string.")
        clean = raw.strip()
        if not clean:
            raise ValueError("category cannot be empty.")
        if len(clean) > 80:
            raise ValueError("category must be <= 80 characters.")
        if any(ord(ch) < 32 or ord(ch) == 127 for ch in clean):
            raise ValueError("category cannot contain control characters.")
        if clean.lower() == "__custom__":
            raise ValueError("category '__custom__' is reserved.")
        if clean.lower() == "uncategorized":
            return "Uncategorized"
        return clean

    def _validate_rule_tx_type(tx_type: str | None) -> str | None:
        if tx_type is None:
            return None
        if not isinstance(tx_type, str):
            raise ValueError("tx_type must be a string or null.")
        clean = tx_type.strip().lower()
        if not clean:
            return None
        if clean not in ALLOWED_RULE_TX_TYPES:
            raise ValueError(
                f"Unsupported tx_type '{clean}' for category rule. "
                f"Allowed values: {sorted(ALLOWED_RULE_TX_TYPES)}."
            )
        return clean

    @_app_tool("app_update_category_rule")
    def app_update_category_rule(
        pattern: str,
        category: str,
        tx_type: str | None = None,
        rule_id: StrictInt | None = None,
        priority: StrictInt | None = None,
        enabled: StrictBool = True,
        property_id: str | None = None,
    ) -> dict[str, Any]:
        """Persist or edit a transaction categorization rule eagerly from the UI and re-categorize banking rows."""
        if not isinstance(pattern, str):
            raise ValueError("pattern must be a string.")
        clean_pattern = pattern.strip()
        if not clean_pattern:
            raise ValueError("pattern and category cannot be empty.")
        clean_category = _validate_category_label(category)
        if clean_category == "Uncategorized":
            raise ValueError("Category rules cannot target 'Uncategorized'. Delete or disable conflicting rules instead.")
        compile_safe_category_regex(clean_pattern)
        clean_tx_type = _validate_rule_tx_type(tx_type)
        prop_supplied = property_id is not None
        clean_prop_id: str | None = None
        if prop_supplied:
            if not isinstance(property_id, str):
                raise ValueError("property_id must be a string or null.")
            clean_prop_id = property_id.strip() or None

        if rule_id is not None and (
            isinstance(rule_id, bool) or not isinstance(rule_id, int) or not (1 <= rule_id <= _SQLITE_MAX_INT64)
        ):
            raise ValueError("rule_id must be a positive 64-bit integer.")
        if priority is not None and (
            isinstance(priority, bool) or not isinstance(priority, int) or not (1 <= priority <= 10000)
        ):
            raise ValueError("priority must be an integer between 1 and 10000.")
        if not isinstance(enabled, bool):
            raise ValueError("enabled must be a boolean.")

        target_repo = runtime.repo
        with target_repo.immediate_transaction() as conn:
            saved_id, prev = target_repo.save_category_rule(
                pattern=clean_pattern,
                category=clean_category,
                tx_type=clean_tx_type,
                property_id=clean_prop_id,
                property_id_supplied=prop_supplied,
                priority=priority,
                rule_id=rule_id,
                enabled=enabled,
                conn=conn,
            )
            eff_priority = (
                int(prev["priority"])
                if (prev is not None and priority is None)
                else (priority if priority is not None else 100)
            )
            eff_property_id = (
                (clean_prop_id if prop_supplied else (prev.get("property_id") if prev is not None else None))
                if clean_tx_type in {"property_expense", "rent"}
                else None
            )
            if prev is not None and bool(prev.get("enabled", 1)) and (
                str(prev.get("pattern") or "") != clean_pattern
                or str(prev.get("category") or "") != clean_category
                or prev.get("tx_type") != clean_tx_type
                or prev.get("property_id") != eff_property_id
                or int(prev.get("priority") or 100) != eff_priority
                or not enabled
            ):
                reset_rule_matched_transactions(
                    target_repo,
                    old_pattern=str(prev["pattern"]),
                    old_category=str(prev["category"]),
                    old_tx_type=prev.get("tx_type"),
                    old_property_id=prev.get("property_id"),
                )
            if prev is not None:
                for dup in prev.get("_replaced_duplicates") or []:
                    if bool(dup.get("enabled", 1)):
                        reset_rule_matched_transactions(
                            target_repo,
                            old_pattern=str(dup["pattern"]),
                            old_category=str(dup["category"]),
                            old_tx_type=dup.get("tx_type"),
                            old_property_id=dup.get("property_id"),
                        )
            stats = apply_categorization_and_dedup(target_repo)
        return {
            "status": "saved",
            "rule_id": saved_id,
            "categorized_count": stats["categorized"],
        }

    @_app_tool("app_delete_category_rule")
    def app_delete_category_rule(rule_id: StrictInt, recategorize: StrictBool = True) -> dict[str, Any]:
        """Delete a category rule from the UI and optionally re-evaluate non-locked matching banking rows."""
        if isinstance(rule_id, bool) or not isinstance(rule_id, int) or not (1 <= rule_id <= _SQLITE_MAX_INT64):
            raise ValueError("rule_id must be a positive 64-bit integer.")
        if not isinstance(recategorize, bool):
            raise ValueError("recategorize must be a boolean.")

        target_repo = runtime.repo
        with target_repo.immediate_transaction() as conn:
            deleted = target_repo.delete_category_rule(rule_id, conn=conn)
            if deleted is None:
                raise ValueError(f"Category rule {rule_id} not found.")
            reset_count = 0
            recategorized_count = 0
            if recategorize and bool(deleted.get("enabled", 1)):
                reset_count = reset_rule_matched_transactions(
                    target_repo,
                    old_pattern=str(deleted["pattern"]),
                    old_category=str(deleted["category"]),
                    old_tx_type=deleted.get("tx_type"),
                    old_property_id=deleted.get("property_id"),
                )
                stats = apply_categorization_and_dedup(target_repo)
                recategorized_count = stats["categorized"]
        return {
            "status": "deleted",
            "rule_id": rule_id,
            "reset_count": reset_count,
            "recategorized_count": recategorized_count,
        }

    @_app_tool("app_categorize_transactions")
    def app_categorize_transactions(
        transaction_ids: list[StrictInt],
        category: str,
        tx_type: str | None = None,
        lock: StrictBool = True,
        property_id: str | None = None,
    ) -> dict[str, Any]:
        """Directly categorize one or more banking transactions with manual-override protection."""
        if not isinstance(transaction_ids, list) or not transaction_ids:
            raise ValueError("transaction_ids must be a non-empty list of transaction IDs.")
        if len(transaction_ids) > 500:
            raise ValueError("transaction_ids cannot exceed 500 items per call.")
        validated_ids: list[int] = []
        for raw_id in transaction_ids:
            if isinstance(raw_id, bool) or not isinstance(raw_id, int) or not (1 <= raw_id <= _SQLITE_MAX_INT64):
                raise ValueError("Every transaction_id must be a positive 64-bit integer.")
            validated_ids.append(raw_id)

        clean_category = _validate_category_label(category)
        clean_tx_type = _validate_rule_tx_type(tx_type)
        prop_supplied = property_id is not None
        clean_prop_id: str | None = None
        if prop_supplied:
            if not isinstance(property_id, str):
                raise ValueError("property_id must be a string or null.")
            clean_prop_id = property_id.strip() or None
        if not isinstance(lock, bool):
            raise ValueError("lock must be a boolean.")
        if clean_category == "Uncategorized" and lock:
            raise ValueError(
                "Cannot lock 'Uncategorized'; pass lock=False to unlock for automatic rules, or pick a category such as 'Other'."
            )

        target_repo = runtime.repo
        with target_repo.immediate_transaction() as conn:
            res = target_repo.categorize_transactions(
                validated_ids,
                clean_category,
                tx_type=clean_tx_type,
                property_id=clean_prop_id,
                property_id_supplied=prop_supplied,
                lock=lock,
                banking_account_types=BANKING_ACCOUNT_TYPES,
                protected_tx_types=BROKERAGE_PROTECTED_TX_TYPES,
                conn=conn,
            )
            recategorized_count = 0
            if not lock and clean_category == "Uncategorized":
                stats = apply_categorization_and_dedup(target_repo)
                recategorized_count = stats["categorized"]
        return {
            "status": "updated",
            "updated_count": res["updated_count"],
            "skipped_pending_tx_type_count": res["skipped_pending_tx_type_count"],
            "skipped_internal_transfer_tx_type_count": res["skipped_internal_transfer_tx_type_count"],
            "recategorized_count": recategorized_count,
            "category": clean_category,
            "tx_type": clean_tx_type,
            "property_id": (
                clean_prop_id
                if (prop_supplied and (clean_tx_type is None or clean_tx_type in {"property_expense", "rent"}))
                else None
            ),
            "locked": lock,
        }

    @_app_tool("app_preview_category_rule")
    def app_preview_category_rule(
        pattern: str,
        window: str | None = None,
        start_date: str | None = None,
        end_date: str | None = None,
        include_pending: StrictBool = False,
    ) -> dict[str, Any]:
        """Dry-run a regex category rule against banking transactions in the selected spending window."""
        if not isinstance(include_pending, bool):
            raise ValueError("include_pending must be a boolean.")
        if start_date is not None and not isinstance(start_date, str):
            raise ValueError("start_date must be a YYYY-MM-DD string.")
        if end_date is not None and not isinstance(end_date, str):
            raise ValueError("end_date must be a YYYY-MM-DD string.")
        if window is not None and not isinstance(window, str):
            raise ValueError("window must be a string.")
        s_start, s_end = _resolve_spending_window(window, start_date=start_date, end_date=end_date)
        return compute_category_rule_preview(
            runtime.repo,
            pattern=pattern,
            start_date=s_start,
            end_date=s_end,
            include_pending=include_pending,
        )
