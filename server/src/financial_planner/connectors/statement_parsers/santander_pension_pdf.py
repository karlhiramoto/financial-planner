"""Deterministic parser for Santander Pension (Spain) & Santander Seguros statement PDFs.

Supports:
- Santander Pensiones (`EXTRACTO DE MOVIMIENTOS` — quarterly statements & `Listado completo`):
  - Extracts Fund/Plan/Subplan IDs, valuation date, consolidated rights (`Derecho consolidado`),
    total units (`Unidades de Cuenta Totales`), unit NAV (`Valor Unidad de Cuenta`),
    cumulative contributions/transfers-in cost basis, and individual movement rows.
- Santander Seguros (`SEGURO MIXTO` / `EXTRACTO DE OPERACIONES` — quarterly insurance-linked pension):
  - Extracts masked policy ID (`...last4`), valuation date, and accumulated fund balance (`Fondo individual acumulado`).

All accounts are created/updated as `eu_pension` (`tax_bucket = "eu_pension"`, `currency = "EUR"`)
with PII-free IDs and monotonic `balance_as_of` guards.
"""

from __future__ import annotations

from datetime import date
import hashlib
import re
import sqlite3
import stat
from pathlib import Path
from typing import Any

from ...db.repository import LedgerRepository, utc_now_iso
from ...util.currency import DEFAULT_FX_USD_PER_EUR
from ._common import parse_number
from .broker_csv_ofx import _ensure_import_account, _resolve_import_institution_id

MAX_SANTANDER_PDF_BYTES = 25 * 1024 * 1024
MAX_SANTANDER_PDF_PAGES = 40
MAX_SANTANDER_TEXT_CHARS = 500_000

# ── Pension Plan (`EXTRACTO DE MOVIMIENTOS`) regexes ──────────────────────
_EXTRACTO_MARKER_RE = re.compile(r"\bEXTRACTO\s+DE\s+MOVIMIENTOS\b", re.IGNORECASE)
_SANTANDER_BRAND_RE = re.compile(r"\bSANTANDER\b", re.IGNORECASE)
_PENSION_METRIC_RE = re.compile(
    r"(?:\bSANTANDER\s+(?:PENSIONES|COLECTIVOS)\b|Derecho\s+consolidado\s+al\s+final\s+del\s+per[ií]odo)",
    re.IGNORECASE,
)
_FONDO_RE = re.compile(
    r"^\s*FONDO\s+(\d+)\s+(SANTANDER\s+[A-ZÁÉÍÓÚÑÜ0-9\s.\-]{2,50}?)(?:\s{2,}|\s+(?=[A-ZÁÉÍÓÚÑÜ][a-záéíóúñü])|$)",
    re.MULTILINE,
)
_FONDO_NUM_RE = re.compile(r"\bFONDO\s+(\d+)\b", re.IGNORECASE)
_PLAN_RE = re.compile(
    r"^\s*PLAN\s+(\d+)\s+([A-ZÁÉÍÓÚÑÜ0-9][A-ZÁÉÍÓÚÑÜ0-9\s.\-/]{2,45}?)"
    r"(?:\s{2,}|\s+(?:URB\.|CALLE|AV\.|AVDA\.|PLAZA|PASEO|RONDA|CTRA\.|CARRETERA|TRAVES[IÍ]A|C/)|$)",
    re.MULTILINE,
)
_PLAN_NUM_RE = re.compile(r"\bPLAN\s+(\d+)\b", re.IGNORECASE)
_SUBPLAN_RE = re.compile(r"^\s*(\d{3})\s+[A-Z0-9]", re.MULTILINE)
_DATOS_DATE_RE = re.compile(r"DATOS\s+ECON[ÓO]MICOS\s+AL\s+(\d{2})\.(\d{2})\.(\d{4})", re.IGNORECASE)
_PERIODO_HASTA_RE = re.compile(
    r"OPERACIONES\s+REALIZADAS\s+DESDE\s+\d{2}\.\d{2}\.\d{4}\s+HASTA\s+(\d{2})\.(\d{2})\.(\d{4})",
    re.IGNORECASE,
)
_HEADER_DATE_RE = re.compile(r"EXTRACTO\s+DE\s+MOVIMIENTOS\s+(\d{2})/(\d{2})/(\d{4})", re.IGNORECASE)
_DERECHO_FINAL_RE = re.compile(
    r"Derecho\s+consolidado\s+al\s+final\s+del\s+per[ií]odo\s+(-?[\d.]+,\d{2})",
    re.IGNORECASE,
)
_UNIDADES_TOTALES_RE = re.compile(
    r"Unidades\s+de\s+Cuenta\s+Totales\s+(-?[\d.]+,\d+)",
    re.IGNORECASE,
)
_VALOR_UNIDAD_RE = re.compile(
    r"Valor\s+Unidad\s+de\s+Cuenta\s+al\s+final\s+del\s+per[ií]odo\s+([\d.]+,\d+)",
    re.IGNORECASE,
)
_APORTACIONES_TOTALES_RE = re.compile(
    r"Aportaciones\s+totales\s+([\d.]+,\d{2})",
    re.IGNORECASE,
)
_INGRESO_TRASPASO_RE = re.compile(
    r"Ingreso\s+por\s+Traspaso\s+D\.C\.\s+([\d.]+,\d{2})",
    re.IGNORECASE,
)
_OP_LINE_RE = re.compile(
    r"^\s*(\d{2}\.\d{2}\.\d{4})\s+(\d{2}\.\d{2}\.\d{4})\s+(.+?)\s+(-?[\d.]+,\d{2})\s+(-?[\d.]+,\d+)\s+([\d.]+,\d+)\s*$"
)

