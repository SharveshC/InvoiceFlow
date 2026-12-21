import os
import tempfile
from datetime import date
from decimal import Decimal

from django.contrib.auth.models import User
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase
from rest_framework.test import APIClient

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


class ReconciliationApiAndSecurityTests(TestCase):
    def setUp(self):
        self.user_a = User.objects.create_user(
            username="a@company.com", email="a@company.com", password="Password123!"
        )
        self.company_a = Company.objects.create(
            name="Company A", email="a@company.com", phone="9000000001", address="BLR"
        )
        Membership.objects.create(user=self.user_a, company=self.company_a, role="OWNER")

        self.user_b = User.objects.create_user(
            username="b@company.com", email="b@company.com", password="Password123!"
        )
        self.company_b = Company.objects.create(
            name="Company B", email="b@company.com", phone="9000000002", address="MUM"
        )
        Membership.objects.create(user=self.user_b, company=self.company_b, role="OWNER")

        self.cust_a = Customer.objects.create(
            company=self.company_a,
            name="Veritas Digital Media",
            email="ap@veritas.in",
            phone="9888811111",
            address="Mumbai",
        )
        self.inv_a = Invoice.objects.create(
            company=self.company_a,
            customer=self.cust_a,
            invoice_number="INV-A-101",
            issue_date=date(2026, 11, 1),
            due_date=date(2026, 12, 30),
            status="SENT",
            total=Decimal("10000.00"),
        )

        self.client_a = APIClient()
        self.client_a.force_authenticate(user=self.user_a)

        self.client_b = APIClient()
        self.client_b.force_authenticate(user=self.user_b)

    def test_ingest_validation_and_202_polling(self):
        bad_file = SimpleUploadedFile("malware.exe", b"MZ...", content_type="application/octet-stream")
        resp = self.client_a.post("/api/v2/ingest/", {"file": bad_file}, format="multipart")
        self.assertEqual(resp.status_code, 400)

        csv_bytes = (
            "Date,Narration,Chq./Ref.No.,Value Dt,Withdrawal Amt.,Deposit Amt.,Closing Balance\n"
            "15/11/2026,RTGS-HDFC1122334455-VERITAS INV-A-101 TDS 194J,HDFC1122334455,15/11/2026,,9000.00,90000.00\n"
        ).encode("utf-8")
        good_file = SimpleUploadedFile("stmt.csv", csv_bytes, content_type="text/csv")

        # Even if client passes company_id of company_b, server ignores it and scopes to company_a
        resp = self.client_a.post(
            "/api/v2/ingest/",
            {"file": good_file, "company_id": self.company_b.id},
            format="multipart",
        )
        self.assertEqual(resp.status_code, 202)
        job_id = resp.data["job_id"]

        poll = self.client_a.get(f"/api/v2/ingest/{job_id}/")
        self.assertEqual(poll.status_code, 200)
        self.assertEqual(poll.data["status"], "COMPLETED")
        self.assertEqual(poll.data["processed_rows"], 1)

        # Cross-company isolation: User B cannot poll User A's job
        poll_b = self.client_b.get(f"/api/v2/ingest/{job_id}/")
        self.assertEqual(poll_b.status_code, 404)

    def test_atomic_approve_tds_flips_invoice_to_paid_and_prevents_double_approve(self):
        csv_bytes = (
            "Date,Narration,Chq./Ref.No.,Value Dt,Withdrawal Amt.,Deposit Amt.,Closing Balance\n"
            "15/11/2026,RTGS-HDFC1122334455-VERITAS INV-A-101,HDFC1122334455,15/11/2026,,9000.00,90000.00\n"
        ).encode("utf-8")
        good_file = SimpleUploadedFile("tds.csv", csv_bytes, content_type="text/csv")
        self.client_a.post("/api/v2/ingest/", {"file": good_file}, format="multipart")

        tx_list = self.client_a.get("/api/v2/transactions/?status=SUGGESTED").data
        self.assertEqual(len(tx_list["transactions"]), 1)
        match = tx_list["transactions"][0]["matches"][0]
        self.assertEqual(match["match_type"], "TDS_194J")
        self.assertEqual(Decimal(match["tds_deducted"]), Decimal("1000.00"))

        # Cross-company: User B cannot approve User A's match
        resp_b = self.client_b.post(f"/api/v2/matches/{match['id']}/approve/")
        self.assertEqual(resp_b.status_code, 404)

        # User A approves -> bank_tx.amount (9000) + tds_deducted (1000) = 10000 -> PAID
        resp_a = self.client_a.post(f"/api/v2/matches/{match['id']}/approve/")
        self.assertEqual(resp_a.status_code, 200)

        self.inv_a.refresh_from_db()
        self.assertEqual(self.inv_a.status, "PAID")
        payment = self.inv_a.payments.first()
        self.assertIsNotNone(payment)
        self.assertEqual(payment.amount, Decimal("10000.00"))
        self.assertIn("TDS", payment.notes)

        # Second approval attempt must be rejected cleanly (no overpayment)
        resp_dup = self.client_a.post(f"/api/v2/matches/{match['id']}/approve/")
        self.assertEqual(resp_dup.status_code, 400)
        self.assertEqual(self.inv_a.payments.count(), 1)

    def test_manual_match_and_immutable_audit_log(self):
        inv_manual = Invoice.objects.create(
            company=self.company_a,
            customer=self.cust_a,
            invoice_number="INV-A-202",
            issue_date=date(2026, 11, 5),
            due_date=date(2026, 12, 30),
            status="SENT",
            total=Decimal("5000.00"),
        )
        job = IngestionJob.objects.create(company=self.company_a, file_name="manual.csv")
        tx = BankTransaction.objects.create(
            company=self.company_a,
            ingestion_job=job,
            transaction_date=date(2026, 11, 16),
            narration="NEFT UNKNOWN REF",
            utr_number="UTRMANUAL999",
            amount=Decimal("5000.00"),
            transaction_type="CREDIT",
            row_hash="manual_unique_hash_1",
            status="UNMATCHED",
        )

        # Cross-company manual match blocked
        resp_b = self.client_b.post(
            f"/api/v2/transactions/{tx.id}/manual-match/",
            {"invoice_id": inv_manual.id},
            format="json",
        )
        self.assertEqual(resp_b.status_code, 404)

        resp_a = self.client_a.post(
            f"/api/v2/transactions/{tx.id}/manual-match/",
            {"invoice_id": inv_manual.id, "tds_deducted": "0.00"},
            format="json",
        )
        self.assertEqual(resp_a.status_code, 200)
        inv_manual.refresh_from_db()
        tx.refresh_from_db()
        self.assertEqual(inv_manual.status, "PAID")
        self.assertEqual(tx.status, "RECONCILED")

        # AuditLog immutability check
        log = AuditLog.objects.filter(company=self.company_a, action="MANUAL_LINKED").first()
        self.assertIsNotNone(log)
        with self.assertRaises(ValueError):
            log.action = "MATCH_REJECTED"
            log.save()
        with self.assertRaises(PermissionError):
            log.delete()

    def test_sample_ingest_endpoint_end_to_end(self):
        resp = self.client_a.post("/api/v2/ingest/sample/")
        self.assertEqual(resp.status_code, 202)
        poll = self.client_a.get(f"/api/v2/ingest/{resp.data['job_id']}/")
        self.assertEqual(poll.status_code, 200)
        self.assertEqual(poll.data["status"], "COMPLETED")
        self.assertEqual(poll.data["duplicates_skipped"], 2)
        self.assertEqual(poll.data["processed_rows"], 18)


