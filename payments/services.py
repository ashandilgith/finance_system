"""Workflow rules. Views stay thin; every state change happens here, in a transaction, with an audit entry.

Arithmetic, thresholds and eligibility are deterministic Python. The AI never decides anything.
"""
from __future__ import annotations

import csv
import io
from dataclasses import dataclass
from datetime import date
from decimal import Decimal

from django.conf import settings
from django.contrib.auth import get_user_model
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import IntegrityError, transaction
from django.db.models import Q, Sum
from django.utils import timezone

from .models import (ZERO, ApprovalRule, AuditLog, CostCentre, Decision, Member, MonthlyBudget, OutboundEmail,
                     Payment, PaymentBatch, PaymentRequest, Person, QuickBooksExport, Role, Settlement)

S = PaymentRequest.Status


# --------------------------------------------------------------------------- people and roles

def member(user):
    m, _ = Member.objects.get_or_create(user=user)
    return m


def has_role(user, role, centre: CostCentre | None = None) -> bool:
    """True if the user holds ``role`` – directly, or as delegate for someone who is away."""
    if not user.is_authenticated:
        return False
    if role == Role.HEAD:
        if centre is None:
            return CostCentre.objects.filter(Q(head=user) | Q(head_substitute=user)).exists()
        return user.pk == centre.head_id or _delegates_for(user, centre.head)
    if member(user).has(role):
        return True
    return any(m.has(role) for m in Member.objects.filter(delegate=user, away_until__gte=date.today()))


def _delegates_for(user, principal):
    m = Member.objects.filter(user=principal).first()
    return bool(m and m.delegate_id == user.pk and m.away_until and m.away_until >= date.today())


def users_with_role(role, centre=None):
    U = get_user_model()
    if role == Role.HEAD and centre is not None:
        return [centre.head]
    return [m.user for m in Member.objects.select_related("user") if m.has(role) and m.user.is_active]


def is_finance(user):
    return any(has_role(user, r) for r in (Role.FINANCE, Role.ACCOUNTANT, Role.AP, Role.TREASURER))


def sees_everything(user):
    return user.is_superuser or any(has_role(user, r) for r in (
        Role.FINANCE, Role.ACCOUNTANT, Role.AP, Role.TREASURER, Role.COMMITTEE, Role.AUDITOR, Role.PASTOR))


def require(cond, msg="You do not have permission to do that."):
    if not cond:
        raise PermissionDenied(msg)


def log(actor, action, message, request=None):
    AuditLog.objects.create(actor=actor, action=action, message=message, request=request)


def lkr(x):
    return f"LKR {Decimal(x):,.2f}"


def notify(users, subject, body, request=None):
    users = [u for u in dict.fromkeys(users) if u is not None]
    email = OutboundEmail.objects.create(
        to=[u.email for u in users if u.email], subject=subject, request=request,
        body=body + (f"\n\nOpen: {settings.SITE_URL}{request.get_absolute_url()}" if request else ""),
        status="simulated" if settings.EMAIL_PROVIDER == "simulated" else "queued")
    email.recipients.set(users)
    return email


# --------------------------------------------------------------------------- budget position

@dataclass
class Position:
    approved: Decimal = ZERO
    paid: Decimal = ZERO
    reserved: Decimal = ZERO
    in_approval: Decimal = ZERO

    @property
    def available(self):
        return self.approved - self.paid - self.reserved

    @property
    def projected(self):
        return self.available - self.in_approval


def position(line, period) -> Position:
    budget = MonthlyBudget.objects.filter(line=line, period=period).first()
    reqs = PaymentRequest.objects.filter(line=line, period=period)
    paid = Payment.objects.filter(request__line=line, request__period=period,
                                  outcome=Payment.Outcome.PAID).aggregate(t=Sum("amount"))["t"] or ZERO
    # A verified cash return restores the line in the advance's month (open decision in the brief: confirm with Finance).
    returned = Settlement.objects.filter(advance__line=line, advance__period=period,
                                         status=Settlement.Status.CLOSED).aggregate(t=Sum("cash_returned"))["t"] or ZERO
    reserved = reqs.filter(status__in=PaymentRequest.RESERVED_STATES).aggregate(t=Sum("amount"))["t"] or ZERO
    in_approval = reqs.filter(status__in=PaymentRequest.APPROVAL_STATES).aggregate(t=Sum("amount"))["t"] or ZERO
    return Position(approved=budget.approved if budget else ZERO, paid=paid - returned,
                    reserved=reserved, in_approval=in_approval)


