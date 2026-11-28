from datetime import date
from decimal import Decimal, InvalidOperation

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied, ValidationError
from django.db.models import Q
from django.http import HttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.views.decorators.http import require_POST

from . import ai
from . import services as svc
from .models import (Attachment, BudgetLine, CostCentre, Payment, PaymentBatch, PaymentRequest, Person,
                     QuickBooksExport, Role, Settlement)

S = PaymentRequest.Status


def _period():
    return date.today().strftime("%Y-%m")


def _dec(v):
    try:
        return Decimal(str(v).replace(",", "").strip())
    except (InvalidOperation, TypeError):
        raise ValidationError(f"Not an amount: {v!r}")


def _errors(request, exc):
    msgs = exc.messages if isinstance(exc, ValidationError) else [str(exc) or "Not allowed."]
    for m in msgs:
        messages.error(request, m)


def _visible(user):
    qs = PaymentRequest.objects.select_related("line__cost_centre", "payee", "requester")
    if svc.sees_everything(user):
        return qs
    return qs.filter(Q(requester=user) | Q(line__cost_centre__head=user) | Q(line__cost_centre__head_substitute=user)
                     | Q(payee__user=user))


def _my_centres(user):
    if svc.sees_everything(user):
        return CostCentre.objects.all()
    return CostCentre.objects.filter(Q(head=user) | Q(requesters=user) | Q(head_substitute=user)).distinct()


@login_required
def home(request):
    period = request.GET.get("period") or _period()
    centres = [(c, [(l, svc.position(l, period)) for l in c.lines.all()]) for c in _my_centres(request.user)]
    return render(request, "payments/home.html", {
        "period": period, "centres": centres,
        "mine": _visible(request.user).filter(requester=request.user)[:10],
        "advances": [r for r in svc.open_advances(request.user.person)] if hasattr(request.user, "person") else [],
    })


@login_required
def request_new(request):
    lines = BudgetLine.objects.filter(cost_centre__in=_my_centres(request.user)).select_related("cost_centre")
    advances = PaymentRequest.objects.filter(kind="advance", requester=request.user, settlement__isnull=False)
    if request.method == "POST":
        P = request.POST
        try:
            line = get_object_or_404(lines, pk=P.get("line"))
            name = (P.get("new_payee") or "").strip()
            payee = Person.objects.get_or_create(name=name)[0] if name else get_object_or_404(Person, pk=P.get("payee"))
            linked = PaymentRequest.objects.filter(pk=P.get("linked_advance")).first() if P.get("linked_advance") else None
            req = svc.submit_request(
                request.user, line=line, period=P.get("period") or _period(), kind=P.get("kind"), payee=payee,
                amount=_dec(P.get("amount")), purpose=P.get("purpose", "").strip(), method=P.get("method", "transfer"),
                requested_date=P.get("requested_date") or None, linked_advance=linked)
            for f in request.FILES.getlist("files"):
                att = Attachment.objects.create(request=req, file=f, uploaded_by=request.user)
                if ai.enabled() and (f.content_type or "").startswith("image/"):
                    f.seek(0)
                    att.ai_data = ai.read_bill(f.read(), f.content_type)
                    att.save(update_fields=["ai_data"])
            messages.success(request, f"{req.reference} submitted – next: {req.route[0] if req.route else 'Finance'}.")
            return redirect(req)
        except (ValidationError, PermissionDenied) as e:
            _errors(request, e)
    return render(request, "payments/request_form.html", {
        "lines": lines, "people": Person.objects.all(), "period": _period(), "kinds": PaymentRequest.Kind.choices,
        "methods": PaymentRequest.Method.choices, "advances": advances, "ai": ai.enabled()})


@login_required
def request_detail(request, pk):
    req = get_object_or_404(_visible(request.user), pk=pk)
    u = request.user
    s = getattr(req, "settlement", None)
    ctx = {
        "req": req, "pos": svc.position(req.line, req.period), "settlement": s,
        "can_decide": req.status == S.WITH_APPROVER and svc.can_act(u, req),
        "is_requester": u.pk == req.requester_id, "finance": svc.has_role(u, Role.FINANCE),
        "is_head": svc.has_role(u, Role.HEAD, req.line.cost_centre),
        "open_advances": [a for a in svc.open_advances(req.payee, exclude_pk=req.pk)] if req.kind == "advance" else [],
        "payments": req.payments.select_related("batch"),
        "excess_claims": req.excess_claims.all(),
    }
    return render(request, "payments/request_detail.html", ctx)


