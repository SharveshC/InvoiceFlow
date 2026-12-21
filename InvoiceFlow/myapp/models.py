from decimal import Decimal
from django.contrib.auth.models import User
from django.contrib.postgres.indexes import GinIndex
from django.db import models


class Company(models.Model):
    name = models.CharField(max_length=200)
    email = models.EmailField()
    phone = models.CharField(max_length=20)
    address = models.TextField()
    gst_number = models.CharField(max_length=15, blank=True, null=True)

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    def __str__(self):
        return self.name


class Membership(models.Model):

    ROLE_CHOICES = [
        ("OWNER", "Owner"),
        ("ADMIN", "Admin"),
        ("STAFF", "Staff"),
    ]

    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name="memberships")

    company = models.ForeignKey(
        Company, on_delete=models.CASCADE, related_name="memberships"
    )

    role = models.CharField(max_length=10, choices=ROLE_CHOICES, default="STAFF")

    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["user", "company"], name="unique_user_company"
            )
        ]

    def __str__(self):
        return f"{self.user.username} - {self.company.name}"


class Customer(models.Model):

    company = models.ForeignKey(
        Company, on_delete=models.CASCADE, related_name="customers"
    )

    name = models.CharField(max_length=200)

    email = models.EmailField()

    phone = models.CharField(max_length=20)

    address = models.TextField()

    gst_number = models.CharField(max_length=15, blank=True, null=True)

    created_at = models.DateTimeField(auto_now_add=True)

    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        indexes = [
            GinIndex(
                fields=["name"],
                name="customer_name_trgm_idx",
                opclasses=["gin_trgm_ops"],
            ),
            models.Index(fields=["company", "-created_at"], name="cust_co_created_idx"),
            models.Index(fields=["company", "name"], name="cust_co_name_idx"),
        ]

    def __str__(self):
        return self.name


class Product(models.Model):

    company = models.ForeignKey(
        Company, on_delete=models.CASCADE, related_name="products"
    )

    name = models.CharField(max_length=200)

    description = models.TextField(blank=True, null=True)

    price = models.DecimalField(max_digits=10, decimal_places=2)

    tax = models.DecimalField(max_digits=5, decimal_places=2, default=0)

    created_at = models.DateTimeField(auto_now_add=True)

    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        indexes = [
            models.Index(fields=["company", "-created_at"], name="prod_co_created_idx"),
            models.Index(fields=["company", "name"], name="prod_co_name_idx"),
        ]

    def __str__(self):
        return self.name


class Invoice(models.Model):

    STATUS_CHOICES = [
        ("DRAFT", "Draft"),
        ("SENT", "Sent"),
        ("PAID", "Paid"),
        ("OVERDUE", "Overdue"),
        ("CANCELLED", "Cancelled"),
    ]

    company = models.ForeignKey(
        Company, on_delete=models.CASCADE, related_name="invoices"
    )

    customer = models.ForeignKey(
        Customer, on_delete=models.PROTECT, related_name="invoices"
    )

    invoice_number = models.CharField(max_length=50)

    issue_date = models.DateField()

    due_date = models.DateField()

    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default="DRAFT")

    subtotal = models.DecimalField(max_digits=12, decimal_places=2, default=0)

    tax_amount = models.DecimalField(max_digits=12, decimal_places=2, default=0)

    discount_amount = models.DecimalField(max_digits=12, decimal_places=2, default=0)

    total = models.DecimalField(max_digits=12, decimal_places=2, default=0)

    notes = models.TextField(blank=True, null=True)

    created_at = models.DateTimeField(auto_now_add=True)

    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["company", "invoice_number"],
                name="unique_invoice_number_per_company",
            )
        ]
        indexes = [
            models.Index(fields=["company", "status", "-created_at"], name="inv_co_status_created_idx"),
            models.Index(fields=["company", "due_date"], name="inv_co_due_date_idx"),
            models.Index(fields=["company", "issue_date"], name="inv_co_issue_date_idx"),
            models.Index(fields=["company", "-created_at"], name="inv_co_created_idx"),
        ]

    def __str__(self):
        return self.invoice_number


class InvoiceItem(models.Model):

    invoice = models.ForeignKey(Invoice, on_delete=models.CASCADE, related_name="items")

    product = models.ForeignKey(
        Product, on_delete=models.PROTECT, related_name="invoice_items"
    )

    quantity = models.DecimalField(max_digits=10, decimal_places=2)

    unit_price = models.DecimalField(max_digits=12, decimal_places=2)

    tax = models.DecimalField(max_digits=5, decimal_places=2, default=0)

    discount = models.DecimalField(max_digits=12, decimal_places=2, default=0)

    line_total = models.DecimalField(max_digits=12, decimal_places=2, default=0)

    def __str__(self):
        return f"{self.invoice.invoice_number} - {self.product.name}"


class Payment(models.Model):

    PAYMENT_METHOD_CHOICES = [
        ("CASH", "Cash"),
        ("UPI", "UPI"),
        ("CARD", "Card"),
        ("BANK", "Bank Transfer"),
    ]

    invoice = models.ForeignKey(
        Invoice, on_delete=models.CASCADE, related_name="payments"
    )

    amount = models.DecimalField(max_digits=10, decimal_places=2)

    payment_method = models.CharField(max_length=20, choices=PAYMENT_METHOD_CHOICES)

    payment_date = models.DateField(db_index=True)

    notes = models.TextField(blank=True, null=True)

    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        indexes = [
            models.Index(fields=["invoice", "-payment_date"], name="pay_inv_date_idx"),
        ]

    def __str__(self):
        return f"{self.invoice.invoice_number} - ₹{self.amount}"