def open_advances(person, exclude_pk=None):
    """Advances for this person, in any cost centre, that are reserved/paid and not yet closed."""
    qs = PaymentRequest.objects.filter(payee=person, kind=PaymentRequest.Kind.ADVANCE).exclude(pk=exclude_pk)
    qs = qs.filter(status__in=list(PaymentRequest.RESERVED_STATES) + [S.PAID, *PaymentRequest.APPROVAL_STATES])
    return [r for r in qs.select_related("line__cost_centre")
            if not (hasattr(r, "settlement") and r.settlement.status == Settlement.Status.CLOSED)]


def advance_check(person, amount, exclude_pk=None):
    """Returns a reason string if a Treasurer exception is needed, else ''."""
    others = [r for r in open_advances(person, exclude_pk) if r.status not in PaymentRequest.APPROVAL_STATES]
    reasons = []
    if others:
        reasons.append("open advance(s): " + ", ".join(f"{r.reference} ({r.line.cost_centre.code}, {lkr(r.amount)})"
                                                       for r in others))
    exposure = sum((r.amount for r in others), ZERO) + amount
    if exposure > person.advance_limit:
        reasons.append(f"exposure {lkr(exposure)} is over the personal limit {lkr(person.advance_limit)}")
    return "; ".join(reasons)


# --------------------------------------------------------------------------- routing

def build_route(req) -> list[str]:
    centre = req.line.cost_centre
    route = [Role.HEAD.value]
    rule = None
    if req.amount > centre.head_limit:
        today = date.today()
        for r in ApprovalRule.objects.filter(Q(cost_centre=centre) | Q(cost_centre__isnull=True)).order_by(
                "-cost_centre", "-min_amount"):
            if r.kind and r.kind != req.kind:
                continue
            if (r.valid_from and r.valid_from > today) or (r.valid_to and r.valid_to < today):
                continue
            if req.amount > r.min_amount:
                rule = r
                break
        route += rule.roles if rule else [Role.TREASURER.value]
    if (req.over_budget > 0 or req.exception_reason) and Role.TREASURER.value not in route:
        route.append(Role.TREASURER.value)
    return route


def can_act(user, req, role=None) -> bool:
    role = role or req.current_approver_role
    if role is None:
        return False
    centre = req.line.cost_centre
    if role == Role.HEAD:
        conflicted = centre.head_id in (req.requester_id, getattr(req.payee.user, "pk", None))
        approver_ok = (user.pk == centre.head_substitute_id) if conflicted else has_role(user, Role.HEAD, centre)
    else:
        approver_ok = has_role(user, role)
    return approver_ok and user.pk != req.requester_id and getattr(req.payee.user, "pk", None) != user.pk


def _next_reference(centre, period):
    prefix = f"{centre.code}-{period.replace('-', '')}-"
    last = (PaymentRequest.objects.filter(reference__startswith=prefix).order_by("-reference")
            .values_list("reference", flat=True).first())
    n = int(last.rsplit("-", 1)[1]) + 1 if last else 1
    return f"{prefix}{n:03d}"


# --------------------------------------------------------------------------- stage 2: request

