"""Unit tests for the dedicated Bank of America deposit & credit card CSV parser."""

from __future__ import annotations

from pathlib import Path

from financial_planner.connectors.gdrive_statements import ingest_document_manifest
from financial_planner.connectors.statement_parsers.bankofamerica_csv import (
    parse_bankofamerica_csv,
)
from financial_planner.connectors.statement_parsers.registry import dispatch_statement_parser
from financial_planner.db.repository import LedgerRepository


def _setup_repo(tmp_path: Path, *, with_boa_inst: bool = True) -> LedgerRepository:
    repo = LedgerRepository(tmp_path / "ledger.db")
    if with_boa_inst:
        with repo.connect() as conn:
            repo.upsert_institution(
                {
                    "id": "bankofamerica",
                    "name": "Bank of America",
                    "connector_type": "browser_fallback",
                    "country_group": "US",
                    "enabled": 1,
                },
                conn=conn,
            )
    return repo


def _seed_doc(repo: LedgerRepository, filename: str, *, idx: int) -> int:
    with repo.connect() as conn:
        cur = conn.execute(
            """
            INSERT INTO ingested_documents (source_type, filename, file_hash_sha256, status, ingested_at)
            VALUES ('browser_download', ?, ?, 'pending', '2026-12-18T00:00:00Z')
            """,
            (filename, f"{idx:064x}"),
        )
        assert cur.lastrowid is not None
        return int(cur.lastrowid)


_SAMPLE_CHECKING_CSV = """\
Description,,Summary Amt.
Beginning balance as of 06/20/2025,,"5,000.00"
Total credits,,"1,200.50"
Total debits,,"-450.25"
Ending balance as of 12/18/2026,,"5,750.25"

Date,Description,Amount,Running Bal.
06/20/2025,Beginning balance as of 06/20/2025,,"5,000.00"
06/24/2025,"PAYROLL DEPOSIT EXAMPLE CO","1,200.50","6,200.50"
06/30/2025,"UTILITY PAYMENT EXAMPLE","-200.25","6,000.25"
07/01/2025,"Online scheduled transfer to SAV 1111","-250.00","5,750.25"
"""

_SAMPLE_SAVINGS_CSV = """\
Description,,Summary Amt.
Beginning balance as of 06/20/2025,,"1,000.00"
Total credits,,"250.50"
Total debits,,"0.00"
Ending balance as of 12/18/2026,,"1,250.50"

Date,Description,Amount,Running Bal.
06/20/2025,Beginning balance as of 06/20/2025,,"1,000.00"
07/01/2025,"Online scheduled transfer from CHK 1111","250.00","1,250.00"
07/15/2025,"Interest Earned","0.50","1,250.50"
"""

_SAMPLE_CC_CSV = """\
Posted Date,Reference Number,Payee,Address,Amount
11/30/2026,24692166332408582179999,"SAMPLE STREAMING SERVICE","800-555-0100 CA",-14.99
12/01/2026,24692166332408582178888,"PAYMENT - THANK YOU","",100.00
12/05/2026,24692166332408582177777,"SAMPLE MERCHANT REFUND","800-555-0199 CA",14.99
"""


