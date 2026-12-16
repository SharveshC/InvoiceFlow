import difflib
import itertools
import re
from decimal import Decimal

from django.db import connection
from django.db.models import Sum, Value
from django.db.models.functions import Coalesce as FuncCoalesce

from .models import Customer, Invoice, ReconciliationMatch
from .parsers import extract_invoice_numbers


def _get_open_invoices_with_balance(company):
    """
    Fetch all open (non-PAID, non-CANCELLED) invoices strictly scoped to `company`,
    annotated with paid_amount using Decimal arithmetic.
    """
    invoices = (
        Invoice.objects.filter(company=company)
        .exclude(status__in=["PAID", "CANCELLED"])
        .select_related("customer")
        .annotate(
            paid_sum=FuncCoalesce(
                Sum("payments__amount"),
                Value(Decimal("0.00")),
            )
        )
        .order_by("due_date", "id")
    )
    open_list = []
    for inv in invoices:
        balance_due = (inv.total - Decimal(str(inv.paid_sum or "0.00"))).quantize(
            Decimal("0.01")
        )
        if balance_due > Decimal("0.00"):
            inv._balance_due = balance_due
            open_list.append(inv)
    return open_list


def _name_hint_in_narration(customer_name, narration):
    narration_upper = (narration or "").upper()
    tokens = [t for t in re.split(r"\W+", (customer_name or "").upper()) if len(t) >= 3]
    return any(tok in narration_upper for tok in tokens)


def _fuzzy_customer_scores(company, narration):
    """
    Returns list of (customer_id, similarity_float) above 0.35.
    Uses PostgreSQL pg_trgm TrigramSimilarity in Postgres, with a safe
    SequenceMatcher fallback on SQLite for local unit tests.
    """
    if connection.vendor == "postgresql":
        from django.contrib.postgres.search import TrigramSimilarity

        qs = (
            Customer.objects.filter(company=company)
            .annotate(similarity=TrigramSimilarity("name", narration))
            .filter(similarity__gt=0.35)
            .order_by("-similarity")
        )
        return [(c.id, float(c.similarity)) for c in qs]

    # SQLite / non-PostgreSQL fallback for tests
    norm_narration = re.sub(r"[^a-z0-9\s]", " ", (narration or "").lower())
    narration_words = [w for w in norm_narration.split() if len(w) >= 3]
    results = []
    for cust in Customer.objects.filter(company=company):
        cust_name = re.sub(r"[^a-z0-9\s]", " ", cust.name.lower()).strip()
        if not cust_name:
            continue
        best = difflib.SequenceMatcher(None, cust_name, norm_narration).ratio()
        # Also compare against sliding windows of narration words
        cust_words = cust_name.split()
        window_size = max(1, len(cust_words))
        for i in range(max(1, len(narration_words) - window_size + 1)):
            chunk = " ".join(narration_words[i : i + window_size])
            score = difflib.SequenceMatcher(None, cust_name, chunk).ratio()
            if score > best:
                best = score
        if best > 0.35:
            results.append((cust.id, best))
    results.sort(key=lambda x: x[1], reverse=True)
    return results