class PerformanceAndQueryCountTests(TestCase):
    def setUp(self):
        from django.core.cache import cache

        cache.clear()
        self.user = User.objects.create_user(
            username="perf@company.com", email="perf@company.com", password="Password123!"
        )
        self.company = Company.objects.create(
            name="Perf Co", email="perf@company.com", phone="9000000099", address="BLR"
        )
        Membership.objects.create(user=self.user, company=self.company, role="OWNER")

        self.customer = Customer.objects.create(
            company=self.company,
            name="Speed Client",
            email="speed@client.in",
            phone="9000000088",
            address="Chennai",
        )
        self.client_api = APIClient()
        self.client_api.force_authenticate(user=self.user)
        session = self.client_api.session
        session["current_company_id"] = self.company.id
        session.save()

        for i in range(6):
            Invoice.objects.create(
                company=self.company,
                customer=self.customer,
                invoice_number=f"INV-PERF-{i}",
                issue_date=date.today(),
                due_date=date.today(),
                status="SENT",
                total=Decimal("1000.00"),
            )

    def test_invoices_list_constant_queries_no_n_plus_1(self):
        # 1 membership + 1 session + 1 overdue update + 1 invoice list (with annotated paid) + 1 prefetch items
        with self.assertNumQueries(5):
            resp = self.client_api.get("/api/invoices/")
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(len(resp.data), 6)

    def test_reports_summary_constant_queries_and_cache_invalidation(self):
        from django.core.cache import cache
        from .api_views import invalidate_company_cache

        cache.clear()
        # Cold cache: 1 membership + 1 session + 7 grouped/annotated report queries = 9 queries
        with self.assertNumQueries(9):
            resp1 = self.client_api.get("/api/reports/summary/")
        self.assertEqual(resp1.status_code, 200)
        self.assertEqual(resp1.data["metrics"]["total_invoiced"], "6000.00")

        # Warm cache: only 1 membership + 1 session query (0 report/invoice/payment queries)
        with self.assertNumQueries(2):
            resp2 = self.client_api.get("/api/reports/summary/")
        self.assertEqual(resp2.status_code, 200)
        self.assertEqual(resp2.data["metrics"]["total_invoiced"], "6000.00")

        # Create another invoice & invalidate -> fresh total returned
        Invoice.objects.create(
            company=self.company,
            customer=self.customer,
            invoice_number="INV-PERF-NEW",
            issue_date=date.today(),
            due_date=date.today(),
            status="SENT",
            total=Decimal("2500.00"),
        )
        invalidate_company_cache(self.company.id)
        resp3 = self.client_api.get("/api/reports/summary/")
        self.assertEqual(resp3.data["metrics"]["total_invoiced"], "8500.00")

    def test_v2_transactions_constant_queries(self):
        job = IngestionJob.objects.create(company=self.company, file_name="perf.csv")
        for i in range(5):
            BankTransaction.objects.create(
                company=self.company,
                ingestion_job=job,
                transaction_date=date.today(),
                narration=f"NEFT SPEED {i}",
                utr_number=f"UTRPERF000{i}",
                amount=Decimal("1000.00"),
                transaction_type="CREDIT",
                row_hash=f"perf_hash_{i}",
                status="UNMATCHED",
            )
        # Constant queries: membership + session + conditional counts agg + paginated count + open invoices + tx list + prefetch matches
        with self.assertNumQueries(7):
            resp = self.client_api.get("/api/v2/transactions/")
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(len(resp.data["transactions"]), 5)