# ── Insurance Policy (`SANTANDER SEGUROS`) regexes ────────────────────────
_SEGUROS_MARKER_RE = re.compile(r"\bSANTANDER\s+SEGUROS\b", re.IGNORECASE)
_SEGUROS_OPERACIONES_RE = re.compile(
    r"(?:\bEXTRACTO\s+DE\s+OPERACIONES\b|Fondo\s+individual\s+acumulado\s+a)",
    re.IGNORECASE,
)
_POLIZA_RE = re.compile(r"N\.?[º°o]\.?\s*P[óo]liza\s*:\s*([\d.\-\s]{4,30})", re.IGNORECASE)
_FONDO_ACUM_RE = re.compile(
    r"Fondo\s+individual\s+acumulado\s+a\s+(\d{2})/(\d{2})/(\d{4})\s*:\s*(-?[\d.]+,\d{2})\s*€?",
    re.IGNORECASE,
)


def _dot_date_to_iso(dd: str, mm: str, yyyy: str) -> str | None:
    try:
        return date(int(yyyy), int(mm), int(dd)).isoformat()
    except ValueError:
        return None


def _clean_plan_label(raw: str) -> str:
    cleaned = re.sub(r"\s+", " ", raw).strip(" -.,/")
    return cleaned[:48] if cleaned else "Santander Pension"


