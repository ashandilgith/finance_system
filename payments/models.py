"""Data model: one reference carries a payment through Budget → Request → Approve → Verify → Pay → Settle.

Money rule from the brief (per budget line per month):

    available = approved budget − paid − reserved

Funds are *reserved* when the fully approved request reaches Finance and move to *paid*
exactly once, when Accounts Payable confirms the disbursement. Requests still in approval
are not reserved, but approvers see a *projected* balance that includes them.
"""
from decimal import Decimal

from django.conf import settings
from django.core.validators import MinValueValidator
from django.db import models
from django.urls import reverse

MONEY = dict(max_digits=14, decimal_places=2)
POSITIVE = [MinValueValidator(Decimal("0.01"))]
ZERO = Decimal("0")
User = settings.AUTH_USER_MODEL


class Role(models.TextChoices):
    REQUESTER = "requester", "Requester"
    HEAD = "head", "Cost-centre head"
    PASTOR = "pastor", "Senior pastor"
    TREASURER = "treasurer", "Treasurer"
    COMMITTEE = "committee", "Finance Committee"
    FINANCE = "finance", "Finance"
    ACCOUNTANT = "accountant", "Accountant"
    AP = "ap", "Accounts Payable"
    AUDITOR = "auditor", "Auditor (read-only)"


class Member(models.Model):
    """A system user's church-wide roles. Cost-centre roles live on CostCentre."""

    user = models.OneToOneField(User, on_delete=models.CASCADE, related_name="member")
    roles = models.JSONField(default=list, blank=True, help_text="Church-wide roles, e.g. ['finance', 'treasurer']")
    delegate = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, related_name="+",
                                 help_text="Acts for this person while they are away")
    away_until = models.DateField(null=True, blank=True)

    def has(self, role):
        return role in (self.roles or [])

    def __str__(self):
        return self.user.get_full_name() or self.user.username


class CostCentre(models.Model):
    code = models.CharField(max_length=10, unique=True, help_text="Used in references, e.g. MIS")
    name = models.CharField(max_length=120)
    head = models.ForeignKey(User, on_delete=models.PROTECT, related_name="headed_centres")
    head_substitute = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, related_name="+",
                                        help_text="Independent approver when the head is the requester or payee")
    requesters = models.ManyToManyField(User, blank=True, related_name="request_centres")
    head_limit = models.DecimalField(**MONEY, default=Decimal("50000"),
                                     help_text="Within-budget amount the head may approve alone")

    class Meta:
        ordering = ["code"]

    def __str__(self):
        return f"{self.code} – {self.name}"


class BudgetLine(models.Model):
    cost_centre = models.ForeignKey(CostCentre, on_delete=models.CASCADE, related_name="lines")
    name = models.CharField(max_length=120)
    account_code = models.CharField(max_length=30, blank=True, help_text="QuickBooks account for the export")

    class Meta:
        ordering = ["cost_centre__code", "name"]
        unique_together = [("cost_centre", "name")]

    def __str__(self):
        return f"{self.cost_centre.code} · {self.name}"


class MonthlyBudget(models.Model):
    """Approved amount for a line in a month. Row-locked during reservation (the ACID guard)."""

    line = models.ForeignKey(BudgetLine, on_delete=models.CASCADE, related_name="months")
    period = models.CharField(max_length=7, help_text="YYYY-MM")
    approved = models.DecimalField(**MONEY, default=ZERO)
    authorised_by = models.ForeignKey(User, on_delete=models.PROTECT, null=True, blank=True, related_name="+")

    class Meta:
        unique_together = [("line", "period")]
        ordering = ["period"]

    def __str__(self):
        return f"{self.line} {self.period}"


class Person(models.Model):
    """A payee or advance holder, one record across the whole church (checked church-wide)."""

    name = models.CharField(max_length=160, unique=True)
    user = models.OneToOneField(User, on_delete=models.SET_NULL, null=True, blank=True, related_name="person")
    is_supplier = models.BooleanField(default=False)
    advance_limit = models.DecimalField(**MONEY, default=Decimal("150000"))
    bank_details = models.TextField(blank=True)

    class Meta:
        ordering = ["name"]

    def __str__(self):
        return self.name