def reconcile_transaction(tx):
    """
    3-Tier Deterministic + pg_trgm Reconciliation Engine for a single BankTransaction.
    All queries are strictly scoped to `company=tx.company`.
    """
    if tx.transaction_type != "CREDIT" or tx.status == "RECONCILED":
        return []

    open_invoices = _get_open_invoices_with_balance(tx.company)
    if not open_invoices:
        return []

    narration_upper = (tx.narration or "").upper()
    extracted_inv_nums = set(extract_invoice_numbers(tx.narration))
    utr_upper = (tx.utr_number or "").strip().upper()
    created_matches = []

    # ------------------------------------------------------------------
    # TIER 1: Exact Match (1.00 confidence)
    # amount == balance_due AND (invoice_number in narration OR UTR matches invoice notes)
    # ------------------------------------------------------------------
    for inv in open_invoices:
        inv_num_upper = inv.invoice_number.upper()
        inv_notes_upper = (inv.notes or "").upper()
        ref_matched = (
            inv_num_upper in narration_upper
            or inv_num_upper in extracted_inv_nums
            or (bool(utr_upper) and utr_upper in inv_notes_upper)
        )
        if inv._balance_due == tx.amount and ref_matched:
            match = ReconciliationMatch.objects.create(
                company=tx.company,
                bank_transaction=tx,
                invoice=inv,
                match_type="EXACT_UTR",
                confidence_score=Decimal("1.00"),
                tds_deducted=Decimal("0.00"),
                status="SUGGESTED",
            )
            created_matches.append(match)

    if created_matches:
        tx.status = "SUGGESTED"
        tx.save(update_fields=["status"])
        return created_matches

    # ------------------------------------------------------------------
    # TIER 2: Indian TDS (194C 2% / 194J 10%) & Split-Payment Math (0.90-0.95)
    # ------------------------------------------------------------------
    for inv in open_invoices:
        expected_194c = (inv._balance_due * Decimal("0.98")).quantize(Decimal("0.01"))
        expected_194j = (inv._balance_due * Decimal("0.90")).quantize(Decimal("0.01"))

        has_hint = (
            inv.invoice_number.upper() in narration_upper
            or _name_hint_in_narration(inv.customer.name, tx.narration)
        )
        conf = Decimal("0.95") if has_hint else Decimal("0.92")

        if tx.amount == expected_194c:
            tds_amt = (inv._balance_due - tx.amount).quantize(Decimal("0.01"))
            created_matches.append(
                ReconciliationMatch.objects.create(
                    company=tx.company,
                    bank_transaction=tx,
                    invoice=inv,
                    match_type="TDS_194C",
                    confidence_score=conf,
                    tds_deducted=tds_amt,
                    status="SUGGESTED",
                )
            )
        elif tx.amount == expected_194j:
            tds_amt = (inv._balance_due - tx.amount).quantize(Decimal("0.01"))
            created_matches.append(
                ReconciliationMatch.objects.create(
                    company=tx.company,
                    bank_transaction=tx,
                    invoice=inv,
                    match_type="TDS_194J",
                    confidence_score=conf,
                    tds_deducted=tds_amt,
                    status="SUGGESTED",
                )
            )

    # Split / Lump-Sum Payments: 1 bank credit == sum of 2-3 open invoices of same customer
    if not created_matches:
        by_customer = {}
        for inv in open_invoices:
            by_customer.setdefault(inv.customer_id, []).append(inv)

        for cust_invoices in by_customer.values():
            if len(cust_invoices) < 2:
                continue
            candidates = cust_invoices[:15]
            matched_combo = None
            for r in (2, 3):
                if len(candidates) < r:
                    continue
                for combo in itertools.combinations(candidates, r):
                    combo_sum = sum(
                        (i._balance_due for i in combo), Decimal("0.00")
                    ).quantize(Decimal("0.01"))
                    if combo_sum == tx.amount:
                        matched_combo = combo
                        break
                if matched_combo:
                    break

            if matched_combo:
                created_matches.append(
                    ReconciliationMatch.objects.create(
                        company=tx.company,
                        bank_transaction=tx,
                        invoice=matched_combo[0],
                        split_invoice_ids=[i.id for i in matched_combo],
                        match_type="SPLIT_PAYMENT",
                        confidence_score=Decimal("0.90"),
                        tds_deducted=Decimal("0.00"),
                        status="SUGGESTED",
                    )
                )

    if created_matches:
        tx.status = "SUGGESTED"
        tx.save(update_fields=["status"])
        return created_matches

    # ------------------------------------------------------------------
    # TIER 3: Fuzzy Customer Name Match via pg_trgm (0.65-0.89 confidence)
    # ------------------------------------------------------------------
    fuzzy_scores = _fuzzy_customer_scores(tx.company, tx.narration)
    if fuzzy_scores:
        score_map = dict(fuzzy_scores)
        for inv in open_invoices:
            if inv.customer_id in score_map:
                raw_sim = Decimal(str(round(score_map[inv.customer_id], 2)))
                # Scale/clamp into [0.65, 0.89]
                clamped = max(Decimal("0.65"), min(Decimal("0.89"), raw_sim))
                # Prefer invoices whose balance is >= tx.amount (or close)
                created_matches.append(
                    ReconciliationMatch.objects.create(
                        company=tx.company,
                        bank_transaction=tx,
                        invoice=inv,
                        match_type="FUZZY_PG_TRGM",
                        confidence_score=clamped,
                        tds_deducted=Decimal("0.00"),
                        status="SUGGESTED",
                    )
                )
                break

    if created_matches:
        tx.status = "SUGGESTED"
        tx.save(update_fields=["status"])

    return created_matches
