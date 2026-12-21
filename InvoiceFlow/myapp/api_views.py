from datetime import date, timedelta
from decimal import Decimal, InvalidOperation
from pathlib import Path
import uuid
from django.conf import settings
from django.contrib.auth import authenticate, login, logout
from django.contrib.auth.models import User
from django.core.cache import cache
from django.core.paginator import Paginator
from django.db import transaction
from django.db.models import Count, Prefetch, ProtectedError, Q, Sum, Value
from django.db.models.functions import Coalesce, TruncMonth
from django.middleware.csrf import get_token
from django.utils import timezone
from django.views.decorators.csrf import ensure_csrf_cookie
from rest_framework import status
from rest_framework.decorators import (
    api_view,
    parser_classes,
    permission_classes,
    throttle_classes,
)
from rest_framework.parsers import FormParser, MultiPartParser
from rest_framework.permissions import AllowAny, IsAuthenticated
from rest_framework.response import Response
from rest_framework.throttling import AnonRateThrottle


class LoginRateThrottle(AnonRateThrottle):
    scope = "login"


class SignupRateThrottle(AnonRateThrottle):
    scope = "signup"


ALLOWED_CSV_CONTENT_TYPES = {
    "",
    "text/csv",
    "application/csv",
    "text/plain",
    "application/vnd.ms-excel",
}

from .models import (
    AuditLog,
    BankTransaction,
    Company,
    Customer,
    IngestionJob,
    Invoice,
    InvoiceItem,
    Membership,
    Payment,
    Product,
    ReconciliationMatch,
)
from .parsers import MAX_CSV_SIZE_BYTES
from .reconciler import _get_open_invoices_with_balance
from .serializers import (
    AuditLogSerializer,
    BankTransactionSerializer,
    CompanySerializer,
    CustomerSerializer,
    IngestionJobSerializer,
    InvoiceSerializer,
    PaymentSerializer,
    ProductSerializer,
    UserSerializer,
)
from .tasks import process_ingestion_job
from .views import get_user_company_context


CACHE_TTL_SECONDS = 300


def _get_company_cache_version(company_id):
    key = f"company_cache_ver:{company_id}"
    ver = cache.get(key)
    if ver is None:
        ver = 1
        cache.set(key, ver, timeout=None)
    return ver


def invalidate_company_cache(company_id):
    key = f"company_cache_ver:{company_id}"
    try:
        cache.incr(key)
    except ValueError:
        cache.set(key, 2, timeout=None)
    cache.delete(f"company_stats:{company_id}")
    cache.delete(f"company_payment_stats:{company_id}")


def get_user_companies_with_role(user):
    """
    Helper to fetch and serialize all companies belonging to the user,
    including their membership role (OWNER, ADMIN, STAFF).
    """
    memberships = (
        Membership.objects.filter(user=user)
        .select_related("company")
        .order_by("created_at")
    )
    result = []
    for m in memberships:
        c_data = CompanySerializer(m.company).data
        c_data["role"] = m.role
        result.append(c_data)
    return result


@api_view(["GET"])
@permission_classes([AllowAny])
def api_health_check(request):
    """
    Health check endpoint to verify Django REST Framework and frontend connectivity.
    Does not interfere with any existing template views.
    """
    return Response(
        {
            "status": "ok",
            "message": "InvoiceFlow API is running",
            "version": "1.0",
        }
    )


@api_view(["GET"])
@permission_classes([AllowAny])
@ensure_csrf_cookie
def api_csrf_token(request):
    """
    Sets the Django CSRF cookie and returns the token for client requests.
    """
    token = get_token(request)
    return Response({"csrftoken": token})


@api_view(["POST"])
@permission_classes([AllowAny])
@throttle_classes([SignupRateThrottle])
def api_signup(request):
    """
    Register a new user account and log them in.
    Reuses existing validation and User model creation logic.
    """
    full_name = (request.data.get("full_name") or "").strip()
    email = (request.data.get("email") or "").strip()
    password = request.data.get("password") or ""
    confirm_password = request.data.get("confirm_password") or ""

    if not full_name or not email or not password or not confirm_password:
        return Response(
            {"error": "Please fill in all required fields."},
            status=status.HTTP_400_BAD_REQUEST,
        )

    if password != confirm_password:
        return Response(
            {"error": "Passwords do not match."},
            status=status.HTTP_400_BAD_REQUEST,
        )

    normalized_email = email.lower()
    username = normalized_email[:150]

    if (
        User.objects.filter(email__iexact=normalized_email).exists()
        or User.objects.filter(username__iexact=username).exists()
    ):
        return Response(
            {"error": "An account with this email already exists."},
            status=status.HTTP_400_BAD_REQUEST,
        )

    user = User.objects.create_user(
        username=username,
        email=normalized_email,
        password=password,
        first_name=full_name[:150],
    )

    authenticated_user = authenticate(request, username=username, password=password)
    if authenticated_user is not None and authenticated_user.is_active:
        login(request, authenticated_user)

    return Response(
        {
            "message": "Signup successful",
            "user": UserSerializer(user).data,
            "current_company": None,
            "companies": [],
        },
        status=status.HTTP_201_CREATED,
    )


@api_view(["POST"])
@permission_classes([AllowAny])
@throttle_classes([LoginRateThrottle])
def api_login(request):
    """
    Authenticate a user using email and password, creating a Django session.
    Returns user details and company context (handles zero or multiple companies).
    """
    email = (request.data.get("email") or "").strip()
    password = request.data.get("password") or ""

    if not email or not password:
        return Response(
            {"error": "Please enter your email and password."},
            status=status.HTTP_400_BAD_REQUEST,
        )

    user_obj = (
        User.objects.filter(email__iexact=email).first()
        or User.objects.filter(username__iexact=email).first()
    )

    if user_obj is None or not user_obj.is_active:
        return Response(
            {"error": "Invalid email or password."},
            status=status.HTTP_400_BAD_REQUEST,
        )

    user = authenticate(request, username=user_obj.username, password=password)

    if user is not None and user.is_active:
        login(request, user)
        current_company, _ = get_user_company_context(request)
        companies = get_user_companies_with_role(user)
        current_company_data = None
        if current_company:
            current_membership = Membership.objects.filter(
                user=user, company=current_company
            ).first()
            current_company_data = CompanySerializer(current_company).data
            current_company_data["role"] = current_membership.role if current_membership else "STAFF"

        return Response(
            {
                "message": "Login successful",
                "user": UserSerializer(user).data,
                "current_company": current_company_data,
                "companies": companies,
            },
            status=status.HTTP_200_OK,
        )

    return Response(
        {"error": "Invalid email or password."},
        status=status.HTTP_400_BAD_REQUEST,
    )


@api_view(["POST"])
@permission_classes([AllowAny])
def api_logout(request):
    """
    Terminate the current Django session.
    """
    logout(request)
    return Response(
        {"message": "Logged out successfully"},
        status=status.HTTP_200_OK,
    )


@api_view(["GET"])
@permission_classes([AllowAny])
@ensure_csrf_cookie
def api_current_user(request):
    """
    Check current authentication status and return user and company profile.
    Safely handles unauthenticated users, users with no companies, and multi-company users.
    """
    if not request.user.is_authenticated:
        return Response(
            {
                "isAuthenticated": False,
                "user": None,
                "current_company": None,
                "companies": [],
            },
            status=status.HTTP_200_OK,
        )

    current_company, _ = get_user_company_context(request)
    companies = get_user_companies_with_role(request.user)
    current_company_data = None
    if current_company:
        current_membership = Membership.objects.filter(
            user=request.user, company=current_company
        ).first()
        current_company_data = CompanySerializer(current_company).data
        current_company_data["role"] = current_membership.role if current_membership else "STAFF"

    return Response(
        {
            "isAuthenticated": True,
            "user": UserSerializer(request.user).data,
            "current_company": current_company_data,
            "companies": companies,
        },
        status=status.HTTP_200_OK,
    )


@api_view(["POST"])
@permission_classes([IsAuthenticated])
def api_create_company(request):
    """
    Create a new company profile and set the user as OWNER.
    Uses transaction.atomic() to ensure consistency.
    """
    name = (request.data.get("name") or "").strip()
    email = (request.data.get("email") or "").strip()
    phone = (request.data.get("phone") or "").strip()
    address = (request.data.get("address") or "").strip()
    gst_number = (request.data.get("gst_number") or "").strip()

    if not name or not email or not phone or not address:
        return Response(
            {"error": "Please fill in all required fields."},
            status=status.HTTP_400_BAD_REQUEST,
        )

    with transaction.atomic():
        company = Company.objects.create(
            name=name,
            email=email,
            phone=phone,
            address=address,
            gst_number=gst_number or None,
        )
        Membership.objects.create(user=request.user, company=company, role="OWNER")

    request.session["current_company_id"] = company.id

    companies = get_user_companies_with_role(request.user)
    current_company_data = CompanySerializer(company).data
    current_company_data["role"] = "OWNER"

    return Response(
        {
            "message": "Company created successfully",
            "company": current_company_data,
            "current_company": current_company_data,
            "companies": companies,
        },
        status=status.HTTP_201_CREATED,
    )