class ApprovalRule(models.Model):
    """Treasurer's preset route above the head: who approves next, by amount band and type."""

    cost_centre = models.ForeignKey(CostCentre, on_delete=models.CASCADE, null=True, blank=True,
                                    help_text="Blank = applies to every cost centre")
    kind = models.CharField(max_length=15, blank=True, help_text="Blank = every request type")
    min_amount = models.DecimalField(**MONEY, default=ZERO, help_text="Applies when amount is above this")
    roles = models.JSONField(default=list, help_text="Approver roles in order, e.g. ['pastor', 'treasurer']")
    valid_from = models.DateField(null=True, blank=True)
    valid_to = models.DateField(null=True, blank=True)

    class Meta:
        ordering = ["-min_amount"]

    def __str__(self):
        return f"> {self.min_amount:,.0f}: {' → '.join(self.roles)}"


class PaymentRequest(models.Model):
    class Kind(models.TextChoices):
        SUPPLIER = "supplier", "Supplier payment"
        ADVANCE = "advance", "Personal advance"
        REIMBURSE = "reimburse", "Reimbursement"

    class Method(models.TextChoices):
        TRANSFER = "transfer", "Bank transfer"
        CHEQUE = "cheque", "Cheque"
        CASH = "cash", "Cash"

    class Status(models.TextChoices):
        WITH_APPROVER = "approving", "With approver"
        CLARIFY = "clarify", "Clarify"
        EXCEPTION = "exception", "Exception pending"
        REJECTED = "rejected", "Rejected"
        RESERVED = "reserved", "Reserved – with Finance"
        PENDING_DOCS = "pending_docs", "Pending Documentation"
        READY = "ready", "Ready and queued"
        IN_BATCH = "in_batch", "In signed batch"
        FAILED = "failed", "Failed or uncertain"
        PAID = "paid", "Paid"
        CANCELLED = "cancelled", "Cancelled"

    APPROVAL_STATES = (Status.WITH_APPROVER, Status.CLARIFY, Status.EXCEPTION)
    RESERVED_STATES = (Status.RESERVED, Status.PENDING_DOCS, Status.READY, Status.IN_BATCH, Status.FAILED)

    reference = models.CharField(max_length=30, unique=True, editable=False)
    requester = models.ForeignKey(User, on_delete=models.PROTECT, related_name="requests")
    line = models.ForeignKey(BudgetLine, on_delete=models.PROTECT, related_name="requests")
    period = models.CharField(max_length=7)
    kind = models.CharField(max_length=10, choices=Kind.choices)
    payee = models.ForeignKey(Person, on_delete=models.PROTECT, related_name="requests")
    amount = models.DecimalField(**MONEY, validators=POSITIVE)
    purpose = models.CharField(max_length=255)
    method = models.CharField(max_length=10, choices=Method.choices, default=Method.TRANSFER)
    requested_date = models.DateField(null=True, blank=True)
    status = models.CharField(max_length=15, choices=Status.choices, default=Status.WITH_APPROVER)
    route = models.JSONField(default=list, help_text="Approver roles still to act, first = current")
    linked_advance = models.ForeignKey("self", on_delete=models.PROTECT, null=True, blank=True,
                                       related_name="excess_claims", help_text="For an excess claim on an advance")
    over_budget = models.DecimalField(**MONEY, default=ZERO)
    exception_reason = models.CharField(max_length=255, blank=True)
    scheduled_date = models.DateField(null=True, blank=True)
    missing_docs_note = models.CharField(max_length=255, blank=True)
    originals_received = models.BooleanField(default=False)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["-created_at"]

    def __str__(self):
        return f"{self.reference} {self.purpose}"

    def get_absolute_url(self):
        return reverse("request_detail", args=[self.pk])

    @property
    def cost_centre(self):
        return self.line.cost_centre

    @property
    def current_approver_role(self):
        return self.route[0] if self.route and self.status == self.Status.WITH_APPROVER else None


class Decision(models.Model):
    request = models.ForeignKey(PaymentRequest, on_delete=models.CASCADE, related_name="decisions")
    role = models.CharField(max_length=15)
    decision = models.CharField(max_length=12)   # approve | clarify | reject | exception
    comment = models.TextField(blank=True)
    snapshot = models.JSONField(default=dict, blank=True)
    by = models.ForeignKey(User, on_delete=models.PROTECT, related_name="+")
    at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["at", "pk"]


class Attachment(models.Model):
    request = models.ForeignKey(PaymentRequest, on_delete=models.CASCADE, related_name="attachments")
    file = models.FileField(upload_to="evidence/%Y/%m/")
    note = models.CharField(max_length=200, blank=True)
    ai_data = models.JSONField(default=dict, blank=True)
    uploaded_by = models.ForeignKey(User, on_delete=models.PROTECT, related_name="+")
    uploaded_at = models.DateTimeField(auto_now_add=True)

    @property
    def filename(self):
        return self.file.name.rsplit("/", 1)[-1]