class IngestionJob(models.Model):
    STATUS_CHOICES = [
        ("PENDING", "Pending"),
        ("PROCESSING", "Processing"),
        ("COMPLETED", "Completed"),
        ("FAILED", "Failed"),
    ]

    company = models.ForeignKey(
        Company, on_delete=models.CASCADE, related_name="ingestion_jobs"
    )
    file_name = models.CharField(max_length=255)
    file_path = models.CharField(max_length=500, blank=True, default="")
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default="PENDING")
    total_rows = models.PositiveIntegerField(default=0)
    processed_rows = models.PositiveIntegerField(default=0)
    duplicates_skipped = models.PositiveIntegerField(default=0)
    error_log = models.TextField(blank=True, default="")
    created_at = models.DateTimeField(auto_now_add=True)
    completed_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["-created_at"]
        indexes = [
            models.Index(fields=["company", "-created_at"], name="job_co_created_idx"),
            models.Index(fields=["company", "status"], name="job_co_status_idx"),
        ]

    def __str__(self):
        return f"{self.company.name} - {self.file_name} ({self.status})"


class BankTransaction(models.Model):
    TRANSACTION_TYPE_CHOICES = [
        ("CREDIT", "Credit"),
        ("DEBIT", "Debit"),
    ]

    STATUS_CHOICES = [
        ("UNMATCHED", "Unmatched"),
        ("SUGGESTED", "Suggested"),
        ("RECONCILED", "Reconciled"),
        ("IGNORED", "Ignored"),
    ]

    company = models.ForeignKey(
        Company, on_delete=models.CASCADE, related_name="bank_transactions"
    )
    ingestion_job = models.ForeignKey(
        IngestionJob, on_delete=models.CASCADE, related_name="transactions"
    )
    transaction_date = models.DateField()
    narration = models.TextField()
    utr_number = models.CharField(max_length=100, db_index=True, blank=True, default="")
    amount = models.DecimalField(max_digits=12, decimal_places=2)
    balance = models.DecimalField(max_digits=12, decimal_places=2, null=True, blank=True)
    transaction_type = models.CharField(max_length=10, choices=TRANSACTION_TYPE_CHOICES)
    row_hash = models.CharField(max_length=64, unique=True)
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default="UNMATCHED")
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-transaction_date", "-id"]
        indexes = [
            GinIndex(
                fields=["narration"],
                name="banktx_narration_trgm_idx",
                opclasses=["gin_trgm_ops"],
            ),
            models.Index(fields=["company", "status", "-transaction_date"], name="btx_co_status_date_idx"),
            models.Index(fields=["company", "-transaction_date"], name="btx_co_date_idx"),
        ]

    def __str__(self):
        return f"{self.transaction_date} | {self.transaction_type} ₹{self.amount}"


class ReconciliationMatch(models.Model):
    MATCH_TYPE_CHOICES = [
        ("EXACT_UTR", "Exact UTR / Invoice"),
        ("TDS_194C", "TDS u/s 194C (2%)"),
        ("TDS_194J", "TDS u/s 194J (10%)"),
        ("SPLIT_PAYMENT", "Split / Lump-Sum Payment"),
        ("FUZZY_PG_TRGM", "Fuzzy Name Match"),
        ("MANUAL", "Manual Match"),
    ]

    STATUS_CHOICES = [
        ("SUGGESTED", "Suggested"),
        ("APPROVED", "Approved"),
        ("REJECTED", "Rejected"),
    ]

    company = models.ForeignKey(
        Company, on_delete=models.CASCADE, related_name="reconciliation_matches"
    )
    bank_transaction = models.ForeignKey(
        BankTransaction, on_delete=models.CASCADE, related_name="matches"
    )
    invoice = models.ForeignKey(
        Invoice, on_delete=models.CASCADE, related_name="reconciliation_matches"
    )
    split_invoice_ids = models.JSONField(default=list, blank=True)
    match_type = models.CharField(max_length=20, choices=MATCH_TYPE_CHOICES)
    confidence_score = models.DecimalField(max_digits=3, decimal_places=2)
    tds_deducted = models.DecimalField(
        max_digits=12, decimal_places=2, default=Decimal("0.00")
    )
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default="SUGGESTED")
    approved_by = models.ForeignKey(
        User,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="approved_reconciliation_matches",
    )
    approved_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-confidence_score", "-created_at"]
        indexes = [
            models.Index(fields=["company", "status"], name="match_co_status_idx"),
            models.Index(fields=["bank_transaction", "status"], name="match_btx_status_idx"),
        ]

    def __str__(self):
        return f"{self.match_type} ({self.confidence_score}) -> {self.invoice.invoice_number}"


class AuditLog(models.Model):
    ACTION_CHOICES = [
        ("MATCH_APPROVED", "Match Approved"),
        ("MATCH_REJECTED", "Match Rejected"),
        ("MANUAL_LINKED", "Manual Linked"),
        ("BATCH_INGESTED", "Batch Ingested"),
    ]

    company = models.ForeignKey(
        Company, on_delete=models.CASCADE, related_name="audit_logs"
    )
    actor = models.ForeignKey(
        User, on_delete=models.PROTECT, related_name="audit_logs"
    )
    action = models.CharField(max_length=30, choices=ACTION_CHOICES)
    target_type = models.CharField(max_length=50)
    target_id = models.PositiveIntegerField()
    metadata = models.JSONField(default=dict, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-created_at"]
        indexes = [
            models.Index(fields=["company", "-created_at"], name="audit_co_created_idx"),
        ]

    def save(self, *args, **kwargs):
        if self.pk is not None:
            raise ValueError("AuditLog entries are immutable and cannot be updated.")
        return super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        raise PermissionError("AuditLog entries are immutable and cannot be deleted.")

    def __str__(self):
        return f"{self.company.name} | {self.action} on {self.target_type}#{self.target_id}"
