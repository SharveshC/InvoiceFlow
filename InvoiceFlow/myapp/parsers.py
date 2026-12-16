import csv
import hashlib
import io
import re
from datetime import datetime
from decimal import Decimal, InvalidOperation

from django.db import IntegrityError, transaction

from .models import BankTransaction

MAX_CSV_SIZE_BYTES = 5 * 1024 * 1024  # 5 MB

DATE_FORMATS = (
    "%Y-%m-%d",
    "%d/%m/%Y",
    "%d/%m/%y",
    "%d-%m-%Y",
    "%d-%m-%y",
    "%d %b %Y",
    "%d %B %Y",
    "%m/%d/%Y",
)

UTR_PATTERNS = (
    re.compile(r"\bUTR[:\s\-/]*([A-Z0-9]{10,24})\b", re.IGNORECASE),
    re.compile(r"\b(?:NEFT|IMPS|RTGS|UPI)[-/\s:]+([A-Z0-9]{8,24})\b", re.IGNORECASE),
    re.compile(r"\b(?:HDFC|ICIC|SBIN|AXIS|KKBK|UTIB)[A-Z0-9]{8,18}\b", re.IGNORECASE),
)

INVOICE_REF_PATTERN = re.compile(r"\bINV[-/]?[A-Z0-9-]+\b", re.IGNORECASE)


def normalize_header(header):
    return re.sub(r"\s+", " ", (header or "").strip().lower())


def parse_date(raw_value):
    text = (raw_value or "").strip()
    if not text:
        return None
    for fmt in DATE_FORMATS:
        try:
            return datetime.strptime(text, fmt).date()
        except ValueError:
            continue
    return None


def parse_decimal(raw_value):
    if raw_value is None:
        return None
    cleaned = re.sub(r"[₹,\s]|INR", "", str(raw_value), flags=re.IGNORECASE).strip()
    if not cleaned or cleaned in ("-", "--", "NA", "N/A"):
        return None
    try:
        return Decimal(cleaned).quantize(Decimal("0.01"))
    except (InvalidOperation, ValueError):
        return None


def extract_utr_number(narration, explicit_ref=""):
    ref = (explicit_ref or "").strip()
    if ref and ref not in ("-", "0", "0000000000000000", "NA", "N/A"):
        # Clean common prefixes
        return ref[:100]

    for pattern in UTR_PATTERNS:
        match = pattern.search(narration or "")
        if match:
            token = match.group(1) if match.lastindex else match.group(0)
            return token.upper()[:100]
    return ""


def extract_invoice_numbers(narration):
    return [m.upper() for m in INVOICE_REF_PATTERN.findall(narration or "")]