def parse_santander_pension_text(text: str) -> dict[str, Any] | None:
    """Parse Santander Pensiones (`EXTRACTO DE MOVIMIENTOS`) or Santander Seguros text.

    Returns a normalized dict with `"kind"` (`"pension_plan"` or `"insurance_policy"`),
    or `None` if the text does not match either Santander Pension format.
    """
    if not text or not text.strip():
        return None

    # 1. Pension Plan (`EXTRACTO DE MOVIMIENTOS`)
    if _EXTRACTO_MARKER_RE.search(text) and _SANTANDER_BRAND_RE.search(text) and _PENSION_METRIC_RE.search(text):
        derecho_m = _DERECHO_FINAL_RE.search(text)
        unidades_m = _UNIDADES_TOTALES_RE.search(text)
        if not derecho_m or not unidades_m:
            return None

        date_m = _DATOS_DATE_RE.search(text) or _PERIODO_HASTA_RE.search(text) or _HEADER_DATE_RE.search(text)
        if not date_m:
            return None
        as_of_date = _dot_date_to_iso(date_m.group(1), date_m.group(2), date_m.group(3))
        if as_of_date is None:
            return None

        fondo_m = _FONDO_RE.search(text)
        fondo_num_m = _FONDO_NUM_RE.search(text)
        fund_num = fondo_m.group(1) if fondo_m else (fondo_num_m.group(1) if fondo_num_m else "000")
        fund_name = _clean_plan_label(fondo_m.group(2)) if fondo_m else f"Santander Fund {fund_num}"

        plan_m = _PLAN_RE.search(text)
        plan_num_m = _PLAN_NUM_RE.search(text)
        plan_num = plan_m.group(1) if plan_m else (plan_num_m.group(1) if plan_num_m else "000")
        plan_name = _clean_plan_label(plan_m.group(2)) if plan_m else f"Santander Plan {plan_num}"

        subplan_num = ""
        if plan_num_m:
            tail = text[plan_num_m.end() : plan_num_m.end() + 400]
            sub_m = _SUBPLAN_RE.search(tail)
            if sub_m:
                subplan_num = sub_m.group(1)

        mv_local = round(parse_number(derecho_m.group(1), eu_locale=True), 2)
        units = parse_number(unidades_m.group(1), eu_locale=True)
        nav_m = _VALOR_UNIDAD_RE.search(text)
        nav = parse_number(nav_m.group(1), eu_locale=True) if nav_m else (round(mv_local / units, 5) if abs(units) > 1e-9 else 0.0)

        aport_m = _APORTACIONES_TOTALES_RE.search(text)
        trasp_m = _INGRESO_TRASPASO_RE.search(text)
        aport_total = parse_number(aport_m.group(1), eu_locale=True) if aport_m else 0.0
        trasp_total = parse_number(trasp_m.group(1), eu_locale=True) if trasp_m else 0.0
        cost_basis_local = round(aport_total + trasp_total, 2) if (aport_total > 0.0 or trasp_total > 0.0) else 0.0

        operations: list[dict[str, Any]] = []
        for raw_line in text.splitlines():
            op_m = _OP_LINE_RE.match(raw_line)
            if not op_m:
                continue
            op_date_raw, _val_date_raw, concept, amt_raw, units_raw, _nav_raw = op_m.groups()
            if op_date_raw.startswith("99.") or "SALDO ANTERIOR" in concept.upper():
                continue
            dd, mm, yyyy = op_date_raw.split(".")
            booking_date = _dot_date_to_iso(dd, mm, yyyy)
            if booking_date is None:
                continue
            amt_eur = round(parse_number(amt_raw, eu_locale=True), 2)
            op_units = parse_number(units_raw, eu_locale=True)
            clean_concept = re.sub(r"\s+", " ", concept).strip()
            concept_u = clean_concept.upper()
            if "TRASPASO" in concept_u or "TRASLADO" in concept_u:
                tx_type = "transfer"
            elif amt_eur >= 0.0:
                tx_type = "deposit"
            else:
                tx_type = "withdrawal"
            operations.append(
                {
                    "booking_date": booking_date,
                    "concept": clean_concept,
                    "amount_local": amt_eur,
                    "units": op_units,
                    "tx_type": tx_type,
                }
            )

        return {
            "kind": "pension_plan",
            "as_of_date": as_of_date,
            "fund_num": fund_num,
            "fund_name": fund_name,
            "plan_num": plan_num,
            "plan_name": plan_name,
            "subplan_num": subplan_num,
            "market_value_local": mv_local,
            "quantity": units,
            "market_price_local": nav,
            "cost_basis_local": cost_basis_local,
            "operations": operations,
        }

    # 2. Insurance-linked Pension Policy (`SANTANDER SEGUROS`)
    if _SEGUROS_MARKER_RE.search(text) and _SEGUROS_OPERACIONES_RE.search(text):
        poliza_m = _POLIZA_RE.search(text)
        acum_m = _FONDO_ACUM_RE.search(text)
        if not poliza_m or not acum_m:
            return None
        policy_digits = re.sub(r"\D+", "", poliza_m.group(1))
        if not policy_digits:
            return None
        as_of_date = _dot_date_to_iso(acum_m.group(1), acum_m.group(2), acum_m.group(3))
        if as_of_date is None:
            return None
        mv_local = round(parse_number(acum_m.group(4), eu_locale=True), 2)
        return {
            "kind": "insurance_policy",
            "as_of_date": as_of_date,
            "policy_digits": policy_digits,
            "market_value_local": mv_local,
        }

    return None