class SecurityHardeningTests(TestCase):
    def setUp(self):
        from django.core.cache import cache

        cache.clear()
        self.user = User.objects.create_user(
            username="sec@gmail.com", email="sec@gmail.com", password="Password123!"
        )
        self.company = Company.objects.create(
            name="Sec Co", email="sec@gmail.com", phone="9000000077", address="BLR"
        )
        Membership.objects.create(user=self.user, company=self.company, role="OWNER")
        self.client_api = APIClient()

    def test_login_endpoint_enforces_429_throttle(self):
        from unittest.mock import patch
        from .api_views import LoginRateThrottle

        with patch.object(LoginRateThrottle, "get_rate", return_value="2/min"):
            r1 = self.client_api.post(
                "/api/auth/login/",
                {"email": "sec@gmail.com", "password": "wrong"},
                format="json",
            )
            r2 = self.client_api.post(
                "/api/auth/login/",
                {"email": "sec@gmail.com", "password": "wrong"},
                format="json",
            )
            r3 = self.client_api.post(
                "/api/auth/login/",
                {"email": "sec@gmail.com", "password": "wrong"},
                format="json",
            )
        self.assertEqual(r1.status_code, 400)
        self.assertEqual(r2.status_code, 400)
        self.assertEqual(r3.status_code, 429)

    def test_csv_upload_rejects_bad_mime_binary_and_invalid_utf8(self):
        self.client_api.force_authenticate(user=self.user)

        pdf_disguised = SimpleUploadedFile(
            "fake.csv", b"%PDF-1.4\nhello", content_type="application/pdf"
        )
        r_mime = self.client_api.post("/api/v2/ingest/", {"file": pdf_disguised}, format="multipart")
        self.assertEqual(r_mime.status_code, 400)

        null_binary = SimpleUploadedFile(
            "bin.csv", b"Date,Narration\n\x00\x01\x02", content_type="text/csv"
        )
        r_bin = self.client_api.post("/api/v2/ingest/", {"file": null_binary}, format="multipart")
        self.assertEqual(r_bin.status_code, 400)

        bad_utf8 = SimpleUploadedFile(
            "badutf8.csv", b"\xff\xfe\x80\x81", content_type="text/csv"
        )
        r_utf8 = self.client_api.post("/api/v2/ingest/", {"file": bad_utf8}, format="multipart")
        self.assertEqual(r_utf8.status_code, 400)

        # Valid UTF-8 BOM CSV succeeds
        bom_csv = (
            b"\xef\xbb\xbfDate,Narration,Chq./Ref.No.,Value Dt,Withdrawal Amt.,Deposit Amt.,Closing Balance\n"
            b"15/11/2026,NEFT-BOM-TEST,UTR123456789,15/11/2026,,100.00,100.00\n"
        )
        valid_bom = SimpleUploadedFile("bom.csv", bom_csv, content_type="text/csv")
        r_ok = self.client_api.post("/api/v2/ingest/", {"file": valid_bom}, format="multipart")
        self.assertEqual(r_ok.status_code, 202)