def test_deposit_checking_and_savings_canonical_ids_and_rename_stability(tmp_path: Path) -> None:
    """Checking and savings sharing last-4 stay separate, while rename variants map to one canonical ID."""
    repo = _setup_repo(tmp_path)
    chk_v1 = tmp_path / "boa_adv_plus_checking_1111_2026-12-18.csv"
    chk_v2 = tmp_path / "boa_checking_1111_12-18-2026.csv"
    chk_v3 = tmp_path / "boa_checking_1111_2026-12-18 (1).csv"
    sav_path = tmp_path / "boa_regular_savings_1111_2026-12-18.csv"
    for p in (chk_v1, chk_v2, chk_v3):
        p.write_text(_SAMPLE_CHECKING_CSV, encoding="utf-8")
    sav_path.write_text(_SAMPLE_SAVINGS_CSV, encoding="utf-8")
    doc1 = _seed_doc(repo, chk_v1.name, idx=1)
    doc2 = _seed_doc(repo, chk_v2.name, idx=2)
    doc3 = _seed_doc(repo, chk_v3.name, idx=3)
    doc4 = _seed_doc(repo, sav_path.name, idx=4)

    with repo.connect() as conn:
        res_v1 = dispatch_statement_parser(chk_v1, repo, document_id=doc1, conn=conn)
        res_v2 = dispatch_statement_parser(chk_v2, repo, document_id=doc2, conn=conn)
        res_v3 = dispatch_statement_parser(chk_v3, repo, document_id=doc3, conn=conn)
        res_sav = dispatch_statement_parser(sav_path, repo, document_id=doc4, conn=conn)

    assert res_v1 is not None and res_v2 is not None and res_v3 is not None and res_sav is not None
    assert res_v1[1]["accounts"] == ["boa_checking_1111"]
    assert res_v2[1]["accounts"] == ["boa_checking_1111"]
    assert res_v3[1]["accounts"] == ["boa_checking_1111"]
    assert res_sav[1]["accounts"] == ["boa_savings_1111"]
    assert res_v1[1]["transactions_ingested"] == 3  # Beginning balance row skipped
    assert res_v1[1]["ending_balance"] == 5750.25
    assert res_v1[1]["as_of_date"] == "2026-12-18"
    assert res_v1[1]["balance_updated"] is True

    with repo.connect() as conn:
        accounts = {a["id"]: a for a in repo.list_accounts(active_only=False, conn=conn)}
        assert set(accounts.keys()) == {"boa_checking_1111", "boa_savings_1111"}
        assert accounts["boa_checking_1111"]["institution_id"] == "bankofamerica"
        assert accounts["boa_checking_1111"]["account_type"] == "checking"
        assert accounts["boa_checking_1111"]["balance_local"] == 5750.25
        assert accounts["boa_savings_1111"]["account_type"] == "savings"
        assert accounts["boa_savings_1111"]["balance_local"] == 1250.50

        chk_tx_cnt = conn.execute(
            "SELECT COUNT(*) FROM transactions WHERE account_id = 'boa_checking_1111'"
        ).fetchone()[0]
        assert chk_tx_cnt == 3  # Deduplicated across all 3 rename variants

        bh = conn.execute(
            "SELECT account_id, as_of_date, cash_balance_local FROM account_balance_history ORDER BY account_id"
        ).fetchall()
        assert len(bh) == 2


def test_unnamed_files_and_bare_institution_default_route_to_needs_review(tmp_path: Path) -> None:
    """Default `stmt.csv`, `stmt (1).csv`, date-only CC CSVs, and bare institution defaults require review."""
    repo = _setup_repo(tmp_path)
    stmt_default = tmp_path / "stmt.csv"
    stmt_copy = tmp_path / "stmt (1).csv"
    cc_no_suffix = tmp_path / "2026-12-18_currentTransaction.csv"
    cc_month_year = tmp_path / "December2026.csv"
    stmt_default.write_text(_SAMPLE_CHECKING_CSV, encoding="utf-8")
    stmt_copy.write_text(_SAMPLE_SAVINGS_CSV, encoding="utf-8")
    cc_no_suffix.write_text(_SAMPLE_CC_CSV, encoding="utf-8")
    cc_month_year.write_text(_SAMPLE_CC_CSV, encoding="utf-8")

    with repo.connect() as conn:
        for idx, p in enumerate((stmt_default, stmt_copy, cc_no_suffix, cc_month_year), start=10):
            doc_id = _seed_doc(repo, p.name, idx=idx)
            # Even when manifest passes institution_id='bankofamerica' as default_account_id
            res = parse_bankofamerica_csv(
                p,
                repo,
                document_id=doc_id,
                default_account_id="bankofamerica",
                conn=conn,
            )
            assert res is not None
            assert res[0] == "bankofamerica_csv"
            assert res[1].get("requires_review") is True
            assert "accounts" not in res[1]

        assert repo.list_accounts(active_only=False, conn=conn) == []
        assert conn.execute("SELECT COUNT(*) FROM transactions").fetchone()[0] == 0