def compute_row_hash(company_id, tx_date, amount, tx_type, narration, balance):
    normalized_narration = re.sub(r"\s+", " ", (narration or "").strip().lower())
    balance_str = f"{balance:.2f}" if balance is not None else ""
    payload = (
        f"{company_id}|{tx_date.isoformat()}|{amount:.2f}|"
        f"{tx_type}|{normalized_narration}|{balance_str}"
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _find_column(field_map, candidates):
    for candidate in candidates:
        if candidate in field_map:
            return field_map[candidate]
    return None


def _detect_columns(headers):
    field_map = {normalize_header(h): h for h in headers if h is not None}

    date_col = _find_column(
        field_map,
        ("transaction date", "txn date", "date", "value dt", "value date", "tran date"),
    )
    narration_col = _find_column(
        field_map,
        ("narration", "transaction remarks", "particulars", "description", "remarks", "details"),
    )
    ref_col = _find_column(
        field_map,
        ("utr", "utr_number", "utr number", "chq./ref.no.", "chq/ref no", "ref no", "reference", "cheque number"),
    )
    credit_col = _find_column(
        field_map,
        ("deposit amt.", "deposit amt", "deposit amount (inr )", "deposit amount", "credit", "cr", "deposit"),
    )
    debit_col = _find_column(
        field_map,
        ("withdrawal amt.", "withdrawal amt", "withdrawal amount (inr )", "withdrawal amount", "debit", "dr", "withdrawal"),
    )
    amount_col = _find_column(field_map, ("amount", "txn amount", "transaction amount"))
    type_col = _find_column(field_map, ("type", "transaction_type", "transaction type", "dr/cr"))
    balance_col = _find_column(
        field_map,
        ("closing balance", "balance (inr )", "balance", "available balance"),
    )

    return {
        "date": date_col,
        "narration": narration_col,
        "ref": ref_col,
        "credit": credit_col,
        "debit": debit_col,
        "amount": amount_col,
        "type": type_col,
        "balance": balance_col,
    }


def _find_header_row_index(lines):
    for idx, line in enumerate(lines[:15]):
        lower = line.lower()
        has_date = any(k in lower for k in ("date", "value dt"))
        has_desc = any(k in lower for k in ("narration", "remarks", "particulars", "description"))
        if has_date and has_desc:
            return idx
    return 0


def parse_csv_bytes(raw_bytes):
    try:
        text = raw_bytes.decode("utf-8-sig")
    except UnicodeDecodeError:
        text = raw_bytes.decode("latin-1")

    lines = [ln for ln in text.splitlines() if ln.strip()]
    if not lines:
        return []

    header_idx = _find_header_row_index(lines)
    reader = csv.DictReader(io.StringIO("\n".join(lines[header_idx:])))
    if not reader.fieldnames:
        return []

    cols = _detect_columns(reader.fieldnames)
    if not cols["date"] or not cols["narration"]:
        raise ValueError("CSV missing required Date or Narration/Remarks columns.")

    parsed_rows = []
    for row in reader:
        tx_date = parse_date(row.get(cols["date"]))
        if tx_date is None:
            continue

        narration = (row.get(cols["narration"]) or "").strip()
        if not narration:
            continue

        explicit_ref = row.get(cols["ref"]) if cols["ref"] else ""
        utr_number = extract_utr_number(narration, explicit_ref)
        balance = parse_decimal(row.get(cols["balance"])) if cols["balance"] else None

        amount = None
        tx_type = None

        if cols["credit"] or cols["debit"]:
            credit_amt = parse_decimal(row.get(cols["credit"])) if cols["credit"] else None
            debit_amt = parse_decimal(row.get(cols["debit"])) if cols["debit"] else None
            if credit_amt is not None and credit_amt > Decimal("0.00"):
                amount = credit_amt
                tx_type = "CREDIT"
            elif debit_amt is not None and debit_amt > Decimal("0.00"):
                amount = debit_amt
                tx_type = "DEBIT"
        elif cols["amount"]:
            raw_amt = parse_decimal(row.get(cols["amount"]))
            if raw_amt is not None and raw_amt != Decimal("0.00"):
                raw_type = (row.get(cols["type"]) or "").strip().upper() if cols["type"] else ""
                if raw_type in ("DR", "DEBIT") or raw_amt < Decimal("0.00"):
                    tx_type = "DEBIT"
                    amount = abs(raw_amt)
                else:
                    tx_type = "CREDIT"
                    amount = abs(raw_amt)

        if amount is None or amount <= Decimal("0.00") or tx_type is None:
            continue

        parsed_rows.append(
            {
                "transaction_date": tx_date,
                "narration": narration,
                "utr_number": utr_number,
                "amount": amount,
                "balance": balance,
                "transaction_type": tx_type,
            }
        )

    return parsed_rows


def ingest_csv_for_job(job, raw_bytes):
    parsed_rows = parse_csv_bytes(raw_bytes)
    job.total_rows = len(parsed_rows)
    job.save(update_fields=["total_rows"])

    created_transactions = []
    processed = 0
    duplicates = 0

    for row in parsed_rows:
        row_hash = compute_row_hash(
            company_id=job.company_id,
            tx_date=row["transaction_date"],
            amount=row["amount"],
            tx_type=row["transaction_type"],
            narration=row["narration"],
            balance=row["balance"],
        )

        if BankTransaction.objects.filter(row_hash=row_hash).exists():
            duplicates += 1
            continue

        try:
            with transaction.atomic():
                tx = BankTransaction.objects.create(
                    company=job.company,
                    ingestion_job=job,
                    transaction_date=row["transaction_date"],
                    narration=row["narration"],
                    utr_number=row["utr_number"],
                    amount=row["amount"],
                    balance=row["balance"],
                    transaction_type=row["transaction_type"],
                    row_hash=row_hash,
                    status="UNMATCHED" if row["transaction_type"] == "CREDIT" else "IGNORED",
                )
                created_transactions.append(tx)
                processed += 1
        except IntegrityError:
            duplicates += 1

    job.processed_rows = processed
    job.duplicates_skipped = duplicates
    job.save(update_fields=["processed_rows", "duplicates_skipped"])
    return created_transactions
