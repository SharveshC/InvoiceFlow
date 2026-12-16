import os
import tempfile
from datetime import date
from decimal import Decimal

from django.contrib.auth.models import User
from django.test import TestCase

from .models import (
    AuditLog,
    BankTransaction,
    Company,
    Customer,
    IngestionJob,
    Membership,
    ReconciliationMatch,
    Invoice,
)
from .parsers import ingest_csv_for_job, parse_csv_bytes
from .reconciler import reconcile_transaction
from .tasks import process_ingestion_job


class ReconciliationParserAndEngineTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(
            username="owner@acme.com",
            email="owner@acme.com",
            password="Password123!",
        )
        self.company = Company.objects.create(
            name="Acme Solutions Pvt Ltd",
            email="billing@acme.com",
            phone="9876543210",
            address="Bengaluru, KA",
        )
        Membership.objects.create(user=self.user, company=self.company, role="OWNER")

        self.other_company = Company.objects.create(
            name="Other Corp",
            email="other@corp.com",
            phone="9111111111",
            address="Mumbai, MH",
        )
        self.other_customer = Customer.objects.create(
            company=self.other_company,
            name="Zenith Retail Pvt Ltd",
            email="ap@zenith.com",
            phone="9000000001",
            address="Mumbai",
        )
        self.other_invoice = Invoice.objects.create(
            company=self.other_company,
            customer=self.other_customer,
            invoice_number="INV-9001",
            issue_date=date(2026, 11, 1),
            due_date=date(2026, 11, 30),
            status="SENT",
            subtotal=Decimal("10000.00"),
            tax_amount=Decimal("0.00"),
            total=Decimal("10000.00"),
        )

        self.customer_alpha = Customer.objects.create(
            company=self.company,
            name="Alpha Tech Industries",
            email="finance@alphatech.in",
            phone="9888888881",
            address="Pune",
        )
        self.customer_beta = Customer.objects.create(
            company=self.company,
            name="Bharat Logistics Solutions",
            email="accounts@bharatlogistics.in",
            phone="9888888882",
            address="Delhi",
        )

    def test_hdfc_icici_csv_parsing_and_duplicate_row_hash_skip(self):
        hdfc_csv = (
            "Date,Narration,Chq./Ref.No.,Value Dt,Withdrawal Amt.,Deposit Amt.,Closing Balance\n"
            "15/11/2026,NEFT-HDFCN1234567890-ALPHA TECH INV-1001,HDFCN1234567890,15/11/2026,,10000.00,50000.00\n"
            "16/11/2026,IMPS-ICIC9988776655-OFFICE RENT,ICIC9988776655,16/11/2026,5000.00,,45000.00\n"
        ).encode("utf-8")

        job1 = IngestionJob.objects.create(company=self.company, file_name="hdfc_1.csv")
        txs1 = ingest_csv_for_job(job1, hdfc_csv)
        self.assertEqual(len(txs1), 2)
        self.assertEqual(job1.processed_rows, 2)
        self.assertEqual(job1.duplicates_skipped, 0)
        self.assertEqual(txs1[0].utr_number, "HDFCN1234567890")
        self.assertEqual(txs1[0].amount, Decimal("10000.00"))
        self.assertEqual(txs1[0].transaction_type, "CREDIT")
        self.assertEqual(txs1[1].transaction_type, "DEBIT")
        self.assertEqual(txs1[1].status, "IGNORED")

        # Re-upload overlapping statement -> 0 new rows, 2 duplicates skipped silently
        job2 = IngestionJob.objects.create(company=self.company, file_name="hdfc_overlap.csv")
        txs2 = ingest_csv_for_job(job2, hdfc_csv)
        self.assertEqual(len(txs2), 0)
        self.assertEqual(job2.processed_rows, 0)
        self.assertEqual(job2.duplicates_skipped, 2)
        self.assertEqual(BankTransaction.objects.filter(company=self.company).count(), 2)

        # Verify ICICI headers parse cleanly
        icici_csv = (
            "Transaction Date,Value Date,Transaction Remarks,Withdrawal Amount (INR ),Deposit Amount (INR ),Balance (INR )\n"
            "17/11/2026,17/11/2026,NEFT/ICIC00011223344/BHARAT LOGISTICS,,23600.00,73600.00\n"
        ).encode("utf-8")
        icici_rows = parse_csv_bytes(icici_csv)
        self.assertEqual(len(icici_rows), 1)
        self.assertEqual(icici_rows[0]["utr_number"], "ICIC00011223344")
        self.assertEqual(icici_rows[0]["amount"], Decimal("23600.00"))

    def test_three_tier_and_split_matching_and_tenant_isolation(self):
        # Tier 1: Exact invoice number & amount
        inv_exact = Invoice.objects.create(
            company=self.company,
            customer=self.customer_alpha,
            invoice_number="INV-1001",
            issue_date=date(2026, 11, 1),
            due_date=date(2026, 11, 30),
            status="SENT",
            total=Decimal("15000.00"),
        )
        # Tier 2A: 2% TDS u/s 194C (10000 * 0.98 = 9800.00)
        inv_194c = Invoice.objects.create(
            company=self.company,
            customer=self.customer_beta,
            invoice_number="INV-1002",
            issue_date=date(2026, 11, 2),
            due_date=date(2026, 11, 30),
            status="SENT",
            total=Decimal("10000.00"),
        )
        # Tier 2B: 10% TDS u/s 194J (20000 * 0.90 = 18000.00)
        inv_194j = Invoice.objects.create(
            company=self.company,
            customer=self.customer_alpha,
            invoice_number="INV-1003",
            issue_date=date(2026, 11, 3),
            due_date=date(2026, 11, 30),
            status="SENT",
            total=Decimal("20000.00"),
        )
        # Tier 2C: Split payment (3000 + 4500 = 7500)
        inv_split_1 = Invoice.objects.create(
            company=self.company,
            customer=self.customer_beta,
            invoice_number="INV-1004",
            issue_date=date(2026, 11, 4),
            due_date=date(2026, 11, 30),
            status="SENT",
            total=Decimal("3000.00"),
        )
        inv_split_2 = Invoice.objects.create(
            company=self.company,
            customer=self.customer_beta,
            invoice_number="INV-1005",
            issue_date=date(2026, 11, 5),
            due_date=date(2026, 11, 30),
            status="SENT",
            total=Decimal("4500.00"),
        )

        job = IngestionJob.objects.create(company=self.company, file_name="tiers.csv")

        def make_tx(idx, narration, amount):
            return BankTransaction.objects.create(
                company=self.company,
                ingestion_job=job,
                transaction_date=date(2026, 11, 15),
                narration=narration,
                utr_number=f"UTRTEST0000{idx}",
                amount=Decimal(amount),
                transaction_type="CREDIT",
                row_hash=f"hash_{idx}_{amount}",
                status="UNMATCHED",
            )

        tx_exact = make_tx(1, "NEFT-ALPHA TECH INV-1001", "15000.00")
        tx_194c = make_tx(2, "IMPS BHARAT LOGISTICS INV-1002", "9800.00")
        tx_194j = make_tx(3, "RTGS ALPHA TECH INV-1003", "18000.00")
        tx_split = make_tx(4, "NEFT BHARAT LOGISTICS LUMP SUM", "7500.00")
        # Cross-company isolation test: matches other_company's INV-9001 amount & ref,
        # but must NOT match self.other_invoice
        tx_cross = make_tx(5, "NEFT ZENITH RETAIL INV-9001", "10000.00")
        # Tier 3: Fuzzy name match
        tx_fuzzy = make_tx(6, "UPI ALPHA TECH IND PAYMENT", "1234.00")

        m_exact = reconcile_transaction(tx_exact)
        self.assertEqual(len(m_exact), 1)
        self.assertEqual(m_exact[0].match_type, "EXACT_UTR")
        self.assertEqual(m_exact[0].confidence_score, Decimal("1.00"))
        self.assertEqual(m_exact[0].invoice_id, inv_exact.id)

        m_194c = reconcile_transaction(tx_194c)
        self.assertEqual(m_194c[0].match_type, "TDS_194C")
        self.assertEqual(m_194c[0].tds_deducted, Decimal("200.00"))
        self.assertEqual(m_194c[0].invoice_id, inv_194c.id)

        m_194j = reconcile_transaction(tx_194j)
        self.assertEqual(m_194j[0].match_type, "TDS_194J")
        self.assertEqual(m_194j[0].tds_deducted, Decimal("2000.00"))
        self.assertEqual(m_194j[0].invoice_id, inv_194j.id)

        m_split = reconcile_transaction(tx_split)
        self.assertEqual(m_split[0].match_type, "SPLIT_PAYMENT")
        self.assertEqual(set(m_split[0].split_invoice_ids), {inv_split_1.id, inv_split_2.id})

        m_cross = reconcile_transaction(tx_cross)
        for m in m_cross:
            self.assertNotEqual(m.invoice_id, self.other_invoice.id)
            self.assertEqual(m.invoice.company_id, self.company.id)

        m_fuzzy = reconcile_transaction(tx_fuzzy)
        self.assertTrue(len(m_fuzzy) >= 1)
        self.assertEqual(m_fuzzy[0].match_type, "FUZZY_PG_TRGM")
        self.assertGreaterEqual(m_fuzzy[0].confidence_score, Decimal("0.65"))
        self.assertLessEqual(m_fuzzy[0].confidence_score, Decimal("0.89"))

    def test_celery_task_eager_execution(self):
        Invoice.objects.create(
            company=self.company,
            customer=self.customer_alpha,
            invoice_number="INV-555",
            issue_date=date(2026, 11, 1),
            due_date=date(2026, 11, 30),
            status="SENT",
            total=Decimal("5000.00"),
        )
        csv_content = (
            "date,narration,utr,amount,type,balance\n"
            "2026-11-18,NEFT ALPHA TECH INV-555,UTR555001122,5000.00,CREDIT,55000.00\n"
        ).encode("utf-8")

        with tempfile.NamedTemporaryFile(delete=False, suffix=".csv") as tmp:
            tmp.write(csv_content)
            tmp_path = tmp.name

        try:
            job = IngestionJob.objects.create(
                company=self.company,
                file_name="eager_test.csv",
                file_path=tmp_path,
            )
            result = process_ingestion_job.delay(job.id, actor_id=self.user.id).get()
            job.refresh_from_db()
            self.assertEqual(result["status"], "COMPLETED")
            self.assertEqual(job.status, "COMPLETED")
            self.assertEqual(job.processed_rows, 1)
            self.assertEqual(
                ReconciliationMatch.objects.filter(
                    company=self.company, match_type="EXACT_UTR"
                ).count(),
                1,
            )
            self.assertEqual(
                AuditLog.objects.filter(
                    company=self.company, action="BATCH_INGESTED"
                ).count(),
                1,
            )
        finally:
            if os.path.exists(tmp_path):
                os.remove(tmp_path)