def submit_request(user, *, line, period, kind, payee, amount, purpose, method=PaymentRequest.Method.TRANSFER,
                   requested_date=None, linked_advance=None):
    centre = line.cost_centre
    require(user.pk == centre.head_id or centre.requesters.filter(pk=user.pk).exists() or is_finance(user),
            f"You are not a named requester for {centre}.")
    if amount <= 0:
        raise ValidationError("Amount must be positive.")
    if not MonthlyBudget.objects.filter(line=line, period=period).exists():
        raise ValidationError(f"No approved budget for {line} in {period}; Finance must load it first.")
    if kind == PaymentRequest.Kind.REIMBURSE and linked_advance is not None:
        s = getattr(linked_advance, "settlement", None)
        if s is None or s.excess <= 0:
            raise ValidationError("That advance has no settled excess to claim.")
        claimed = linked_advance.excess_claims.exclude(status__in=[S.REJECTED, S.CANCELLED]).aggregate(
            t=Sum("amount"))["t"] or ZERO
        if claimed + amount > s.excess:
            raise ValidationError(f"Only {lkr(s.excess - claimed)} of the {lkr(s.excess)} excess is still unclaimed "
                                  "(already claimed amounts are flagged).")

    for attempt in range(3):
        try:
            with transaction.atomic():
                req = PaymentRequest(requester=user, line=line, period=period, kind=kind, payee=payee,
                                     amount=amount, purpose=purpose, method=method, requested_date=requested_date,
                                     linked_advance=linked_advance, reference=_next_reference(centre, period))
                pos = position(line, period)
                req.over_budget = max(amount - pos.projected, ZERO)
                if kind == PaymentRequest.Kind.ADVANCE:
                    req.exception_reason = advance_check(payee, amount)
                req.route = build_route(req)
                req.save()
                break
        except IntegrityError:
            if attempt == 2:
                raise
    extra = []
    if req.over_budget:
        extra.append(f"over budget by {lkr(req.over_budget)}")
    if req.exception_reason:
        extra.append("needs Treasurer exception: " + req.exception_reason)
    log(user, "request.submit", f"{req.get_kind_display()} {lkr(amount)} to {payee} – route "
        f"{' → '.join(req.route)}" + (f" ({'; '.join(extra)})" if extra else ""), req)
    _notify_approver(req)
    return req


def _approvers(req):
    role = req.current_approver_role
    if role is None:
        return []
    centre = req.line.cost_centre
    if role == Role.HEAD:
        conflicted = centre.head_id in (req.requester_id, getattr(req.payee.user, "pk", None))
        return [centre.head_substitute] if conflicted else [centre.head]
    return users_with_role(role)


def _notify_approver(req):
    notify(_approvers(req), f"[Approve] {req.reference} · {lkr(req.amount)} · {req.line}",
           f"{req.requester.get_full_name() or req.requester} requests {lkr(req.amount)} for {req.purpose} "
           f"(payee {req.payee}).", req)


# --------------------------------------------------------------------------- stage 3: approve and reserve

def decide(user, req, decision, comment=""):
    if decision not in ("approve", "clarify", "reject"):
        raise ValidationError("Unknown decision.")
    if req.status != S.WITH_APPROVER:
        raise ValidationError("This request is not waiting for an approval.")
    require(can_act(user, req), "You are not the approver for this step.")
    if decision in ("clarify", "reject") and not comment.strip():
        raise ValidationError("Add a comment explaining what is needed.")
    role = req.current_approver_role
    pos = position(req.line, req.period)
    Decision.objects.create(request=req, role=role, decision=decision, comment=comment, by=user, snapshot={
        "approved": str(pos.approved), "paid": str(pos.paid), "reserved": str(pos.reserved),
        "available": str(pos.available), "projected_after": str(pos.projected), "amount": str(req.amount)})
    if decision == "reject":
        req.status = S.REJECTED
        req.save()
        log(user, "request.reject", f"Rejected by {role}: {comment}", req)
        notify([req.requester], f"{req.reference} rejected", comment, req)
        return req
    if decision == "clarify":
        req.status = S.CLARIFY
        req.save()
        log(user, "request.clarify", f"{role} asks: {comment}", req)
        notify([req.requester], f"{req.reference} – clarification needed", comment, req)
        return req
    req.route = req.route[1:]
    if req.route:
        req.save()
        log(user, "request.approve", f"Approved by {role}; next: {req.route[0]}", req)
        _notify_approver(req)
        return req
    return _final_handoff(user, req, role)


def _final_handoff(user, req, role):
    """Recheck availability and eligibility, then reserve – in ONE locked transaction."""
    with transaction.atomic():
        # Lock the budget row and the person row: a second approval for the same line or the same
        # person waits here until this one commits, then sees its reservation.
        MonthlyBudget.objects.select_for_update().get(line=req.line, period=req.period)
        Person.objects.select_for_update().get(pk=req.payee_id)
        req = PaymentRequest.objects.select_for_update().get(pk=req.pk)
        pos = position(req.line, req.period)
        treasurer_ok = req.decisions.filter(role=Role.TREASURER, decision="approve").exists()
        problems = []
        if req.amount > pos.available and not treasurer_ok:
            problems.append(f"now over budget by {lkr(req.amount - pos.available)}")
        if req.kind == PaymentRequest.Kind.ADVANCE and not treasurer_ok:
            reason = advance_check(req.payee, req.amount, exclude_pk=req.pk)
            if reason:
                problems.append(reason)
        if problems:
            req.route = [Role.TREASURER.value]
            req.exception_reason = "; ".join(problems)
            req.over_budget = max(req.amount - pos.available, ZERO)
            req.save()
            log(user, "request.exception", "Final check failed – sent to the Treasurer: " + req.exception_reason, req)
            _notify_approver(req)
            return req
        req.status, req.route = S.RESERVED, []
        req.save()
        log(user, "request.reserved", f"Approved by {role}; {lkr(req.amount)} reserved on {req.line} {req.period}", req)
    notify(users_with_role(Role.FINANCE), f"[Verify] {req.reference} approved – check documents",
           f"{lkr(req.amount)} to {req.payee} is approved and reserved. Match the paper set and queue it.", req)
    notify([req.requester], f"{req.reference} approved", "Your request is approved and with Finance.", req)
    return req