def test_aggregator_and_unrelated_america_institution_not_attached(tmp_path: Path) -> None:
    """Never attach BoA CSVs to aggregator connectors or generic 'America' institutions."""
    repo = _setup_repo(tmp_path, with_boa_inst=False)
    with repo.connect() as conn:
        repo.upsert_institution(
            {
                "id": "bankofamerica",
                "name": "Bank of America",
                "connector_type": "simplefin",
                "country_group": "US",
                "enabled": 1,
            },
            conn=conn,
        )
        repo.upsert_institution(
            {
                "id": "america_first",
                "name": "America First Credit Union",
                "connector_type": "browser_fallback",
                "country_group": "US",
                "enabled": 1,
            },
            conn=conn,
        )
    chk_path = tmp_path / "boa_checking_1111_2026-12-18.csv"
    chk_path.write_text(_SAMPLE_CHECKING_CSV, encoding="utf-8")
    doc_id = _seed_doc(repo, chk_path.name, idx=20)

    with repo.connect() as conn:
        res = parse_bankofamerica_csv(chk_path, repo, document_id=doc_id, conn=conn)
        assert res is not None
        assert res[1]["institution_id"] == "statement_imports"
        acct = conn.execute(
            "SELECT institution_id FROM accounts WHERE id = 'boa_checking_1111'"
        ).fetchone()
        assert acct is not None
        assert acct["institution_id"] == "statement_imports"


def test_reuses_existing_legacy_ofx_accounts_on_qfx_to_csv_migration(tmp_path: Path) -> None:
    """Migrating from BoA QFX to CSV reuses active `ofx_{type}_{tail4}` accounts without double-counting."""
    repo = _setup_repo(tmp_path)
    with repo.connect() as conn:
        repo.upsert_institution(
            {
                "id": "statement_imports",
                "name": "Statement Imports",
                "connector_type": "gdrive_folder",
                "country_group": "GLOBAL",
                "enabled": 1,
            },
            conn=conn,
        )
        repo.upsert_account(
            {
                "id": "ofx_checking_1111",
                "institution_id": "bankofamerica",
                "name": "OFX Checking (...1111)",
                "account_type": "checking",
                "tax_bucket": "cash",
                "currency": "USD",
                "balance_local": 5000.0,
                "balance_as_of": "2026-06-01",
                "active": 1,
            },
            conn=conn,
        )
        repo.upsert_account(
            {
                "id": "ofx_credit_card_3333",
                "institution_id": "statement_imports",
                "name": "OFX Credit Card (...3333)",
                "account_type": "credit_card",
                "tax_bucket": "debt",
                "currency": "USD",
                "balance_local": 25.0,
                "balance_as_of": "2026-11-01",
                "active": 1,
            },
            conn=conn,
        )

    chk_path = tmp_path / "boa_checking_1111_2026-12-18.csv"
    cc_path = tmp_path / "currentTransaction_3333.csv"
    chk_path.write_text(_SAMPLE_CHECKING_CSV, encoding="utf-8")
    cc_path.write_text(_SAMPLE_CC_CSV, encoding="utf-8")
    doc1 = _seed_doc(repo, chk_path.name, idx=30)
    doc2 = _seed_doc(repo, cc_path.name, idx=31)

    with repo.connect() as conn:
        res_chk = parse_bankofamerica_csv(chk_path, repo, document_id=doc1, conn=conn)
        res_cc = parse_bankofamerica_csv(cc_path, repo, document_id=doc2, conn=conn)
        assert res_chk is not None and res_cc is not None
        assert res_chk[1]["accounts"] == ["ofx_checking_1111"]
        assert res_cc[1]["accounts"] == ["ofx_credit_card_3333"]

        accounts = {a["id"]: a for a in repo.list_accounts(active_only=False, conn=conn)}
        assert set(accounts.keys()) == {"ofx_checking_1111", "ofx_credit_card_3333"}
        assert accounts["ofx_checking_1111"]["balance_local"] == 5750.25
        # Credit card CSV never overwrites existing card balance
        assert accounts["ofx_credit_card_3333"]["balance_local"] == 25.0