@login_required
@require_POST
def request_action(request, pk, action):
    req = get_object_or_404(_visible(request.user), pk=pk)
    u, P = request.user, request.POST
    try:
        if action in ("approve", "clarify", "reject"):
            svc.decide(u, req, action, P.get("comment", ""))
        elif action == "respond":
            svc.respond(u, req, P.get("response", ""), _dec(P["new_amount"]) if P.get("new_amount") else None)
        elif action == "cancel":
            svc.cancel(u, req, P.get("reason", ""))
        elif action == "originals":
            svc.mark_originals(u, req)
        elif action == "ready":
            svc.verify(u, req, True)
        elif action == "pending_docs":
            svc.verify(u, req, False, P.get("note", ""))
        elif action == "requeue":
            svc.requeue_failed(u, req)
        elif action == "upload":
            svc.require(u.pk == req.requester_id or svc.is_finance(u) or getattr(req.payee.user, "pk", 0) == u.pk)
            for f in request.FILES.getlist("files"):
                Attachment.objects.create(request=req, file=f, uploaded_by=u, note=P.get("note", ""))
        elif action == "settle":
            svc.submit_settlement(u, req, _dec(P.get("spent")), _dec(P.get("cash_returned") or 0),
                                  P.get("return_reference", ""), P.get("notes", ""))
        elif action in ("settle_ok", "settle_back"):
            svc.head_review_settlement(u, req, action == "settle_ok", P.get("comment", ""))
        elif action == "settle_close":
            svc.close_settlement(u, req, P.get("qb_ref", ""))
        else:
            raise ValidationError("Unknown action.")
        messages.success(request, "Done.")
    except (ValidationError, PermissionDenied) as e:
        _errors(request, e)
    return redirect(P.get("next") or req.get_absolute_url())


@login_required
def approvals(request):
    items = [r for r in PaymentRequest.objects.filter(status=S.WITH_APPROVER)
             .select_related("line__cost_centre", "payee__user", "requester") if svc.can_act(request.user, r)]
    return render(request, "payments/approvals.html",
                  {"items": [(r, svc.position(r.line, r.period)) for r in items]})


@login_required
def finance(request):
    svc.require(svc.is_finance(request.user), "Finance only.")
    qs = PaymentRequest.objects.select_related("line__cost_centre", "payee")
    return render(request, "payments/finance.html", {
        "to_verify": qs.filter(status__in=[S.RESERVED, S.PENDING_DOCS]).order_by("requested_date", "created_at"),
        "ready": qs.filter(status=S.READY).order_by("method", "requested_date"),
        "failed": qs.filter(status=S.FAILED),
        "batches": PaymentBatch.objects.all()[:15],
        "settlements": Settlement.objects.exclude(status=Settlement.Status.CLOSED).select_related("advance__payee"),
        "exports": QuickBooksExport.objects.order_by("-pk")[:10],
        "unexported": Payment.objects.filter(outcome="paid", qb_export__isnull=True).count(),
        "methods": PaymentRequest.Method.choices, "today": date.today(),
    })


@login_required
@require_POST
def batch_create(request):
    try:
        ids = request.POST.getlist("ids")
        b = svc.create_batch(request.user, request.POST.get("run_date") or date.today(), request.POST.get("method"),
                             list(PaymentRequest.objects.filter(pk__in=ids)))
        return redirect("batch_detail", pk=b.pk)
    except (ValidationError, PermissionDenied) as e:
        _errors(request, e)
    return redirect("finance")


@login_required
def batch_detail(request, pk):
    svc.require(svc.is_finance(request.user), "Finance only.")
    b = get_object_or_404(PaymentBatch, pk=pk)
    if request.method == "POST":
        try:
            if request.POST.get("action") == "sign":
                svc.sign_batch(request.user, b)
            else:
                p = get_object_or_404(b.rows, pk=request.POST.get("payment"))
                svc.confirm_payment(request.user, p, request.POST.get("action") == "paid", request.POST.get("reference", ""))
            messages.success(request, "Done.")
        except (ValidationError, PermissionDenied) as e:
            _errors(request, e)
        return redirect("batch_detail", pk=pk)
    return render(request, "payments/batch.html", {"b": b, "rows": b.rows.select_related("request__payee")})


@login_required
def batch_bank_csv(request, pk):
    svc.require(svc.is_finance(request.user), "Finance only.")
    b = get_object_or_404(PaymentBatch, pk=pk)
    resp = HttpResponse(svc.bank_upload_csv(b), content_type="text/csv")
    resp["Content-Disposition"] = f'attachment; filename="bank-upload-batch-{b.pk}.csv"'
    return resp


@login_required
@require_POST
def qb_export(request):
    try:
        exp = svc.quickbooks_export(request.user)
        messages.success(request, f"Export {exp.pk} created with {exp.row_count} rows.")
    except (ValidationError, PermissionDenied) as e:
        _errors(request, e)
    return redirect("finance")


@login_required
def qb_download(request, pk):
    svc.require(svc.is_finance(request.user), "Finance only.")
    exp = get_object_or_404(QuickBooksExport, pk=pk)
    resp = HttpResponse(svc.export_csv(exp), content_type="text/csv")
    resp["Content-Disposition"] = f'attachment; filename="quickbooks-export-{exp.pk}.csv"'
    return resp


@login_required
def voucher(request, pk):
    req = get_object_or_404(_visible(request.user), pk=pk)
    return render(request, "payments/voucher.html", {"req": req, "decisions": req.decisions.select_related("by")})


@login_required
def budgets(request):
    svc.require(svc.sees_everything(request.user), "Finance, Treasurer and committee only.")
    period = request.GET.get("period") or _period()
    rows = [(l, svc.position(l, period)) for l in BudgetLine.objects.select_related("cost_centre")]
    return render(request, "payments/budgets.html", {"rows": rows, "period": period})


@login_required
def inbox(request):
    return render(request, "payments/inbox.html", {"emails": request.user.inbox.all()[:100]})


@login_required
def requests_list(request):
    return render(request, "payments/requests.html", {"reqs": _visible(request.user)[:300]})