def respond(user, req, response, new_amount=None):
    require(user.pk == req.requester_id, "Only the requester can respond.")
    if req.status != S.CLARIFY:
        raise ValidationError("No clarification was asked.")
    if not response.strip():
        raise ValidationError("Write a response.")
    if new_amount and new_amount != req.amount:
        req.amount = new_amount
        req.over_budget = max(new_amount - position(req.line, req.period).projected + req.amount, ZERO)
    req.status = S.WITH_APPROVER
    req.save()
    log(user, "request.respond", f"Response: {response}", req)
    _notify_approver(req)


def cancel(user, req, reason=""):
    require(user.pk == req.requester_id or is_finance(user))
    if req.status not in (*PaymentRequest.APPROVAL_STATES, S.RESERVED, S.PENDING_DOCS, S.READY):
        raise ValidationError("Only unpaid requests outside a signed batch can be cancelled.")
    released = req.status in PaymentRequest.RESERVED_STATES
    req.status = S.CANCELLED
    req.save()
    log(user, "request.cancel", f"Cancelled{' – reservation released' if released else ''}. {reason}".strip(), req)


# --------------------------------------------------------------------------- stage 4: verify

def verify(user, req, complete, note=""):
    require(has_role(user, Role.FINANCE), "Finance only.")
    if req.status not in (S.RESERVED, S.PENDING_DOCS):
        raise ValidationError("Only reserved requests are verified.")
    if complete:
        if not req.originals_received:
            raise ValidationError("Tick that the paper originals match the digital reference first.")
        req.status, req.missing_docs_note = S.READY, ""
        req.save()
        log(user, "verify.ready", "Paper and digital match – queued for a payment run", req)
    else:
        if not note.strip():
            raise ValidationError("Say what is missing.")
        req.status, req.missing_docs_note = S.PENDING_DOCS, note
        req.save()
        log(user, "verify.pending_docs", f"Pending Documentation: {note}", req)
        notify([req.requester, req.line.cost_centre.head], f"{req.reference} – documents missing",
               f"Finance needs: {note}", req)


def mark_originals(user, req):
    require(has_role(user, Role.FINANCE), "Finance only.")
    req.originals_received = True
    req.save(update_fields=["originals_received", "updated_at"])
    log(user, "verify.originals", "Paper originals received and matched to the reference", req)


# --------------------------------------------------------------------------- stage 5: pay

def create_batch(user, run_date, method, requests):
    require(has_role(user, Role.FINANCE), "Finance only.")
    reqs = [r for r in requests if r.status == S.READY and r.method == method]
    if not reqs:
        raise ValidationError("No ready requests for that method.")
    with transaction.atomic():
        batch = PaymentBatch.objects.create(run_date=run_date, method=method, created_by=user)
        for r in reqs:
            Payment.objects.create(request=r, batch=batch, amount=r.amount)
            r.scheduled_date = run_date
            r.save(update_fields=["scheduled_date", "updated_at"])
    log(user, "batch.create", f"{batch}: {len(reqs)} rows, {lkr(sum(r.amount for r in reqs))}")
    return batch


def sign_batch(user, batch):
    require(has_role(user, Role.ACCOUNTANT), "The accountant signs off batches.")
    require(user.pk != batch.created_by_id, "The person who prepared the batch cannot sign it off.")
    if batch.status != PaymentBatch.Status.DRAFT:
        raise ValidationError("Batch already signed.")
    with transaction.atomic():
        rows = list(batch.rows.select_related("request"))
        batch.signed_rows, batch.signed_total = len(rows), sum((p.amount for p in rows), ZERO)
        batch.signed_by, batch.signed_at, batch.status = user, timezone.now(), PaymentBatch.Status.SIGNED
        batch.save()
        for p in rows:
            p.request.status = S.IN_BATCH
            p.request.save(update_fields=["status", "updated_at"])
    log(user, "batch.sign", f"{batch} signed: {batch.signed_rows} rows, {lkr(batch.signed_total)}")