def parse_santander_pension_pdf(
    path: Path,
    repo: LedgerRepository,
    *,
    document_id: int,
    parser_hint: str = "auto",
    portal_id: str | None = None,
    fx_usd_per_eur: float = DEFAULT_FX_USD_PER_EUR,
    conn: sqlite3.Connection,
) -> tuple[str, dict[str, Any]] | None:
    """Parse a Santander Pensiones or Santander Seguros statement PDF into `eu_pension` accounts & holdings."""
    _ = parser_hint
    try:
        st = path.lstat()
        if not stat.S_ISREG(st.st_mode) or st.st_size > MAX_SANTANDER_PDF_BYTES:
            return None
    except OSError:
        return None

    try:
        import pdfplumber

        pages_text: list[str] = []
        with pdfplumber.open(path) as pdf:
            for idx, page in enumerate(pdf.pages):
                if idx >= MAX_SANTANDER_PDF_PAGES:
                    break
                pages_text.append(page.extract_text() or "")
        full_text = "\n".join(pages_text)[:MAX_SANTANDER_TEXT_CHARS]
    except Exception:
        return None

    parsed = parse_santander_pension_text(full_text)
    if parsed is None:
        return None

    # Resolve specific pension/portal hints first so an unrelated Santander bank institution
    # (`santander`) does not collide and cause a silent fallback to `statement_imports`.
    inst_id = "statement_imports"
    for hint_group in (
        [portal_id] if portal_id and portal_id.strip() else [],
        ["santanderassetmanagement", "santander pension", "santander seguros"],
        ["santander"],
    ):
        if not hint_group:
            continue
        candidate = _resolve_import_institution_id(repo, conn=conn, hints=hint_group)
        if candidate != "statement_imports":
            inst_id = candidate
            break
    as_of_date: str = parsed["as_of_date"]
    mv_local = float(parsed["market_value_local"])
    eff_fx = fx_usd_per_eur if fx_usd_per_eur > 0 else DEFAULT_FX_USD_PER_EUR
    mv_usd = round(mv_local * eff_fx, 2)

    existing_accounts = {a["id"]: a for a in repo.list_accounts(active_only=False, conn=conn)}
    txs_ingested = 0

    if parsed["kind"] == "pension_plan":
        fund_num = str(parsed["fund_num"])
        plan_num = str(parsed["plan_num"])
        subplan_num = str(parsed["subplan_num"])
        suffix_part = f"_{subplan_num}" if subplan_num else ""
        account_id = f"santander_pension_{fund_num}_{plan_num}{suffix_part}"
        account_name = str(parsed["plan_name"])
        ticker = f"MANUAL:SANTANDER_FP_{fund_num}_{plan_num}"
        holding_name = str(parsed["fund_name"])
        asset_category = "European Equity" if re.search(r"\bRV\b", holding_name, re.IGNORECASE) else "Multi-Asset"
        qty = float(parsed["quantity"])
        nav = float(parsed["market_price_local"])
        cost_basis_local = float(parsed["cost_basis_local"])
    else:
        policy_digits = str(parsed["policy_digits"])
        last4 = policy_digits[-4:]
        account_id = f"santander_seguros_{last4}"
        account_name = f"Santander Seguros (...{last4})"
        ticker = f"MANUAL:SANTANDER_SEG_{last4}"
        holding_name = f"Santander Seguros Póliza (...{last4})"
        asset_category = "Multi-Asset"
        qty = 1.0 if mv_local > 0.0 else 0.0
        nav = mv_local
        cost_basis_local = 0.0

    prev_acc = existing_accounts.get(account_id)
    prev_as_of = str(prev_acc.get("balance_as_of") or "") if prev_acc else ""
    eff_as_of = as_of_date if as_of_date >= prev_as_of else prev_as_of

    _ensure_import_account(
        repo,
        account_id=account_id,
        name=account_name,
        account_type="eu_pension",
        tax_bucket="eu_pension",
        currency="EUR",
        balance_local=0.0,
        balance_as_of=eff_as_of,
        target_institution_id=inst_id,
        conn=conn,
    )

    repo.upsert_holding(
        {
            "account_id": account_id,
            "as_of_date": as_of_date,
            "ticker": ticker,
            "normalized_ticker": ticker,
            "name": holding_name,
            "asset_category": asset_category,
            "currency": "EUR",
            "quantity": qty if mv_local > 0.0 else 0.0,
            "market_price_local": nav,
            "market_value_local": mv_local,
            "market_value_usd": mv_usd,
            "market_value_eur": mv_local,
            "cost_basis_local": cost_basis_local if mv_local > 0.0 else 0.0,
            "source": "santander_pension_pdf",
            "source_document_id": document_id,
        },
        conn=conn,
    )

    seen_op_sigs: dict[str, int] = {}
    for op in parsed.get("operations") or []:
        base_sig = f"santander:{account_id}:{op['booking_date']}:{op['concept']}:{op['amount_local']:.2f}:{op['units']:.5f}"
        occ = seen_op_sigs.get(base_sig, 0) + 1
        seen_op_sigs[base_sig] = occ
        sig = base_sig if occ == 1 else f"{base_sig}#{occ}"
        ext_tx_id = hashlib.sha256(sig.encode("utf-8")).hexdigest()[:24]
        repo.upsert_transaction(
            {
                "account_id": account_id,
                "external_tx_id": ext_tx_id,
                "booking_date": op["booking_date"],
                "amount_local": op["amount_local"],
                "currency": "EUR",
                "merchant": holding_name,
                "description": op["concept"],
                "category": "Transfer" if op["tx_type"] == "transfer" else "Pension Contribution",
                "tx_type": op["tx_type"],
                "source": "santander_pension_pdf",
                "source_document_id": document_id,
            },
            conn=conn,
        )
        txs_ingested += 1

    summary: dict[str, Any] = {
        "record_type": "holdings",
        "profile": "santander_pension_pdf",
        "kind": parsed["kind"],
        "as_of_date": as_of_date,
        "accounts": [account_id],
        "holdings_ingested": 1,
        "transactions_ingested": txs_ingested,
        "market_value_eur": mv_local,
        "synced_at": utc_now_iso(),
    }
    return "santander_pension_pdf", summary