class PaymentBatch(models.Model):
    class Status(models.TextChoices):
        DRAFT = "draft", "Draft"
        SIGNED = "signed", "Signed off"
        DONE = "done", "Results recorded"

    run_date = models.DateField()
    method = models.CharField(max_length=10, choices=PaymentRequest.Method.choices)
    status = models.CharField(max_length=10, choices=Status.choices, default=Status.DRAFT)
    signed_total = models.DecimalField(**MONEY, null=True, blank=True)
    signed_rows = models.PositiveIntegerField(null=True, blank=True)
    signed_by = models.ForeignKey(User, on_delete=models.PROTECT, null=True, blank=True, related_name="+")
    signed_at = models.DateTimeField(null=True, blank=True)
    created_by = models.ForeignKey(User, on_delete=models.PROTECT, related_name="+")

    class Meta:
        ordering = ["-run_date", "-pk"]

    def __str__(self):
        return f"Batch {self.pk} · {self.run_date:%a %d %b} · {self.get_method_display()}"


class Payment(models.Model):
    """One row of a batch. Only Accounts Payable's confirmation turns it into money paid."""

    class Outcome(models.TextChoices):
        PENDING = "pending", "Awaiting result"
        PAID = "paid", "Paid"
        FAILED = "failed", "Failed"

    request = models.ForeignKey(PaymentRequest, on_delete=models.PROTECT, related_name="payments")
    batch = models.ForeignKey(PaymentBatch, on_delete=models.PROTECT, related_name="rows")
    amount = models.DecimalField(**MONEY)
    outcome = models.CharField(max_length=10, choices=Outcome.choices, default=Outcome.PENDING)
    reference = models.CharField(max_length=80, blank=True, help_text="Bank / cheque / cash voucher reference")
    paid_on = models.DateField(null=True, blank=True)
    confirmed_by = models.ForeignKey(User, on_delete=models.PROTECT, null=True, blank=True, related_name="+")
    qb_export = models.ForeignKey("QuickBooksExport", on_delete=models.PROTECT, null=True, blank=True,
                                  related_name="payments")


class Settlement(models.Model):
    class Status(models.TextChoices):
        SUBMITTED = "submitted", "Settlement submitted"
        HEAD_APPROVED = "head_ok", "Head approved"
        RETURNED = "returned", "Returned for correction"
        CLOSED = "closed", "Closed"

    advance = models.OneToOneField(PaymentRequest, on_delete=models.PROTECT, related_name="settlement")
    spent = models.DecimalField(**MONEY)
    cash_returned = models.DecimalField(**MONEY, default=ZERO)
    return_reference = models.CharField(max_length=80, blank=True, help_text="Cashier receipt or deposit slip")
    notes = models.TextField(blank=True)
    status = models.CharField(max_length=10, choices=Status.choices, default=Status.SUBMITTED)
    submitted_at = models.DateTimeField(auto_now_add=True)
    qb_posting_ref = models.CharField(max_length=80, blank=True)
    closed_by = models.ForeignKey(User, on_delete=models.PROTECT, null=True, blank=True, related_name="+")
    closed_at = models.DateTimeField(null=True, blank=True)

    @property
    def excess(self):
        return max(self.spent - self.advance.amount, ZERO)


class QuickBooksExport(models.Model):
    created_by = models.ForeignKey(User, on_delete=models.PROTECT, related_name="+")
    created_at = models.DateTimeField(auto_now_add=True)
    row_count = models.PositiveIntegerField(default=0)
    total = models.DecimalField(**MONEY, default=ZERO)


class AuditLog(models.Model):
    actor = models.ForeignKey(User, on_delete=models.PROTECT, null=True, related_name="+")
    action = models.CharField(max_length=40)
    message = models.TextField()
    request = models.ForeignKey(PaymentRequest, on_delete=models.CASCADE, null=True, blank=True, related_name="audit")
    at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-at", "-pk"]


class OutboundEmail(models.Model):
    to = models.JSONField(default=list)
    subject = models.CharField(max_length=255)
    body = models.TextField()
    status = models.CharField(max_length=12, default="simulated")
    recipients = models.ManyToManyField(User, blank=True, related_name="inbox")
    request = models.ForeignKey(PaymentRequest, on_delete=models.SET_NULL, null=True, blank=True, related_name="emails")
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-created_at", "-pk"]