def confirm_payment(user, payment, paid, reference="", paid_on=None):
    require(has_role(user, Role.AP), "Accounts Payable confirms payments.")
    if payment.batch.status == PaymentBatch.Status.DRAFT:
        raise ValidationError("Sign off the batch first.")
    if payment.outcome == Payment.Outcome.PAID:
        raise ValidationError("Already confirmed as paid – reserved moves to paid only once.")
    req = payment.request
    with transaction.atomic():
        if paid:
            if not reference.strip():
                raise ValidationError("Enter the bank, cheque or cash voucher reference.")
            payment.outcome, payment.reference = Payment.Outcome.PAID, reference
            payment.paid_on, payment.confirmed_by = paid_on or date.today(), user
            req.status = S.PAID
        else:
            payment.outcome, payment.confirmed_by = Payment.Outcome.FAILED, user
            req.status = S.FAILED          # stays reserved until corrected or cancelled
        payment.save()
        req.save(update_fields=["status", "updated_at"])
        if not payment.batch.rows.filter(outcome=Payment.Outcome.PENDING).exists():
            payment.batch.status = PaymentBatch.Status.DONE
            payment.batch.save(update_fields=["status"])
    log(user, "payment.paid" if paid else "payment.failed",
        f"{'Paid' if paid else 'FAILED'} {lkr(payment.amount)} {reference}".strip(), req)
    notify([req.requester], f"{req.reference} {'paid' if paid else 'payment failed'}",
           f"{lkr(payment.amount)} {'was disbursed' if paid else 'could not be paid; Finance will correct it'}.", req)


def requeue_failed(user, req):
    require(has_role(user, Role.FINANCE), "Finance only.")
    if req.status != S.FAILED:
        raise ValidationError("Only failed payments are re-queued.")
    req.status = S.READY
    req.save(update_fields=["status", "updated_at"])
    log(user, "payment.requeue", "Failed payment corrected and re-queued", req)


# --------------------------------------------------------------------------- stage 6: settle

def submit_settlement(user, advance, spent, cash_returned=ZERO, return_reference="", notes=""):
    holder = getattr(advance.payee, "user", None)
    require(user.pk in (advance.requester_id, getattr(holder, "pk", None)), "Only the holder or requester settles.")
    if advance.kind != PaymentRequest.Kind.ADVANCE or advance.status != S.PAID:
        raise ValidationError("Only paid advances are settled.")
    if not advance.attachments.exists() and spent > 0:
        raise ValidationError("Attach the receipts (or a written representation) first.")
    if cash_returned != max(advance.amount - spent, ZERO):
        raise ValidationError(f"Cash returned must be {lkr(max(advance.amount - spent, ZERO))} "
                              f"(advance {lkr(advance.amount)} − spent {lkr(spent)}).")
    if cash_returned and not return_reference.strip():
        raise ValidationError("Enter the cashier receipt or deposit slip number for the returned cash.")
    s = getattr(advance, "settlement", None)
    if s and s.status not in (Settlement.Status.RETURNED,):
        raise ValidationError("A settlement is already in progress.")
    s = s or Settlement(advance=advance)
    s.spent, s.cash_returned, s.return_reference, s.notes = spent, cash_returned, return_reference, notes
    s.status = Settlement.Status.SUBMITTED
    s.save()
    msg = f"Settlement: spent {lkr(spent)}, returned {lkr(cash_returned)}"
    if s.excess:
        msg += f"; excess {lkr(s.excess)} must be claimed as a separate linked reimbursement"
    log(user, "settle.submit", msg, advance)
    notify([advance.line.cost_centre.head], f"[Review settlement] {advance.reference}", msg, advance)
    return s