def test_deposit_monotonic_balance_guard(tmp_path: Path) -> None:
    """An older historical BoA deposit CSV never overwrites a newer account balance."""
    repo = _setup_repo(tmp_path)
    newer = tmp_path / "boa_checking_2222_2026-12-18.csv"
    older = tmp_path / "boa_checking_2222_2026-06-30.csv"
    newer.write_text(_SAMPLE_CHECKING_CSV, encoding="utf-8")
    older.write_text(
        _SAMPLE_CHECKING_CSV.replace("12/18/2026", "06/30/2026").replace("5,750.25", "4,100.00"),
        encoding="utf-8",
    )
    doc1 = _seed_doc(repo, newer.name, idx=40)
    doc2 = _seed_doc(repo, older.name, idx=41)

    with repo.connect() as conn:
        res_new = parse_bankofamerica_csv(newer, repo, document_id=doc1, conn=conn)
        res_old = parse_bankofamerica_csv(older, repo, document_id=doc2, conn=conn)

    assert res_new is not None and res_new[1]["balance_updated"] is True
    assert res_old is not None and res_old[1]["balance_updated"] is False

    with repo.connect() as conn:
        acct = conn.execute(
            "SELECT balance_local, balance_as_of FROM accounts WHERE id = 'boa_checking_2222'"
        ).fetchone()
        assert acct["balance_local"] == 5750.25
        assert acct["balance_as_of"] == "2026-12-18"


def test_malformed_amounts_and_empty_deposit_do_not_corrupt_ledger(tmp_path: Path) -> None:
    """Malformed numeric strings are rejected and empty deposit CSVs create no orphan account."""
    repo = _setup_repo(tmp_path)
    empty_bad = tmp_path / "boa_checking_4444_2026-12-18.csv"
    empty_bad.write_text(
        "Description,,Summary Amt.\n"
        'Ending balance as of 12/18/2026,,"N/A"\n'
        "\n"
        "Date,Description,Amount,Running Bal.\n"
        '12/10/2026,"CORRUPT ROW","--","100.00"\n'
        '12/11/2026,"NAN ROW","NaN","100.00"\n',
        encoding="utf-8",
    )
    doc1 = _seed_doc(repo, empty_bad.name, idx=50)
    with repo.connect() as conn:
        res = parse_bankofamerica_csv(empty_bad, repo, document_id=doc1, conn=conn)
        accts = repo.list_accounts(active_only=False, conn=conn)
        tx_count = conn.execute("SELECT COUNT(*) FROM transactions").fetchone()[0]

    assert res is None
    assert accts == []
    assert tx_count == 0


def test_duplicate_same_day_deposit_transactions_preserved(tmp_path: Path) -> None:
    """Two identical same-day deposit transactions persist as two distinct rows."""
    repo = _setup_repo(tmp_path)
    dup_path = tmp_path / "boa_checking_4444_2026-12-18.csv"
    dup_path.write_text(
        "Description,,Summary Amt.\n"
        'Ending balance as of 12/18/2026,,"90.00"\n'
        "\n"
        "Date,Description,Amount,Running Bal.\n"
        '12/15/2026,"COFFEE SHOP","-5.00","95.00"\n'
        '12/15/2026,"COFFEE SHOP","-5.00","90.00"\n',
        encoding="utf-8",
    )
    doc1 = _seed_doc(repo, dup_path.name, idx=51)
    doc2 = _seed_doc(repo, dup_path.name, idx=52)
    with repo.connect() as conn:
        res1 = parse_bankofamerica_csv(dup_path, repo, document_id=doc1, conn=conn)
        res2 = parse_bankofamerica_csv(dup_path, repo, document_id=doc2, conn=conn)
        assert res1 is not None and res2 is not None
        assert res1[1]["accounts"] == ["boa_checking_4444"]
        cnt = conn.execute(
            "SELECT COUNT(*) FROM transactions WHERE account_id = 'boa_checking_4444'"
        ).fetchone()[0]
    assert cnt == 2