@api_view(["POST"])
@permission_classes([IsAuthenticated])
def api_switch_company(request, company_id):
    """
    Switch the active company in the user's session.
    Verifies membership and returns 403 if unauthorized.
    """
    membership = Membership.objects.filter(
        user=request.user, company_id=company_id
    ).select_related("company").first()

    if membership is None:
        return Response(
            {"error": "You do not have access to this company."},
            status=status.HTTP_403_FORBIDDEN,
        )

    request.session["current_company_id"] = company_id
    companies = get_user_companies_with_role(request.user)
    current_company_data = CompanySerializer(membership.company).data
    current_company_data["role"] = membership.role

    return Response(
        {
            "message": "Switched company successfully",
            "current_company": current_company_data,
            "companies": companies,
        },
        status=status.HTTP_200_OK,
    )


# ==========================================
# PHASE 4: CUSTOMER MANAGEMENT APIS
# ==========================================

@api_view(["GET", "POST"])
@permission_classes([IsAuthenticated])
def api_customers_list_create(request):
    """
    List, search, and create customers for the authenticated user's active company.
    Strictly isolated to current_company.
    """
    current_company, _ = get_user_company_context(request)
    if current_company is None:
        return Response(
            {"error": "No active company profile found. Please select or create a company first."},
            status=status.HTTP_400_BAD_REQUEST,
        )

    if request.method == "GET":
        search = (request.query_params.get("search") or request.query_params.get("q") or "").strip()
        customers = Customer.objects.filter(company=current_company)
        if search:
            customers = customers.filter(
                Q(name__icontains=search)
                | Q(email__icontains=search)
                | Q(phone__icontains=search)
                | Q(gst_number__icontains=search)
            )
        customers = customers.order_by("-created_at")
        serializer = CustomerSerializer(customers, many=True)
        return Response(serializer.data, status=status.HTTP_200_OK)

    if request.method == "POST":
        name = (request.data.get("name") or "").strip()
        email = (request.data.get("email") or "").strip()
        phone = (request.data.get("phone") or "").strip()
        address = (request.data.get("address") or "").strip()
        gst_number = (request.data.get("gst_number") or "").strip()

        if not name or not email or not phone or not address:
            return Response(
                {"error": "Please fill in all required fields."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        customer = Customer.objects.create(
            company=current_company,
            name=name,
            email=email,
            phone=phone,
            address=address,
            gst_number=gst_number or None,
        )

        return Response(
            {
                "message": "Customer created successfully",
                "customer": CustomerSerializer(customer).data,
            },
            status=status.HTTP_201_CREATED,
        )


@api_view(["GET", "PUT", "PATCH", "DELETE"])
@permission_classes([IsAuthenticated])
def api_customer_detail(request, customer_id):
    """
    Retrieve, update, or delete a specific customer.
    Enforces active-company scoping and prevents cross-company access.
    Handles ProtectedError if customer is linked to existing invoices.
    """
    current_company, _ = get_user_company_context(request)
    if current_company is None:
        return Response(
            {"error": "No active company profile found."},
            status=status.HTTP_400_BAD_REQUEST,
        )

    customer = Customer.objects.filter(id=customer_id, company=current_company).first()
    if customer is None:
        return Response(
            {"error": "Customer not found."},
            status=status.HTTP_404_NOT_FOUND,
        )

    if request.method == "GET":
        return Response(
            {"customer": CustomerSerializer(customer).data},
            status=status.HTTP_200_OK,
        )

    if request.method in ["PUT", "PATCH"]:
        name = (request.data.get("name") or "").strip()
        email = (request.data.get("email") or "").strip()
        phone = (request.data.get("phone") or "").strip()
        address = (request.data.get("address") or "").strip()
        gst_number = (request.data.get("gst_number") or "").strip()

        if not name or not email or not phone or not address:
            return Response(
                {"error": "Please fill in all required fields."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        customer.name = name
        customer.email = email
        customer.phone = phone
        customer.address = address
        customer.gst_number = gst_number or None
        customer.save()

        return Response(
            {
                "message": "Customer updated successfully",
                "customer": CustomerSerializer(customer).data,
            },
            status=status.HTTP_200_OK,
        )

    if request.method == "DELETE":
        try:
            customer.delete()
            return Response(
                {"message": "Customer deleted successfully"},
                status=status.HTTP_200_OK,
            )
        except ProtectedError:
            return Response(
                {"error": "Cannot delete client because they are linked to existing invoices."},
                status=status.HTTP_400_BAD_REQUEST,
            )


# ==========================================
# PHASE 5: PRODUCT MANAGEMENT APIS
# ==========================================

@api_view(["GET", "POST"])
@permission_classes([IsAuthenticated])
def api_products_list_create(request):
    """
    List, search, and create products for the authenticated user's active company.
    Strictly isolated to current_company.
    """
    current_company, _ = get_user_company_context(request)
    if current_company is None:
        return Response(
            {"error": "No active company profile found. Please select or create a company first."},
            status=status.HTTP_400_BAD_REQUEST,
        )

    if request.method == "GET":
        search = (request.query_params.get("search") or request.query_params.get("q") or "").strip()
        products = Product.objects.filter(company=current_company)
        if search:
            products = products.filter(
                Q(name__icontains=search)
                | Q(description__icontains=search)
            )
        products = products.order_by("-created_at")
        serializer = ProductSerializer(products, many=True)
        return Response(serializer.data, status=status.HTTP_200_OK)

    if request.method == "POST":
        name = (request.data.get("name") or "").strip()
        description = (request.data.get("description") or "").strip()
        price_val = request.data.get("price")
        tax_val = request.data.get("tax")

        if not name or price_val is None or str(price_val).strip() == "":
            return Response(
                {"error": "Product name and price are required."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        try:
            price = Decimal(str(price_val).strip())
            tax = Decimal(str(tax_val).strip()) if (tax_val is not None and str(tax_val).strip() != "") else Decimal("0")
            if price < 0 or tax < 0:
                raise InvalidOperation
        except (InvalidOperation, ValueError):
            return Response(
                {"error": "Please enter valid numbers for price and tax."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        product = Product.objects.create(
            company=current_company,
            name=name,
            description=description or None,
            price=price,
            tax=tax,
        )

        return Response(
            {
                "message": "Product created successfully",
                "product": ProductSerializer(product).data,
            },
            status=status.HTTP_201_CREATED,
        )


@api_view(["GET", "PUT", "PATCH", "DELETE"])
@permission_classes([IsAuthenticated])
def api_product_detail(request, product_id):
    """
    Retrieve, update, or delete a specific product.
    Enforces active-company scoping and prevents cross-company access.
    Handles ProtectedError if product is linked to existing invoice items.
    """
    current_company, _ = get_user_company_context(request)
    if current_company is None:
        return Response(
            {"error": "No active company profile found."},
            status=status.HTTP_400_BAD_REQUEST,
        )

    product = Product.objects.filter(id=product_id, company=current_company).first()
    if product is None:
        return Response(
            {"error": "Product not found."},
            status=status.HTTP_404_NOT_FOUND,
        )

    if request.method == "GET":
        return Response(
            {"product": ProductSerializer(product).data},
            status=status.HTTP_200_OK,
        )

    if request.method in ["PUT", "PATCH"]:
        name = (request.data.get("name") or "").strip()
        description = (request.data.get("description") or "").strip()
        price_val = request.data.get("price")
        tax_val = request.data.get("tax")

        if not name or price_val is None or str(price_val).strip() == "":
            return Response(
                {"error": "Product name and price are required."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        try:
            price = Decimal(str(price_val).strip())
            tax = Decimal(str(tax_val).strip()) if (tax_val is not None and str(tax_val).strip() != "") else Decimal("0")
            if price < 0 or tax < 0:
                raise InvalidOperation
        except (InvalidOperation, ValueError):
            return Response(
                {"error": "Please enter valid numbers for price and tax."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        product.name = name
        product.description = description or None
        product.price = price
        product.tax = tax
        product.save()

        return Response(
            {
                "message": "Product updated successfully",
                "product": ProductSerializer(product).data,
            },
            status=status.HTTP_200_OK,
        )

    if request.method == "DELETE":
        try:
            product.delete()
            return Response(
                {"message": "Product deleted successfully"},
                status=status.HTTP_200_OK,
            )
        except ProtectedError:
            return Response(
                {"error": "Cannot delete product because it is linked to existing invoice items."},
                status=status.HTTP_400_BAD_REQUEST,
            )


# ==========================================
# PHASE 6: INVOICE MANAGEMENT APIS
# ==========================================

@api_view(["GET", "POST"])
@permission_classes([IsAuthenticated])
def api_invoices_list_create(request):
    """
    List, search, filter, and create invoices for the authenticated user's active company.
    Strictly isolated to current_company.
    """
    current_company, _ = get_user_company_context(request)
    if current_company is None:
        return Response(
            {"error": "No active company profile found. Please select or create a company first."},
            status=status.HTTP_400_BAD_REQUEST,
        )

    if request.method == "GET":
        today = date.today()
        # Update overdue invoices dynamically matching Django HTML behavior
        updated_overdue = Invoice.objects.filter(
            company=current_company,
            status__in=["DRAFT", "SENT"],
            due_date__lt=today,
        ).update(status="OVERDUE")
        if updated_overdue:
            invalidate_company_cache(current_company.id)

        search = (request.query_params.get("search") or request.query_params.get("q") or "").strip()
        status_filter = (request.query_params.get("status") or "").strip()

        invoices = (
            Invoice.objects.filter(company=current_company)
            .select_related("customer")
            .prefetch_related("items__product")
            .annotate(
                annotated_paid_amount=Coalesce(
                    Sum("payments__amount"),
                    Value(Decimal("0.00")),
                )
            )
            .order_by("-created_at")
        )

        if search:
            invoices = invoices.filter(
                Q(invoice_number__icontains=search)
                | Q(customer__name__icontains=search)
            )

        if status_filter and status_filter.upper() != "ALL":
            invoices = invoices.filter(status=status_filter.upper())

        serializer = InvoiceSerializer(invoices, many=True)
        return Response(serializer.data, status=status.HTTP_200_OK)

    if request.method == "POST":
        invoice_number = (request.data.get("invoice_number") or "").strip()
        customer_id = request.data.get("customer")
        issue_date_str = str(request.data.get("issue_date") or "").strip()
        due_date_str = str(request.data.get("due_date") or "").strip()
        discount_val = request.data.get("discount", "0")
        notes = (request.data.get("notes") or "").strip()
        items_data = request.data.get("items") or []

        if not invoice_number:
            return Response(
                {"error": "Invoice number is required."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        if Invoice.objects.filter(company=current_company, invoice_number__iexact=invoice_number).exists():
            return Response(
                {"error": "Invoice number already exists for this company."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        if not customer_id:
            return Response(
                {"error": "Please select a customer."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        customer = Customer.objects.filter(id=customer_id, company=current_company).first()
        if not customer:
            return Response(
                {"error": "Invalid customer selected."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        try:
            issue_date = date.fromisoformat(issue_date_str)
            due_date = date.fromisoformat(due_date_str)
        except (ValueError, TypeError):
            return Response(
                {"error": "Please enter valid issue and due dates."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        if due_date < issue_date:
            return Response(
                {"error": "Due date cannot be before the issue date."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        try:
            discount = Decimal(str(discount_val or "0").strip())
            if discount < 0:
                raise InvalidOperation
        except (InvalidOperation, ValueError):
            return Response(
                {"error": "Invalid discount amount."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        if not items_data or len(items_data) == 0:
            return Response(
                {"error": "Please add at least one invoice item."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        validated_items = []
        subtotal = Decimal("0.00")
        total_tax = Decimal("0.00")

        for item in items_data:
            prod_id = item.get("product")
            if not prod_id:
                return Response(
                    {"error": "Product is required for each line item."},
                    status=status.HTTP_400_BAD_REQUEST,
                )

            prod = Product.objects.filter(id=prod_id, company=current_company).first()
            if not prod:
                return Response(
                    {"error": "Invalid product selected."},
                    status=status.HTTP_400_BAD_REQUEST,
                )

            try:
                qty = Decimal(str(item.get("quantity", "1")).strip())
                price = Decimal(str(item.get("unit_price", prod.price)).strip())
                tax_rate = (
                    Decimal(str(item.get("tax", prod.tax)).strip())
                    if item.get("tax") is not None and str(item.get("tax")).strip() != ""
                    else Decimal("0.00")
                )

                if qty <= 0:
                    return Response(
                        {"error": "Quantity must be greater than zero."},
                        status=status.HTTP_400_BAD_REQUEST,
                    )
                if price < 0:
                    return Response(
                        {"error": "Unit price cannot be negative."},
                        status=status.HTTP_400_BAD_REQUEST,
                    )
                if tax_rate < 0:
                    return Response(
                        {"error": "Tax cannot be negative."},
                        status=status.HTTP_400_BAD_REQUEST,
                    )
            except (InvalidOperation, ValueError):
                return Response(
                    {"error": "Please enter valid numeric values for invoice items."},
                    status=status.HTTP_400_BAD_REQUEST,
                )

            line_subtotal = qty * price
            line_tax = (line_subtotal * tax_rate) / Decimal("100")
            line_total = line_subtotal + line_tax

            subtotal += line_subtotal
            total_tax += line_tax

            validated_items.append({
                "product": prod,
                "quantity": qty,
                "unit_price": price,
                "tax": tax_rate,
                "discount": Decimal("0.00"),
                "line_total": line_total,
            })

        total = subtotal + total_tax - discount
        if total < 0:
            total = Decimal("0.00")

        with transaction.atomic():
            invoice = Invoice.objects.create(
                company=current_company,
                customer=customer,
                invoice_number=invoice_number,
                issue_date=issue_date,
                due_date=due_date,
                status="SENT",
                subtotal=subtotal,
                tax_amount=total_tax,
                discount_amount=discount,
                total=total,
                notes=notes or None,
            )

            for v_item in validated_items:
                InvoiceItem.objects.create(
                    invoice=invoice,
                    product=v_item["product"],
                    quantity=v_item["quantity"],
                    unit_price=v_item["unit_price"],
                    tax=v_item["tax"],
                    discount=v_item["discount"],
                    line_total=v_item["line_total"],
                )

        invalidate_company_cache(current_company.id)
        return Response(
            {
                "message": "Invoice created successfully",
                "invoice": InvoiceSerializer(invoice).data,
            },
            status=status.HTTP_201_CREATED,
        )


@api_view(["GET", "PUT", "PATCH"])
@permission_classes([IsAuthenticated])
def api_invoice_detail(request, invoice_id):
    """
    Retrieve or update a specific invoice.
    Enforces active-company scoping, payment restrictions, and recalculates totals on the backend.
    """
    current_company, _ = get_user_company_context(request)
    if current_company is None:
        return Response(
            {"error": "No active company profile found."},
            status=status.HTTP_400_BAD_REQUEST,
        )

    invoice = (
        Invoice.objects.filter(id=invoice_id, company=current_company)
        .select_related("customer")
        .prefetch_related("items__product")
        .first()
    )

    if invoice is None:
        return Response(
            {"error": "Invoice not found."},
            status=status.HTTP_404_NOT_FOUND,
        )

    if request.method == "GET":
        today = date.today()
        if invoice.status in ["DRAFT", "SENT"] and invoice.due_date < today:
            invoice.status = "OVERDUE"
            invoice.save(update_fields=["status"])
            invalidate_company_cache(current_company.id)

        payments = list(
            Payment.objects.filter(invoice=invoice).order_by("-payment_date", "-created_at")
        )
        paid_amount = sum((p.amount for p in payments), Decimal("0.00"))
        remaining_amount = max(invoice.total - paid_amount, Decimal("0.00"))
        invoice._cached_paid_amount = paid_amount

        return Response(
            {
                "invoice": InvoiceSerializer(invoice).data,
                "customer": CustomerSerializer(invoice.customer).data,
                "payments": PaymentSerializer(payments, many=True).data,
                "paid_amount": str(paid_amount),
                "remaining_amount": str(remaining_amount),
            },
            status=status.HTTP_200_OK,
        )

    if request.method in ["PUT", "PATCH"]:
        if invoice.status in ["PAID", "CANCELLED"]:
            return Response(
                {"error": f"Cannot edit an invoice that is already {invoice.status.lower()}."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        if Payment.objects.filter(invoice=invoice).exists():
            return Response(
                {"error": "Cannot edit an invoice that has recorded payments."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        invoice_number = (request.data.get("invoice_number") or "").strip()
        customer_id = request.data.get("customer")
        issue_date_str = str(request.data.get("issue_date") or "").strip()
        due_date_str = str(request.data.get("due_date") or "").strip()
        discount_val = request.data.get("discount", "0")
        notes = (request.data.get("notes") or "").strip()
        items_data = request.data.get("items") or []

        if not invoice_number:
            return Response(
                {"error": "Invoice number is required."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        if (
            Invoice.objects.filter(company=current_company, invoice_number__iexact=invoice_number)
            .exclude(id=invoice.id)
            .exists()
        ):
            return Response(
                {"error": "Invoice number already exists for this company."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        if not customer_id:
            return Response(
                {"error": "Please select a customer."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        customer = Customer.objects.filter(id=customer_id, company=current_company).first()
        if not customer:
            return Response(
                {"error": "Invalid customer selected."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        try:
            issue_date = date.fromisoformat(issue_date_str)
            due_date = date.fromisoformat(due_date_str)
        except (ValueError, TypeError):
            return Response(
                {"error": "Please enter valid issue and due dates."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        if due_date < issue_date:
            return Response(
                {"error": "Due date cannot be before the issue date."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        try:
            discount = Decimal(str(discount_val or "0").strip())
            if discount < 0:
                raise InvalidOperation
        except (InvalidOperation, ValueError):
            return Response(
                {"error": "Invalid discount amount."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        if not items_data or len(items_data) == 0:
            return Response(
                {"error": "Please add at least one invoice item."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        validated_items = []
        subtotal = Decimal("0.00")
        total_tax = Decimal("0.00")

        for item in items_data:
            prod_id = item.get("product")
            if not prod_id:
                return Response(
                    {"error": "Product is required for each line item."},
                    status=status.HTTP_400_BAD_REQUEST,
                )

            prod = Product.objects.filter(id=prod_id, company=current_company).first()
            if not prod:
                return Response(
                    {"error": "Invalid product selected."},
                    status=status.HTTP_400_BAD_REQUEST,
                )

            try:
                qty = Decimal(str(item.get("quantity", "1")).strip())
                price = Decimal(str(item.get("unit_price", prod.price)).strip())
                tax_rate = (
                    Decimal(str(item.get("tax", prod.tax)).strip())
                    if item.get("tax") is not None and str(item.get("tax")).strip() != ""
                    else Decimal("0.00")
                )

                if qty <= 0:
                    return Response(
                        {"error": "Quantity must be greater than zero."},
                        status=status.HTTP_400_BAD_REQUEST,
                    )
                if price < 0:
                    return Response(
                        {"error": "Unit price cannot be negative."},
                        status=status.HTTP_400_BAD_REQUEST,
                    )
                if tax_rate < 0:
                    return Response(
                        {"error": "Tax cannot be negative."},
                        status=status.HTTP_400_BAD_REQUEST,
                    )
            except (InvalidOperation, ValueError):
                return Response(
                    {"error": "Please enter valid numeric values for invoice items."},
                    status=status.HTTP_400_BAD_REQUEST,
                )

            line_subtotal = qty * price
            line_tax = (line_subtotal * tax_rate) / Decimal("100")
            line_total = line_subtotal + line_tax

            subtotal += line_subtotal
            total_tax += line_tax

            validated_items.append({
                "product": prod,
                "quantity": qty,
                "unit_price": price,
                "tax": tax_rate,
                "discount": Decimal("0.00"),
                "line_total": line_total,
            })

        total = subtotal + total_tax - discount
        if total < 0:
            total = Decimal("0.00")

        # Determine new status based on due date
        today = date.today()
        new_status = "OVERDUE" if due_date < today else "SENT"

        with transaction.atomic():
            invoice.invoice_number = invoice_number
            invoice.customer = customer
            invoice.issue_date = issue_date
            invoice.due_date = due_date
            invoice.status = new_status
            invoice.subtotal = subtotal
            invoice.tax_amount = total_tax
            invoice.discount_amount = discount
            invoice.total = total
            invoice.notes = notes or None
            invoice.save()

            # Atomically replace items
            invoice.items.all().delete()
            for v_item in validated_items:
                InvoiceItem.objects.create(
                    invoice=invoice,
                    product=v_item["product"],
                    quantity=v_item["quantity"],
                    unit_price=v_item["unit_price"],
                    tax=v_item["tax"],
                    discount=v_item["discount"],
                    line_total=v_item["line_total"],
                )

        invalidate_company_cache(current_company.id)
        return Response(
            {
                "message": "Invoice updated successfully",
                "invoice": InvoiceSerializer(invoice).data,
            },
            status=status.HTTP_200_OK,
        )


@api_view(["POST"])
@permission_classes([IsAuthenticated])
def api_invoice_cancel(request, invoice_id):
    """
    Cancel an existing invoice.
    Enforces active-company scoping and blocks cancellation if PAID or already CANCELLED.
    """
    current_company, _ = get_user_company_context(request)
    if current_company is None:
        return Response(
            {"error": "No active company profile found."},
            status=status.HTTP_400_BAD_REQUEST,
        )

    invoice = Invoice.objects.filter(id=invoice_id, company=current_company).first()
    if invoice is None:
        return Response(
            {"error": "Invoice not found."},
            status=status.HTTP_404_NOT_FOUND,
        )

    if invoice.status == "PAID":
        return Response(
            {"error": "Paid invoices cannot be cancelled."},
            status=status.HTTP_400_BAD_REQUEST,
        )

    if invoice.status == "CANCELLED":
        return Response(
            {"error": "Invoice is already cancelled."},
            status=status.HTTP_400_BAD_REQUEST,
        )

    invoice.status = "CANCELLED"
    invoice.save(update_fields=["status"])
    invalidate_company_cache(current_company.id)

    return Response(
        {
            "message": "Invoice cancelled successfully",
            "invoice": InvoiceSerializer(invoice).data,
        },
        status=status.HTTP_200_OK,
    )


def _record_invoice_payment_atomic(
    invoice_id,
    company,
    amount,
    payment_method,
    payment_date_value,
    notes="",
):
    """
    Locks the target Invoice row with select_for_update() inside an active atomic block,
    validates remaining balance, records a Payment, and updates invoice.status.
    Raises ValueError on validation/overpayment errors.
    """
    invoice = (
        Invoice.objects.select_for_update()
        .filter(id=invoice_id, company=company)
        .first()
    )
    if invoice is None:
        raise ValueError("Invalid invoice selected.")

    if invoice.status == "CANCELLED":
        raise ValueError("Payment cannot be recorded for a cancelled invoice.")

    paid_amount = invoice.payments.aggregate(total=Sum("amount"))["total"] or Decimal("0.00")
    remaining_amount = invoice.total - paid_amount

    if remaining_amount <= Decimal("0.00"):
        raise ValueError("This invoice has already been fully paid.")

    if amount > remaining_amount:
        raise ValueError(
            f"Payment cannot exceed the remaining balance of ₹{remaining_amount}."
        )

    payment = Payment.objects.create(
        invoice=invoice,
        amount=amount,
        payment_method=payment_method,
        payment_date=payment_date_value,
        notes=notes or None,
    )

    new_paid_amount = paid_amount + amount
    new_remaining_amount = max(invoice.total - new_paid_amount, Decimal("0.00"))

    if new_paid_amount >= invoice.total:
        invoice.status = "PAID"
    elif invoice.due_date < date.today():
        invoice.status = "OVERDUE"
    else:
        invoice.status = "SENT"
    invoice.save(update_fields=["status"])
    invalidate_company_cache(company.id)

    return payment, new_paid_amount, new_remaining_amount, invoice.status


@api_view(["GET", "POST"])
@permission_classes([IsAuthenticated])
def api_payments_list_create(request):
    """
    List payments or record a new payment.
    Scoped strictly to the user's active company via invoice__company.
    Guarantees company isolation, atomic row locks with select_for_update,
    overpayment prevention, and automatic invoice status updates.
    """
    current_company, _ = get_user_company_context(request)
    if current_company is None:
        return Response(
            {"error": "No active company profile found."},
            status=status.HTTP_400_BAD_REQUEST,
        )

    if request.method == "GET":
        payments = (
            Payment.objects.filter(invoice__company=current_company)
            .select_related("invoice", "invoice__customer")
            .order_by("-payment_date", "-created_at")
        )

        search = (request.GET.get("search") or request.GET.get("q") or "").strip()
        if search:
            payments = payments.filter(
                Q(invoice__invoice_number__icontains=search)
                | Q(invoice__customer__name__icontains=search)
            )

        invoice_id = request.GET.get("invoice_id")
        if invoice_id:
            payments = payments.filter(invoice_id=invoice_id)

        method = request.GET.get("method")
        if method:
            payments = payments.filter(payment_method=method.strip().upper())

        # Active company payment metrics (single conditional aggregate, cached 5m)
        stats_cache_key = f"company_payment_stats:{current_company.id}"
        cached_stats = cache.get(stats_cache_key)
        if cached_stats is None:
            today = date.today()
            agg = Payment.objects.filter(invoice__company=current_company).aggregate(
                total_received=Coalesce(Sum("amount"), Value(Decimal("0.00"))),
                this_month=Coalesce(
                    Sum(
                        "amount",
                        filter=Q(payment_date__year=today.year, payment_date__month=today.month),
                    ),
                    Value(Decimal("0.00")),
                ),
                payment_count=Count("id"),
            )
            cached_stats = {
                "total_received": str(agg["total_received"]),
                "this_month": str(agg["this_month"]),
                "payment_count": agg["payment_count"],
            }
            cache.set(stats_cache_key, cached_stats, timeout=CACHE_TTL_SECONDS)

        return Response(
            {
                "payments": PaymentSerializer(payments, many=True).data,
                "stats": cached_stats,
            },
            status=status.HTTP_200_OK,
        )

    if request.method == "POST":
        invoice_id = request.data.get("invoice") or request.data.get("invoice_id")
        amount_val = request.data.get("amount")
        payment_method = str(request.data.get("payment_method") or "").strip().upper()
        payment_date_str = str(request.data.get("payment_date") or "").strip()
        notes = (request.data.get("notes") or "").strip()

        if not invoice_id:
            return Response(
                {"error": "Please select an invoice."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        try:
            amount = Decimal(str(amount_val).strip())
        except (InvalidOperation, TypeError, ValueError):
            return Response(
                {"error": "Enter a valid payment amount."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        if amount <= Decimal("0.00"):
            return Response(
                {"error": "Payment amount must be greater than zero."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        try:
            payment_date_value = date.fromisoformat(payment_date_str)
        except (ValueError, TypeError):
            return Response(
                {"error": "Enter a valid payment date (YYYY-MM-DD)."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        valid_methods = [choice[0] for choice in Payment.PAYMENT_METHOD_CHOICES]
        if payment_method not in valid_methods:
            return Response(
                {"error": f"Invalid payment method. Choices are: {', '.join(valid_methods)}."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        # Pre-flight checks before acquiring database row lock
        invoice_check = Invoice.objects.filter(id=invoice_id, company=current_company).first()
        if invoice_check is None:
            return Response(
                {"error": "Invalid invoice selected."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        if invoice_check.status == "CANCELLED":
            return Response(
                {"error": "Payment cannot be recorded for a cancelled invoice."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        with transaction.atomic():
            try:
                payment, new_paid_amount, new_remaining_amount, invoice_status = (
                    _record_invoice_payment_atomic(
                        invoice_id=invoice_id,
                        company=current_company,
                        amount=amount,
                        payment_method=payment_method,
                        payment_date_value=payment_date_value,
                        notes=notes,
                    )
                )
            except ValueError as exc:
                return Response(
                    {"error": str(exc)},
                    status=status.HTTP_400_BAD_REQUEST,
                )

        return Response(
            {
                "message": "Payment recorded successfully",
                "payment": PaymentSerializer(payment).data,
                "invoice_status": invoice_status,
                "paid_amount": str(new_paid_amount),
                "remaining_amount": str(new_remaining_amount),
            },
            status=status.HTTP_201_CREATED,
        )


@api_view(["GET"])
@permission_classes([IsAuthenticated])
def api_payment_detail(request, payment_id):
    """
    Retrieve details of a single payment.
    Scoped strictly to the user's active company via invoice__company.
    Payments are immutable: no PUT/PATCH/DELETE endpoints.
    """
    current_company, _ = get_user_company_context(request)
    if current_company is None:
        return Response(
            {"error": "No active company profile found."},
            status=status.HTTP_400_BAD_REQUEST,
        )

    payment = (
        Payment.objects.filter(id=payment_id, invoice__company=current_company)
        .select_related("invoice", "invoice__customer")
        .first()
    )
    if payment is None:
        return Response(
            {"error": "Payment not found."},
            status=status.HTTP_404_NOT_FOUND,
        )

    return Response(PaymentSerializer(payment).data, status=status.HTTP_200_OK)


@api_view(["GET"])
@permission_classes([IsAuthenticated])
def api_reports_summary(request):
    """
    Financial Reports and Analytics Endpoint.
    Strictly scoped to the user's active company.
    Provides:
      - Revenue Invoiced (filtered by issue_date)
      - Revenue Collected (filtered by payment_date)
      - Total Current Outstanding Balance (point-in-time)
      - Total Current Overdue Balance (point-in-time)
      - Invoice Status Breakdown (all 5 statuses: PAID, SENT, OVERDUE, DRAFT, CANCELLED)
      - Monthly Trend (Invoiced vs Collected for 6 months or range)
      - Top 5 Customers by invoiced amount (without join double-counting)
      - Payment Method Breakdown (CASH, UPI, CARD, BANK)
      - Collection efficiency percentage
    """
    current_company, _ = get_user_company_context(request)
    if current_company is None:
        return Response(
            {"error": "No active company profile found."},
            status=status.HTTP_400_BAD_REQUEST,
        )

    today = date.today()
    preset = (request.GET.get("preset") or "").strip().lower()
    start_date_str = (request.GET.get("start_date") or "").strip()
    end_date_str = (request.GET.get("end_date") or "").strip()

    start_date = None
    end_date = None

    if start_date_str or end_date_str:
        if start_date_str:
            try:
                start_date = date.fromisoformat(start_date_str)
            except (ValueError, TypeError):
                return Response(
                    {"error": "Invalid start_date format. Expected YYYY-MM-DD."},
                    status=status.HTTP_400_BAD_REQUEST,
                )
        if end_date_str:
            try:
                end_date = date.fromisoformat(end_date_str)
            except (ValueError, TypeError):
                return Response(
                    {"error": "Invalid end_date format. Expected YYYY-MM-DD."},
                    status=status.HTTP_400_BAD_REQUEST,
                )
        if start_date and end_date and start_date > end_date:
            return Response(
                {"error": "start_date cannot be after end_date."},
                status=status.HTTP_400_BAD_REQUEST,
            )
    elif preset:
        if preset == "30d":
            start_date = today - timedelta(days=30)
            end_date = today
        elif preset == "this_month":
            start_date = date(today.year, today.month, 1)
            end_date = today
        elif preset == "6m":
            start_year = today.year
            start_month = today.month - 5
            while start_month <= 0:
                start_month += 12
                start_year -= 1
            start_date = date(start_year, start_month, 1)
            end_date = today
        elif preset == "year":
            start_date = date(today.year, 1, 1)
            end_date = today
        elif preset == "all":
            start_date = None
            end_date = None
        else:
            return Response(
                {"error": f"Invalid preset '{preset}'. Valid presets: 30d, this_month, 6m, year, all."},
                status=status.HTTP_400_BAD_REQUEST,
            )
    else:
        # Default to 6m
        start_year = today.year
        start_month = today.month - 5
        while start_month <= 0:
            start_month += 12
            start_year -= 1
        start_date = date(start_year, start_month, 1)
        end_date = today

    # Check versioned per-company cache (5m TTL)
    cache_ver = _get_company_cache_version(current_company.id)
    report_cache_key = (
        f"company_reports:{current_company.id}:v{cache_ver}:"
        f"{preset or '6m'}:{start_date}:{end_date}"
    )
    cached_report = cache.get(report_cache_key)
    if cached_report is not None:
        return Response(cached_report, status=status.HTTP_200_OK)

    # 1. Base querysets scoped to current_company
    all_invoices = Invoice.objects.filter(company=current_company)
    all_payments = Payment.objects.filter(invoice__company=current_company)

    # 2. Invoice Status Breakdown + Revenue Invoiced (1 grouped query instead of 12)
    status_filter_qs = all_invoices
    if start_date:
        status_filter_qs = status_filter_qs.filter(issue_date__gte=start_date)
    if end_date:
        status_filter_qs = status_filter_qs.filter(issue_date__lte=end_date)

    status_agg_map = {
        row["status"]: row
        for row in status_filter_qs.values("status").annotate(
            count=Count("id"),
            total_amount=Coalesce(Sum("total"), Value(Decimal("0.00"))),
        )
    }

    status_data = {}
    total_invoices_count = 0
    total_invoiced = Decimal("0.00")
    for st_code, st_label in Invoice.STATUS_CHOICES:
        row = status_agg_map.get(st_code)
        st_count = row["count"] if row else 0
        st_amount = row["total_amount"] if row else Decimal("0.00")
        total_invoices_count += st_count
        if st_code != "CANCELLED":
            total_invoiced += st_amount
        status_data[st_code] = {
            "label": st_label,
            "count": st_count,
            "total_amount": str(st_amount),
        }

    # 3. Payment Methods Breakdown + Revenue Collected (1 grouped query instead of 10)
    collected_qs = all_payments
    if start_date:
        collected_qs = collected_qs.filter(payment_date__gte=start_date)
    if end_date:
        collected_qs = collected_qs.filter(payment_date__lte=end_date)

    method_agg_map = {
        row["payment_method"]: row
        for row in collected_qs.values("payment_method").annotate(
            count=Count("id"),
            amount=Coalesce(Sum("amount"), Value(Decimal("0.00"))),
        )
    }

    total_collected = sum(
        (row["amount"] for row in method_agg_map.values()),
        Decimal("0.00"),
    )
    total_method_amount = total_collected

    methods_breakdown = []
    for method_code, method_label in Payment.PAYMENT_METHOD_CHOICES:
        row = method_agg_map.get(method_code)
        m_count = row["count"] if row else 0
        m_sum = row["amount"] if row else Decimal("0.00")
        if total_method_amount > Decimal("0.00"):
            m_pct = float(round((m_sum / total_method_amount) * Decimal("100.00"), 1))
        else:
            m_pct = 0.0

        methods_breakdown.append({
            "method": method_code,
            "display": method_label,
            "count": m_count,
            "amount": str(m_sum),
            "percentage": m_pct,
        })

    # 4. Total Current Outstanding & Overdue Balances (1 annotated query instead of 1+N)
    active_unpaid_invoices = (
        all_invoices.exclude(status__in=["PAID", "CANCELLED"])
        .annotate(
            paid_sum=Coalesce(Sum("payments__amount"), Value(Decimal("0.00")))
        )
        .only("id", "total", "due_date")
    )
    total_outstanding = Decimal("0.00")
    total_overdue = Decimal("0.00")
    for inv in active_unpaid_invoices:
        inv_paid = getattr(inv, "paid_sum", None) or Decimal("0.00")
        inv_remaining = inv.total - inv_paid
        if inv_remaining > Decimal("0.00"):
            total_outstanding += inv_remaining
            if inv.due_date < today:
                total_overdue += inv_remaining

    # 5. Collection Efficiency Rate (guarded against division by zero)
    if total_invoiced > Decimal("0.00"):
        collection_rate = float(round((total_collected / total_invoiced) * Decimal("100.00"), 1))
    else:
        collection_rate = 0.0

    # 6. Monthly Trend (2 grouped TruncMonth queries instead of 12)
    month_buckets = []
    for i in range(5, -1, -1):
        m_year = today.year
        m_month = today.month - i
        while m_month <= 0:
            m_month += 12
            m_year -= 1
        month_buckets.append((m_year, m_month))

    first_start = date(month_buckets[0][0], month_buckets[0][1], 1)
    last_year, last_month = month_buckets[-1]
    if last_month == 12:
        last_end = date(last_year, 12, 31)
    else:
        last_end = date(last_year, last_month + 1, 1) - timedelta(days=1)

    inv_by_month = {
        (row["month"].year, row["month"].month): row["total"]
        for row in all_invoices.exclude(status="CANCELLED")
        .filter(issue_date__gte=first_start, issue_date__lte=last_end)
        .annotate(month=TruncMonth("issue_date"))
        .values("month")
        .annotate(total=Coalesce(Sum("total"), Value(Decimal("0.00"))))
        if row["month"] is not None
    }
    pay_by_month = {
        (row["month"].year, row["month"].month): row["total"]
        for row in all_payments.filter(
            payment_date__gte=first_start, payment_date__lte=last_end
        )
        .annotate(month=TruncMonth("payment_date"))
        .values("month")
        .annotate(total=Coalesce(Sum("amount"), Value(Decimal("0.00"))))
        if row["month"] is not None
    }

    months_list = []
    for m_year, m_month in month_buckets:
        m_start = date(m_year, m_month, 1)
        months_list.append({
            "month": m_start.strftime("%b %Y"),
            "year": m_year,
            "month_num": m_month,
            "invoiced": str(inv_by_month.get((m_year, m_month), Decimal("0.00"))),
            "collected": str(pay_by_month.get((m_year, m_month), Decimal("0.00"))),
        })

    # 7. Top 5 Customers (2 grouped queries instead of 16)
    top_rows = list(
        all_invoices.exclude(status="CANCELLED")
        .values("customer_id", "customer__name")
        .annotate(
            invoice_count=Count("id"),
            total_invoiced=Coalesce(Sum("total"), Value(Decimal("0.00"))),
        )
        .order_by("-total_invoiced")[:5]
    )
    top_cids = [r["customer_id"] for r in top_rows]
    collected_by_cust = {}
    if top_cids:
        collected_by_cust = dict(
            all_payments.filter(invoice__customer_id__in=top_cids)
            .values("invoice__customer_id")
            .annotate(total=Coalesce(Sum("amount"), Value(Decimal("0.00"))))
            .values_list("invoice__customer_id", "total")
        )

    top_customers = []
    for r in top_rows:
        cid = r["customer_id"]
        c_total_invoiced = r["total_invoiced"] or Decimal("0.00")
        c_total_collected = collected_by_cust.get(cid, Decimal("0.00"))
        c_outstanding = max(c_total_invoiced - c_total_collected, Decimal("0.00"))
        top_customers.append({
            "id": cid,
            "name": r["customer__name"],
            "invoice_count": r["invoice_count"],
            "total_invoiced": str(c_total_invoiced),
            "total_collected": str(c_total_collected),
            "outstanding": str(c_outstanding),
        })

    payload = {
        "metrics": {
            "total_invoiced": str(total_invoiced),
            "total_collected": str(total_collected),
            "total_outstanding": str(total_outstanding),
            "overdue_amount": str(total_overdue),
            "collection_rate": collection_rate,
        },
        "invoice_counts": {
            "total": total_invoices_count,
            **status_data,
        },
        "monthly_trend": months_list,
        "top_customers": top_customers,
        "payment_methods": methods_breakdown,
        "date_range": {
            "preset": preset or "6m",
            "start_date": start_date.isoformat() if start_date else None,
            "end_date": end_date.isoformat() if end_date else None,
        },
    }
    cache.set(report_cache_key, payload, timeout=CACHE_TTL_SECONDS)
    return Response(payload, status=status.HTTP_200_OK)


# ==============================================================================
# V2.0 ASYNCHRONOUS BANK RECONCILIATION ENGINE ENDPOINTS
# ==============================================================================


def _save_private_csv(company_id, original_name, raw_bytes):
    safe_name = Path(original_name).name or "statement.csv"
    upload_dir = Path(settings.PRIVATE_UPLOAD_ROOT) / f"company_{company_id}"
    upload_dir.mkdir(parents=True, exist_ok=True)
    dest_path = upload_dir / f"{uuid.uuid4().hex}_{safe_name}"
    with open(dest_path, "wb") as f:
        f.write(raw_bytes)
    return safe_name, str(dest_path)


@api_view(["POST"])
@permission_classes([IsAuthenticated])
@parser_classes([MultiPartParser, FormParser])
def api_v2_ingest(request):
    """
    Validate and store an uploaded bank statement CSV privately,
    create an IngestionJob(PENDING), enqueue Celery task, and return 202 Accepted.
    """
    current_company, _ = get_user_company_context(request)
    if current_company is None:
        return Response(
            {"error": "No active company profile found."},
            status=status.HTTP_400_BAD_REQUEST,
        )

    uploaded_file = request.FILES.get("file")
    if uploaded_file is None:
        return Response(
            {"error": "Please select a CSV file to upload."},
            status=status.HTTP_400_BAD_REQUEST,
        )

    file_name = (uploaded_file.name or "").strip()
    if not file_name.lower().endswith(".csv"):
        return Response(
            {"error": "Only .csv bank statement files are supported."},
            status=status.HTTP_400_BAD_REQUEST,
        )

    if uploaded_file.size == 0:
        return Response(
            {"error": "Uploaded CSV file is empty."},
            status=status.HTTP_400_BAD_REQUEST,
        )

    content_type = (getattr(uploaded_file, "content_type", "") or "").split(";")[0].strip().lower()
    if content_type not in ALLOWED_CSV_CONTENT_TYPES:
        return Response(
            {"error": "Invalid file type. Please upload a valid CSV bank statement."},
            status=status.HTTP_400_BAD_REQUEST,
        )

    max_upload_bytes = getattr(settings, "CSV_MAX_UPLOAD_BYTES", MAX_CSV_SIZE_BYTES)
    if uploaded_file.size > max_upload_bytes:
        max_mb = max(1, round(max_upload_bytes / (1024 * 1024)))
        return Response(
            {"error": f"CSV file size must not exceed {max_mb} MB."},
            status=status.HTTP_400_BAD_REQUEST,
        )

    # Bounded content sanity check (reject binary/null bytes and invalid UTF-8)
    prefix = uploaded_file.read(4096)
    uploaded_file.seek(0)
    if b"\x00" in prefix:
        return Response(
            {"error": "Uploaded file appears to be binary and is not a valid CSV."},
            status=status.HTTP_400_BAD_REQUEST,
        )
    # Trim incomplete trailing UTF-8 continuation sequence if file exceeded 4096 bytes
    trimmed_prefix = prefix
    if uploaded_file.size > 4096:
        while trimmed_prefix and (trimmed_prefix[-1] & 0xC0) == 0x80:
            trimmed_prefix = trimmed_prefix[:-1]
    try:
        trimmed_prefix.decode("utf-8-sig")
    except UnicodeDecodeError:
        return Response(
            {"error": "CSV file must be valid UTF-8 encoded text."},
            status=status.HTTP_400_BAD_REQUEST,
        )

    raw_bytes = uploaded_file.read()
    safe_name, dest_path = _save_private_csv(current_company.id, file_name, raw_bytes)

    job = IngestionJob.objects.create(
        company=current_company,
        file_name=safe_name,
        file_path=dest_path,
        status="PENDING",
    )
    process_ingestion_job.delay(job.id, actor_id=request.user.id)

    return Response(
        {
            "job_id": job.id,
            "status": job.status,
            "file_name": job.file_name,
        },
        status=status.HTTP_202_ACCEPTED,
    )


@api_view(["POST"])
@permission_classes([IsAuthenticated])
def api_v2_ingest_sample(request):
    """
    1-Click Sample Dataset for the active company:
    Ensures sample unpaid invoices exist and runs a realistic 20-row Indian bank CSV
    through the real ingestion + 3-tier matching pipeline.
    """
    current_company, _ = get_user_company_context(request)
    if current_company is None:
        return Response(
            {"error": "No active company profile found."},
            status=status.HTTP_400_BAD_REQUEST,
        )

    today = date.today()
    sample_customers = [
        ("Apex Cloud Technologies", "ap@apexcloud.in", "9820100001", "Bengaluru, KA"),
        ("Meridian Manufacturing Ltd", "accounts@meridianmfg.in", "9820100002", "Pune, MH"),
        ("Veritas Digital Media", "finance@veritasmedia.in", "9820100003", "Mumbai, MH"),
        ("Kaveri Logistics Pvt Ltd", "billing@kaverilogistics.in", "9820100004", "Chennai, TN"),
    ]
    cust_objs = {}
    for cname, cemail, cphone, caddr in sample_customers:
        cust, _ = Customer.objects.get_or_create(
            company=current_company,
            name=cname,
            defaults={"email": cemail, "phone": cphone, "address": caddr},
        )
        cust_objs[cname] = cust

    sample_invoices_spec = [
        ("INV-SMP-101", "Apex Cloud Technologies", Decimal("25000.00")),
        ("INV-SMP-102", "Meridian Manufacturing Ltd", Decimal("10000.00")),  # 2% TDS -> 9800
        ("INV-SMP-103", "Veritas Digital Media", Decimal("30000.00")),       # 10% TDS -> 27000
        ("INV-SMP-104", "Kaveri Logistics Pvt Ltd", Decimal("4200.00")),     # Split A
        ("INV-SMP-105", "Kaveri Logistics Pvt Ltd", Decimal("5800.00")),     # Split B (10000)
        ("INV-SMP-106", "Apex Cloud Technologies", Decimal("14500.00")),     # Fuzzy match
    ]

    for inv_num, cname, total_amt in sample_invoices_spec:
        Invoice.objects.get_or_create(
            company=current_company,
            invoice_number=inv_num,
            defaults={
                "customer": cust_objs[cname],
                "issue_date": today - timedelta(days=12),
                "due_date": today + timedelta(days=18),
                "status": "SENT",
                "subtotal": total_amt,
                "tax_amount": Decimal("0.00"),
                "discount_amount": Decimal("0.00"),
                "total": total_amt,
                "notes": "Sample invoice for reconciliation workbench",
            },
        )

    csv_rows = [
        "Date,Narration,Chq./Ref.No.,Value Dt,Withdrawal Amt.,Deposit Amt.,Closing Balance",
        f"{(today - timedelta(days=5)).strftime('%d/%m/%Y')},NEFT-HDFCN8800112233-APEX CLOUD INV-SMP-101,HDFCN8800112233,{today.strftime('%d/%m/%Y')},,25000.00,125000.00",
        f"{(today - timedelta(days=4)).strftime('%d/%m/%Y')},IMPS-ICIC7700112244-MERIDIAN MFG INV-SMP-102 TDS 194C,ICIC7700112244,{today.strftime('%d/%m/%Y')},,9800.00,134800.00",
        f"{(today - timedelta(days=4)).strftime('%d/%m/%Y')},RTGS-SBIN6600112255-VERITAS MEDIA INV-SMP-103 PROF FEES,SBIN6600112255,{today.strftime('%d/%m/%Y')},,27000.00,161800.00",
        f"{(today - timedelta(days=3)).strftime('%d/%m/%Y')},NEFT-AXIS5500112266-KAVERI LOGISTICS LUMP SUM,AXIS5500112266,{today.strftime('%d/%m/%Y')},,10000.00,171800.00",
        f"{(today - timedelta(days=3)).strftime('%d/%m/%Y')},UPI-APEX CLD TECH-SETTLEMENT,UPI9900112277,{today.strftime('%d/%m/%Y')},,14500.00,186300.00",
        f"{(today - timedelta(days=5)).strftime('%d/%m/%Y')},NEFT-HDFCN8800112233-APEX CLOUD INV-SMP-101,HDFCN8800112233,{today.strftime('%d/%m/%Y')},,25000.00,125000.00",
        f"{(today - timedelta(days=4)).strftime('%d/%m/%Y')},IMPS-ICIC7700112244-MERIDIAN MFG INV-SMP-102 TDS 194C,ICIC7700112244,{today.strftime('%d/%m/%Y')},,9800.00,134800.00",
        f"{(today - timedelta(days=2)).strftime('%d/%m/%Y')},IMPS-AWS INDIA CLOUD HOSTING,AWS00112233,{today.strftime('%d/%m/%Y')},3200.00,,183100.00",
        f"{(today - timedelta(days=2)).strftime('%d/%m/%Y')},NEFT-UNKNOWN SENDER REF 9911,UNKN99110022,{today.strftime('%d/%m/%Y')},,6400.00,189500.00",
        f"{(today - timedelta(days=1)).strftime('%d/%m/%Y')},UPI-OFFICE INTERNET FIBER,JIO99887711,{today.strftime('%d/%m/%Y')},1499.00,,188001.00",
        f"{(today - timedelta(days=1)).strftime('%d/%m/%Y')},NEFT-INTEREST CREDIT Q3,INT0001122,{today.strftime('%d/%m/%Y')},,412.50,188413.50",
        f"{(today - timedelta(days=1)).strftime('%d/%m/%Y')},IMPS-COURIER CHARGES,BLUDART1122,{today.strftime('%d/%m/%Y')},650.00,,187763.50",
        f"{(today - timedelta(days=1)).strftime('%d/%m/%Y')},UPI-MISC CLIENT ADVANCE,UPI44556677,{today.strftime('%d/%m/%Y')},,3500.00,191263.50",
        f"{today.strftime('%d/%m/%Y')},NEFT-SALARY PAYROLL NOV,SAL11223344,{today.strftime('%d/%m/%Y')},45000.00,,146263.50",
        f"{today.strftime('%d/%m/%Y')},UPI-SOFTWARE SUBSCRIPTION,SAAS998877,{today.strftime('%d/%m/%Y')},2100.00,,144163.50",
        f"{today.strftime('%d/%m/%Y')},RTGS-SECURITY DEPOSIT REFUND,DEP55443322,{today.strftime('%d/%m/%Y')},,12000.00,156163.50",
        f"{today.strftime('%d/%m/%Y')},IMPS-TRAVEL REIMBURSEMENT,TRV887766,{today.strftime('%d/%m/%Y')},1850.00,,154313.50",
        f"{today.strftime('%d/%m/%Y')},NEFT-CONSULTANCY RETAINER,CON112299,{today.strftime('%d/%m/%Y')},,8750.00,163063.50",
        f"{today.strftime('%d/%m/%Y')},UPI-BANK CHARGES SMS ALERT,BNK000111,{today.strftime('%d/%m/%Y')},118.00,,162945.50",
        f"{today.strftime('%d/%m/%Y')},NEFT-GST REFUND CREDIT,GST77665544,{today.strftime('%d/%m/%Y')},,5250.00,168195.50",
    ]
    raw_bytes = ("\n".join(csv_rows) + "\n").encode("utf-8")
    safe_name, dest_path = _save_private_csv(
        current_company.id, "sample_indian_bank_statement.csv", raw_bytes
    )

    job = IngestionJob.objects.create(
        company=current_company,
        file_name=safe_name,
        file_path=dest_path,
        status="PENDING",
    )
    process_ingestion_job.delay(job.id, actor_id=request.user.id)

    return Response(
        {
            "job_id": job.id,
            "status": job.status,
            "file_name": job.file_name,
        },
        status=status.HTTP_202_ACCEPTED,
    )


@api_view(["GET"])
@permission_classes([IsAuthenticated])
def api_v2_ingest_status(request, job_id):
    """
    Poll real-time status and counters for an IngestionJob scoped to current_company.
    """
    current_company, _ = get_user_company_context(request)
    if current_company is None:
        return Response(
            {"error": "No active company profile found."},
            status=status.HTTP_400_BAD_REQUEST,
        )

    job = IngestionJob.objects.filter(id=job_id, company=current_company).first()
    if job is None:
        return Response(
            {"error": "Ingestion job not found."},
            status=status.HTTP_404_NOT_FOUND,
        )

    return Response(IngestionJobSerializer(job).data, status=status.HTTP_200_OK)


@api_view(["GET"])
@permission_classes([IsAuthenticated])
def api_v2_transactions_list(request):
    """
    Paginated, filterable list of BankTransactions for current_company,
    prefetched with ReconciliationMatch and Invoice details to prevent N+1 queries.
    """
    current_company, _ = get_user_company_context(request)
    if current_company is None:
        return Response(
            {"error": "No active company profile found."},
            status=status.HTTP_400_BAD_REQUEST,
        )

    status_filter = (request.GET.get("status") or "ALL").strip().upper()
    base_qs = BankTransaction.objects.filter(company=current_company)

    counts = base_qs.aggregate(
        all=Count("id"),
        suggested=Count("id", filter=Q(status="SUGGESTED")),
        unmatched=Count("id", filter=Q(status="UNMATCHED")),
        reconciled=Count("id", filter=Q(status="RECONCILED")),
    )

    qs = (
        base_qs.select_related("ingestion_job")
        .prefetch_related(
            Prefetch(
                "matches",
                queryset=ReconciliationMatch.objects.select_related(
                    "invoice", "invoice__customer", "approved_by"
                ).order_by("-confidence_score", "-created_at"),
            )
        )
        .order_by("-transaction_date", "-id")
    )

    if status_filter in ("UNMATCHED", "SUGGESTED", "RECONCILED", "IGNORED"):
        qs = qs.filter(status=status_filter)

    try:
        page_num = max(1, int(request.GET.get("page", 1)))
    except (ValueError, TypeError):
        page_num = 1

    paginator = Paginator(qs, 25)
    page_obj = paginator.get_page(page_num)

    open_invoices = [
        {
            "id": inv.id,
            "invoice_number": inv.invoice_number,
            "customer_name": inv.customer.name,
            "total": str(inv.total),
            "remaining_amount": str(
                (inv.total - Decimal(str(getattr(inv, "paid_sum", None) or "0.00"))).quantize(
                    Decimal("0.01")
                )
            ),
            "status": inv.status,
        }
        for inv in _get_open_invoices_with_balance(current_company)
    ]

    return Response(
        {
            "transactions": BankTransactionSerializer(page_obj.object_list, many=True).data,
            "counts": counts,
            "open_invoices": open_invoices,
            "pagination": {
                "page": page_obj.number,
                "total_pages": paginator.num_pages,
                "total_count": paginator.count,
            },
        },
        status=status.HTTP_200_OK,
    )


@api_view(["POST"])
@permission_classes([IsAuthenticated])
def api_v2_approve_match(request, match_id):
    """
    Atomically approve a SUGGESTED ReconciliationMatch using select_for_update()
    so concurrent approvals cannot overpay an invoice.
    Records Payment(s) for bank_tx.amount + tds_deducted so the invoice flips to PAID.
    """
    current_company, _ = get_user_company_context(request)
    if current_company is None:
        return Response(
            {"error": "No active company profile found."},
            status=status.HTTP_400_BAD_REQUEST,
        )

    with transaction.atomic():
        match = (
            ReconciliationMatch.objects.select_for_update()
            .select_related("bank_transaction", "invoice")
            .filter(id=match_id, company=current_company)
            .first()
        )
        if match is None:
            return Response(
                {"error": "Reconciliation match not found."},
                status=status.HTTP_404_NOT_FOUND,
            )

        tx = (
            BankTransaction.objects.select_for_update()
            .filter(id=match.bank_transaction_id, company=current_company)
            .first()
        )
        if tx is None:
            return Response(
                {"error": "Associated bank transaction not found."},
                status=status.HTTP_404_NOT_FOUND,
            )

        if match.status != "SUGGESTED":
            return Response(
                {"error": f"Match is already {match.status.lower()}."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        if tx.status == "RECONCILED":
            return Response(
                {"error": "This bank transaction has already been reconciled."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        utr_label = tx.utr_number or "N/A"
        recorded_payments = []

        try:
            if match.match_type == "SPLIT_PAYMENT" and match.split_invoice_ids:
                locked_invoices = list(
                    Invoice.objects.select_for_update()
                    .filter(id__in=match.split_invoice_ids, company=current_company)
                    .order_by("id")
                )
                if len(locked_invoices) != len(match.split_invoice_ids):
                    return Response(
                        {"error": "One or more split invoices could not be found."},
                        status=status.HTTP_400_BAD_REQUEST,
                    )
                total_split_remaining = Decimal("0.00")
                inv_remaining_map = {}
                for inv in locked_invoices:
                    paid = inv.payments.aggregate(total=Sum("amount"))["total"] or Decimal("0.00")
                    rem = (inv.total - paid).quantize(Decimal("0.01"))
                    inv_remaining_map[inv.id] = rem
                    total_split_remaining += rem

                if total_split_remaining != tx.amount:
                    return Response(
                        {"error": "Split invoice balances no longer match transaction amount."},
                        status=status.HTTP_400_BAD_REQUEST,
                    )

                for inv in locked_invoices:
                    rem = inv_remaining_map[inv.id]
                    if rem > Decimal("0.00"):
                        p, _, _, _ = _record_invoice_payment_atomic(
                            invoice_id=inv.id,
                            company=current_company,
                            amount=rem,
                            payment_method="BANK",
                            payment_date_value=tx.transaction_date,
                            notes=f"Reconciled via Bank UTR {utr_label} (Split Payment)",
                        )
                        recorded_payments.append(p.id)
            else:
                settlement_amount = (tx.amount + match.tds_deducted).quantize(Decimal("0.01"))
                if match.tds_deducted > Decimal("0.00"):
                    notes = (
                        f"Reconciled via Bank UTR {utr_label} | "
                        f"Cash: ₹{tx.amount} | TDS ({match.match_type}): ₹{match.tds_deducted}"
                    )
                else:
                    notes = f"Reconciled via Bank UTR {utr_label} | Cash: ₹{tx.amount}"

                p, _, _, _ = _record_invoice_payment_atomic(
                    invoice_id=match.invoice_id,
                    company=current_company,
                    amount=settlement_amount,
                    payment_method="BANK",
                    payment_date_value=tx.transaction_date,
                    notes=notes,
                )
                recorded_payments.append(p.id)
        except ValueError as exc:
            return Response({"error": str(exc)}, status=status.HTTP_400_BAD_REQUEST)

        match.status = "APPROVED"
        match.approved_by = request.user
        match.approved_at = timezone.now()
        match.save(update_fields=["status", "approved_by", "approved_at"])

        ReconciliationMatch.objects.filter(
            company=current_company, bank_transaction=tx, status="SUGGESTED"
        ).exclude(id=match.id).update(status="REJECTED")

        tx.status = "RECONCILED"
        tx.save(update_fields=["status"])

        AuditLog.objects.create(
            company=current_company,
            actor=request.user,
            action="MATCH_APPROVED",
            target_type="ReconciliationMatch",
            target_id=match.id,
            metadata={
                "bank_transaction_id": tx.id,
                "invoice_id": match.invoice_id,
                "split_invoice_ids": match.split_invoice_ids,
                "match_type": match.match_type,
                "cash_amount": str(tx.amount),
                "tds_deducted": str(match.tds_deducted),
                "payment_ids": recorded_payments,
            },
        )

    return Response(
        {"message": "Match approved and payment recorded.", "match_id": match.id},
        status=status.HTTP_200_OK,
    )


@api_view(["POST"])
@permission_classes([IsAuthenticated])
def api_v2_reject_match(request, match_id):
    """
    Reject a SUGGESTED match scoped to current_company and log to AuditLog.
    """
    current_company, _ = get_user_company_context(request)
    if current_company is None:
        return Response(
            {"error": "No active company profile found."},
            status=status.HTTP_400_BAD_REQUEST,
        )

    with transaction.atomic():
        match = (
            ReconciliationMatch.objects.select_for_update()
            .filter(id=match_id, company=current_company)
            .first()
        )
        if match is None:
            return Response(
                {"error": "Reconciliation match not found."},
                status=status.HTTP_404_NOT_FOUND,
            )

        if match.status != "SUGGESTED":
            return Response(
                {"error": f"Match is already {match.status.lower()}."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        match.status = "REJECTED"
        match.save(update_fields=["status"])

        tx = (
            BankTransaction.objects.select_for_update()
            .filter(id=match.bank_transaction_id, company=current_company)
            .first()
        )
        if tx is None:
            return Response(
                {"error": "Associated bank transaction not found."},
                status=status.HTTP_404_NOT_FOUND,
            )
        has_remaining = ReconciliationMatch.objects.filter(
            company=current_company, bank_transaction=tx, status="SUGGESTED"
        ).exists()
        if tx.status != "RECONCILED" and not has_remaining:
            tx.status = "UNMATCHED"
            tx.save(update_fields=["status"])

        AuditLog.objects.create(
            company=current_company,
            actor=request.user,
            action="MATCH_REJECTED",
            target_type="ReconciliationMatch",
            target_id=match.id,
            metadata={
                "bank_transaction_id": tx.id,
                "invoice_id": match.invoice_id,
                "match_type": match.match_type,
            },
        )

    return Response({"message": "Match rejected."}, status=status.HTTP_200_OK)


@api_view(["POST"])
@permission_classes([IsAuthenticated])
def api_v2_manual_match(request, tx_id):
    """
    Manually link an unmatched CREDIT BankTransaction to an open Invoice
    belonging to current_company (with optional tds_deducted) and approve atomically.
    """
    current_company, _ = get_user_company_context(request)
    if current_company is None:
        return Response(
            {"error": "No active company profile found."},
            status=status.HTTP_400_BAD_REQUEST,
        )

    invoice_id = request.data.get("invoice_id")
    if not invoice_id:
        return Response(
            {"error": "Please select an invoice."},
            status=status.HTTP_400_BAD_REQUEST,
        )

    try:
        tds_deducted = Decimal(str(request.data.get("tds_deducted", "0.00")).strip() or "0.00")
    except (InvalidOperation, TypeError, ValueError):
        return Response(
            {"error": "Enter a valid TDS amount."},
            status=status.HTTP_400_BAD_REQUEST,
        )

    if tds_deducted < Decimal("0.00"):
        return Response(
            {"error": "TDS amount cannot be negative."},
            status=status.HTTP_400_BAD_REQUEST,
        )

    with transaction.atomic():
        tx = (
            BankTransaction.objects.select_for_update()
            .filter(id=tx_id, company=current_company)
            .first()
        )
        if tx is None:
            return Response(
                {"error": "Bank transaction not found."},
                status=status.HTTP_404_NOT_FOUND,
            )

        if tx.transaction_type != "CREDIT":
            return Response(
                {"error": "Only CREDIT transactions can be matched to customer invoices."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        if tx.status == "RECONCILED":
            return Response(
                {"error": "This bank transaction has already been reconciled."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        settlement_amount = (tx.amount + tds_deducted).quantize(Decimal("0.01"))
        utr_label = tx.utr_number or "N/A"
        if tds_deducted > Decimal("0.00"):
            notes = (
                f"Manual Reconciliation via Bank UTR {utr_label} | "
                f"Cash: ₹{tx.amount} | TDS: ₹{tds_deducted}"
            )
        else:
            notes = f"Manual Reconciliation via Bank UTR {utr_label} | Cash: ₹{tx.amount}"

        try:
            payment, _, _, _ = _record_invoice_payment_atomic(
                invoice_id=invoice_id,
                company=current_company,
                amount=settlement_amount,
                payment_method="BANK",
                payment_date_value=tx.transaction_date,
                notes=notes,
            )
        except ValueError as exc:
            return Response({"error": str(exc)}, status=status.HTTP_400_BAD_REQUEST)

        match = ReconciliationMatch.objects.create(
            company=current_company,
            bank_transaction=tx,
            invoice=payment.invoice,
            match_type="MANUAL",
            confidence_score=Decimal("1.00"),
            tds_deducted=tds_deducted,
            status="APPROVED",
            approved_by=request.user,
            approved_at=timezone.now(),
        )

        ReconciliationMatch.objects.filter(
            company=current_company, bank_transaction=tx, status="SUGGESTED"
        ).update(status="REJECTED")

        tx.status = "RECONCILED"
        tx.save(update_fields=["status"])

        AuditLog.objects.create(
            company=current_company,
            actor=request.user,
            action="MANUAL_LINKED",
            target_type="ReconciliationMatch",
            target_id=match.id,
            metadata={
                "bank_transaction_id": tx.id,
                "invoice_id": payment.invoice_id,
                "cash_amount": str(tx.amount),
                "tds_deducted": str(tds_deducted),
                "payment_id": payment.id,
            },
        )

    return Response(
        {
            "message": "Transaction manually matched and payment recorded.",
            "match_id": match.id,
            "payment_id": payment.id,
        },
        status=status.HTTP_200_OK,
    )


@api_view(["GET"])
@permission_classes([IsAuthenticated])
def api_v2_audit_logs(request):
    """
    Return recent immutable AuditLog entries for current_company.
    """
    current_company, _ = get_user_company_context(request)
    if current_company is None:
        return Response(
            {"error": "No active company profile found."},
            status=status.HTTP_400_BAD_REQUEST,
        )

    logs = (
        AuditLog.objects.filter(company=current_company)
        .select_related("actor")
        .order_by("-created_at")[:50]
    )
    return Response(
        {"audit_logs": AuditLogSerializer(logs, many=True).data},
        status=status.HTTP_200_OK,
    )