def head_review_settlement(user, advance, approve, comment=""):
    require(has_role(user, Role.HEAD, advance.line.cost_centre), "The cost-centre head reviews settlements.")
    s = advance.settlement
    if s.status != Settlement.Status.SUBMITTED:
        raise ValidationError("Nothing to review.")
    s.status = Settlement.Status.HEAD_APPROVED if approve else Settlement.Status.RETURNED
    s.save()
    log(user, "settle.head", ("Head approved settlement. " if approve else "Returned: ") + comment, advance)
    if approve:
        notify(users_with_role(Role.FINANCE), f"[Close] {advance.reference} settlement approved by head",
               "Match the paper, post in QuickBooks, then close.", advance)


def close_settlement(user, advance, qb_posting_ref):
    require(has_role(user, Role.FINANCE), "Finance closes settlements.")
    s = advance.settlement
    if s.status != Settlement.Status.HEAD_APPROVED:
        raise ValidationError("The head must approve the settlement first.")
    if not qb_posting_ref.strip():
        raise ValidationError("Enter the QuickBooks posting reference (evidence of the manual posting).")
    s.status, s.qb_posting_ref, s.closed_by, s.closed_at = Settlement.Status.CLOSED, qb_posting_ref, user, timezone.now()
    s.save()
    log(user, "settle.close", f"Closed; QuickBooks ref {qb_posting_ref}", advance)


# --------------------------------------------------------------------------- QuickBooks hand-off

QB_COLUMNS = ["Date", "Reference", "Payee", "Account", "Cost centre", "Memo", "Amount", "Method", "Bank ref", "Batch"]


def quickbooks_export(user):
    """Confirmed payments not yet exported → CSV. Each payment is exported exactly once."""
    require(is_finance(user), "Finance only.")
    with transaction.atomic():
        rows = list(Payment.objects.select_for_update().filter(outcome=Payment.Outcome.PAID, qb_export__isnull=True)
                    .select_related("request__line__cost_centre", "request__payee", "batch").order_by("paid_on", "pk"))
        if not rows:
            raise ValidationError("Nothing new to export: every confirmed payment is already in an export.")
        exp = QuickBooksExport.objects.create(created_by=user, row_count=len(rows),
                                              total=sum((p.amount for p in rows), ZERO))
        Payment.objects.filter(pk__in=[p.pk for p in rows]).update(qb_export=exp)
    log(user, "qb.export", f"QuickBooks export {exp.pk}: {exp.row_count} rows, {lkr(exp.total)}")
    return exp


def export_csv(exp):
    out = io.StringIO()
    w = csv.writer(out)
    w.writerow(QB_COLUMNS)
    for p in exp.payments.select_related("request__line__cost_centre", "request__payee", "batch").order_by("paid_on", "pk"):
        r = p.request
        w.writerow([p.paid_on.isoformat(), r.reference, r.payee.name, r.line.account_code or r.line.name,
                    r.line.cost_centre.code, f"{r.get_kind_display()}: {r.purpose}", f"{p.amount:.2f}",
                    r.get_method_display(), p.reference, p.batch_id])
    return out.getvalue()


def bank_upload_csv(batch):
    out = io.StringIO()
    w = csv.writer(out)
    w.writerow(["Payment reference", "Payee", "Bank details", "Amount", "Narration"])
    for p in batch.rows.select_related("request__payee"):
        w.writerow([p.request.reference, p.request.payee.name, p.request.payee.bank_details.replace("\n", " "),
                    f"{p.amount:.2f}", p.request.purpose[:60]])
    return out.getvalue()


# --------------------------------------------------------------------------- reminders

def send_reminders(today=None):
    """Day 7: holder · day 14: holder + head · day 21: Finance Committee. Paused once a complete settlement is in."""
    today = today or date.today()
    days = settings.REMINDER_DAYS
    sent = 0
    for p in Payment.objects.filter(outcome=Payment.Outcome.PAID, request__kind=PaymentRequest.Kind.ADVANCE).select_related(
            "request__payee__user", "request__line__cost_centre__head"):
        adv = p.request
        s = getattr(adv, "settlement", None)
        if s and s.status != Settlement.Status.RETURNED:
            continue
        age = (today - p.paid_on).days
        holder = getattr(adv.payee, "user", None) or adv.requester
        targets = {days[0]: [holder], days[1]: [holder, adv.line.cost_centre.head],
                   days[2]: users_with_role(Role.COMMITTEE)}.get(age)
        if targets:
            notify(targets, f"[Day {age}] {adv.reference} advance not settled",
                   f"{lkr(adv.amount)} paid on {p.paid_on:%d %b} to {adv.payee} is still unsettled.", adv)
            sent += 1
    return sent
