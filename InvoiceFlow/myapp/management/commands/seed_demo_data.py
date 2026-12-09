from django.core.management.base import BaseCommand
from django.contrib.auth.models import User
from django.db import transaction
from datetime import date, timedelta
from decimal import Decimal

from myapp.models import Company, Membership, Customer, Product, Invoice, InvoiceItem, Payment


class Command(BaseCommand):
    help = 'Seed demo data for interviewers (demo user, company, customers, products, invoices)'

    def handle(self, *args, **options):
        self.stdout.write(self.style.WARNING('Seeding demo data...'))

        try:
            with transaction.atomic():
                # Create or update demo user
                demo_user, created = User.objects.update_or_create(
                    username='demo',
                    defaults={
                        'email': 'demo@invoiceflow.com',
                        'first_name': 'Demo',
                        'is_active': True,
                    }
                )
                if created:
                    demo_user.set_password('demo123')
                    demo_user.save()
                    self.stdout.write(self.style.SUCCESS('Created demo user: demo@invoiceflow.com / demo123'))
                else:
                    demo_user.set_password('demo123')
                    demo_user.save()
                    self.stdout.write(self.style.SUCCESS('Updated demo user password'))

                # Create demo company
                demo_company, created = Company.objects.update_or_create(
                    name='TechSolutions Demo Pvt Ltd',
                    defaults={
                        'email': 'contact@techsolutions.demo',
                        'phone': '+91 98765 43210',
                        'address': '123 Tech Park, Sector 15, Gurugram, Haryana 122001',
                        'gst_number': '29AAAC1234F1Z1',
                    }
                )
                if created:
                    self.stdout.write(self.style.SUCCESS('Created demo company: TechSolutions Demo Pvt Ltd'))
                else:
                    self.stdout.write(self.style.SUCCESS('Updated demo company'))

                # Create membership for demo user
                membership, created = Membership.objects.update_or_create(
                    user=demo_user,
                    company=demo_company,
                    defaults={'role': 'OWNER'}
                )
                if created:
                    self.stdout.write(self.style.SUCCESS('Created membership for demo user'))

                # Clear existing demo data
                Customer.objects.filter(company=demo_company).delete()
                Product.objects.filter(company=demo_company).delete()
                Invoice.objects.filter(company=demo_company).delete()
                self.stdout.write(self.style.WARNING('Cleared existing demo data'))

                # Create sample customers
                customers = [
                    {
                        'name': 'Acme Corporation',
                        'email': 'billing@acme.com',
                        'phone': '+91 98765 11111',
                        'address': '456 Business Park, Mumbai, Maharashtra 400001',
                        'gst_number': '27AAAC5678F1Z2',
                    },
                    {
                        'name': 'Global Enterprises Ltd',
                        'email': 'accounts@globalent.com',
                        'phone': '+91 98765 22222',
                        'address': '789 Industrial Area, Bangalore, Karnataka 560001',
                        'gst_number': '29BBBC9012G3Z3',
                    },
                    {
                        'name': 'Stark Industries',
                        'email': 'finance@stark.com',
                        'phone': '+91 98765 33333',
                        'address': '101 Tower, New York, NY 10001',
                        'gst_number': '33CCCD3456H4Z4',
                    },
                ]
                created_customers = []
                for cust_data in customers:
                    customer = Customer.objects.create(company=demo_company, **cust_data)
                    created_customers.append(customer)
                self.stdout.write(self.style.SUCCESS(f'Created {len(created_customers)} customers'))

                # Create sample products
                products = [
                    {
                        'name': 'Web Development Services',
                        'description': 'Full-stack web development and maintenance',
                        'price': Decimal('50000.00'),
                        'tax': Decimal('18.00'),
                    },
                    {
                        'name': 'Mobile App Development',
                        'description': 'iOS and Android app development',
                        'price': Decimal('100000.00'),
                        'tax': Decimal('18.00'),
                    },
                    {
                        'name': 'Cloud Hosting',
                        'description': 'Monthly cloud infrastructure and hosting',
                        'price': Decimal('5000.00'),
                        'tax': Decimal('18.00'),
                    },
                    {
                        'name': 'Technical Support',
                        'description': '24/7 technical support and maintenance',
                        'price': Decimal('10000.00'),
                        'tax': Decimal('18.00'),
                    },
                    {
                        'name': 'Database Management',
                        'description': 'Database design, optimization, and backup',
                        'price': Decimal('15000.00'),
                        'tax': Decimal('18.00'),
                    },
                ]
                created_products = []
                for prod_data in products:
                    product = Product.objects.create(company=demo_company, **prod_data)
                    created_products.append(product)
                self.stdout.write(self.style.SUCCESS(f'Created {len(created_products)} products'))

                # Create sample invoices
                invoice_counter = 1000
                for i, customer in enumerate(created_customers):
                    invoice_number = f'INV-{invoice_counter + i}'
                    issue_date = date.today() - timedelta(days=30 - i * 10)
                    due_date = issue_date + timedelta(days=30)

                    invoice = Invoice.objects.create(
                        company=demo_company,
                        customer=customer,
                        invoice_number=invoice_number,
                        issue_date=issue_date,
                        due_date=due_date,
                        status='PAID' if i < 2 else 'SENT',
                        notes='Thank you for your business!',
                    )

                    # Add invoice items
                    for j, product in enumerate(created_products[:3]):
                        quantity = Decimal('1') if j == 0 else Decimal('2')
                        unit_price = product.price
                        tax = product.tax
                        discount = Decimal('0')
                        line_total = (unit_price * quantity) * (1 + tax / 100)

                        InvoiceItem.objects.create(
                            invoice=invoice,
                            product=product,
                            quantity=quantity,
                            unit_price=unit_price,
                            tax=tax,
                            discount=discount,
                            line_total=line_total,
                        )

                    # Calculate invoice totals
                    items = invoice.items.all()
                    subtotal = sum(item.line_total / (1 + item.tax / 100) for item in items)
                    tax_amount = sum(item.line_total - (item.line_total / (1 + item.tax / 100)) for item in items)
                    discount_amount = Decimal('0')
                    total = subtotal + tax_amount - discount_amount

                    invoice.subtotal = subtotal
                    invoice.tax_amount = tax_amount
                    invoice.discount_amount = discount_amount
                    invoice.total = total
                    invoice.save()

                    # Add payment for paid invoices
                    if invoice.status == 'PAID':
                        Payment.objects.create(
                            invoice=invoice,
                            amount=total,
                            payment_method='UPI',
                            payment_date=issue_date + timedelta(days=15),
                            notes='Payment received via UPI',
                        )

                self.stdout.write(self.style.SUCCESS(f'Created {len(created_customers)} invoices with items and payments'))

                self.stdout.write(self.style.SUCCESS('\nDemo data seeded successfully!'))
                self.stdout.write(self.style.WARNING('\nDemo credentials:'))
                self.stdout.write(self.style.WARNING('  Email: demo@invoiceflow.com'))
                self.stdout.write(self.style.WARNING('  Password: demo123'))

        except Exception as e:
            self.stdout.write(self.style.ERROR(f'Error seeding demo data: {e}'))
            raise