def test_credit_card_csv_dedup_transfer_tx_type_and_no_reference_leak(tmp_path: Path) -> None:
    """CC CSV routes to debt account, books positive payments/refunds as transfer (not income), and hashes refs."""
    repo = _setup_repo(tmp_path)
    cc_path = tmp_path / "currentTransaction_3333.csv"
    cc_path.write_text(_SAMPLE_CC_CSV, encoding="utf-8")
    doc1 = _seed_doc(repo, cc_path.name, idx=60)
    doc2 = _seed_doc(repo, cc_path.name, idx=61)

    with repo.connect() as conn:
        res1 = dispatch_statement_parser(cc_path, repo, document_id=doc1, conn=conn)
        res2 = dispatch_statement_parser(cc_path, repo, document_id=doc2, conn=conn)

    assert res1 is not None and res2 is not None
    assert res1[0] == "bankofamerica_csv"
    assert res1[1]["profile"] == "bankofamerica_credit_card_csv"
    assert res1[1]["accounts"] == ["boa_cc_3333"]
    assert res1[1]["transactions_ingested"] == 3

    with repo.connect() as conn:
        acct = conn.execute(
            "SELECT institution_id, account_type, tax_bucket, balance_local FROM accounts WHERE id = 'boa_cc_3333'"
        ).fetchone()
        assert acct is not None
        assert acct["institution_id"] == "bankofamerica"
        assert acct["account_type"] == "credit_card"
        assert acct["tax_bucket"] == "debt"
        assert acct["balance_local"] == 0.0

        txs = conn.execute(
            "SELECT external_tx_id, description, category, tx_type, amount_local "
            "FROM transactions WHERE account_id = 'boa_cc_3333' ORDER BY booking_date"
        ).fetchall()
        assert len(txs) == 3
        assert txs[0]["tx_type"] == "spend"
        assert txs[1]["tx_type"] == "transfer"
        assert txs[1]["category"] == "Transfer"
        assert txs[2]["tx_type"] == "transfer"
        for tx in txs:
            assert tx["tx_type"] != "income"
            for ref in ("24692166332408582179999", "24692166332408582178888", "24692166332408582177777"):
                assert ref not in str(tx["description"])
                assert ref not in str(tx["external_tx_id"])


def test_masks_long_digits_in_filename(tmp_path: Path) -> None:
    """Long digit runs in filenames are masked down to their last 4 digits."""
    repo = _setup_repo(tmp_path)
    long_path = tmp_path / "boa_checking_123456789012_2026-12-18.csv"
    long_path.write_text(_SAMPLE_CHECKING_CSV, encoding="utf-8")
    doc1 = _seed_doc(repo, long_path.name, idx=70)

    with repo.connect() as conn:
        res_dep = parse_bankofamerica_csv(long_path, repo, document_id=doc1, conn=conn)

    assert res_dep is not None
    acc_id = res_dep[1]["accounts"][0]
    assert "123456789012" not in acc_id
    assert acc_id == "boa_checking_9012"


def test_negative_match_leaves_generic_bank_csv_to_fallback(tmp_path: Path) -> None:
    """A plain Date/Description/Amount CSV must not match `parse_bankofamerica_csv`."""
    repo = _setup_repo(tmp_path)
    other = tmp_path / "generic_bank.csv"
    other.write_text("Date,Description,Amount\n2026-12-01,COFFEE SHOP,-4.50\n", encoding="utf-8")
    doc1 = _seed_doc(repo, other.name, idx=80)

    with repo.connect() as conn:
        boa_res = parse_bankofamerica_csv(other, repo, document_id=doc1, conn=conn)
        auto_res = dispatch_statement_parser(other, repo, document_id=doc1, conn=conn)

    assert boa_res is None
    assert auto_res is not None
    assert auto_res[0] == "bank_csv_ofx"


def test_ingest_documents_marks_bankofamerica_fresh(tmp_path: Path) -> None:
    """Ingesting a BoA CSV with `source='browser_download'` marks `bankofamerica` fresh."""
    repo = _setup_repo(tmp_path)
    imports_dir = tmp_path / "imports"
    boa_dir = imports_dir / "manual" / "bankofamerica"
    boa_dir.mkdir(parents=True)
    csv_file = boa_dir / "boa_checking_1111_2026-12-18.csv"
    csv_file.write_text(_SAMPLE_CHECKING_CSV, encoding="utf-8")

    result = ingest_document_manifest(
        repo,
        source="browser_download",
        manifest=[{"local_path": str(csv_file), "filename": csv_file.name}],
        allowed_root=imports_dir,
    )
    assert result["parsed"] == 1
    assert result["needs_review_count"] == 0

    with repo.connect() as conn:
        inst = repo.get_institution("bankofamerica", conn=conn)
    assert inst is not None
    assert inst["last_sync_status"] == "ok"
    assert inst["last_synced_at"] is not None
