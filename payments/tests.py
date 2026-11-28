"""Tests named after the pilot acceptance scenarios in Arun's brief, plus the money rules."""
from datetime import date, timedelta
from decimal import Decimal as D

from django.contrib.auth.models import User
from django.core.exceptions import PermissionDenied, ValidationError
from django.core.files.base import ContentFile
from django.core.management import call_command
from django.test import TestCase

from . import services as svc
from .models import (ApprovalRule, Attachment, BudgetLine, CostCentre, Member, MonthlyBudget, OutboundEmail, Payment,
                     PaymentRequest, Person, Role)

S = PaymentRequest.Status
PERIOD = date.today().strftime("%Y-%m")


def user(name, roles=()):
    u = User.objects.create_user(name, password="pw", email=f"{name}@x.lk")
    Member.objects.create(user=u, roles=list(roles))
    return u


class Base(TestCase):
    def setUp(self):
        self.head = user("head")
        self.req_user = user("ruth")
        self.pastor = user("pastor", [Role.PASTOR])
        self.treasurer = user("treasurer", [Role.TREASURER])
        self.fin = user("fin", [Role.FINANCE])
        self.acct = user("acct", [Role.ACCOUNTANT])
        self.ap = user("ap", [Role.AP])
        self.committee = user("committee", [Role.COMMITTEE])
        self.mis = CostCentre.objects.create(code="MIS", name="Missions", head=self.head, head_substitute=self.pastor)
        self.mis.requesters.add(self.req_user)
        self.adm_head = user("admhead")
        self.adm = CostCentre.objects.create(code="ADM", name="Admin", head=self.adm_head)
        self.adm.requesters.add(self.req_user)
        self.line = BudgetLine.objects.create(cost_centre=self.mis, name="Camps")
        self.adm_line = BudgetLine.objects.create(cost_centre=self.adm, name="Petty cash")
        MonthlyBudget.objects.create(line=self.line, period=PERIOD, approved=D("100000"))
        MonthlyBudget.objects.create(line=self.adm_line, period=PERIOD, approved=D("100000"))
        ApprovalRule.objects.create(min_amount=D("50000"), roles=["pastor"])
        self.supplier = Person.objects.create(name="Camp Site", is_supplier=True)
        self.ruth = Person.objects.create(name="Ruth", user=self.req_user, advance_limit=D("50000"))

    def submit(self, amount, kind="supplier", payee=None, line=None, **kw):
        return svc.submit_request(self.req_user, line=line or self.line, period=PERIOD, kind=kind,
                                  payee=payee or self.supplier, amount=D(amount), purpose="x", **kw)

    def approve_all(self, r):
        while True:
            r.refresh_from_db()
            if r.status != S.WITH_APPROVER:
                return r
            role = r.route[0]
            u = {"head": r.line.cost_centre.head, "pastor": self.pastor, "treasurer": self.treasurer,
                 "committee": self.committee}[role]
            svc.decide(u, r, "approve")

    def pay(self, r, paid=True):
        r.refresh_from_db()
        if not r.originals_received:
            svc.mark_originals(self.fin, r)
        svc.verify(self.fin, r, True)
        b = svc.create_batch(self.fin, date.today(), r.method, [r])
        svc.sign_batch(self.acct, b)
        svc.confirm_payment(self.ap, b.rows.get(), paid, "TT-1")
        r.refresh_from_db()
        return r


class MoneyRules(Base):
    def test_arun_example_available_and_reservation(self):
        # Brief: 100,000 line, 40,000 paid, 20,000 reserved → 40,000 available; a 15,000 approval → 25,000;
        # paying it keeps availability at 25,000.
        self.pay(self.approve_all(self.submit("40000")))
        self.approve_all(self.submit("20000"))
        self.assertEqual(svc.position(self.line, PERIOD).available, D("40000"))
        r = self.approve_all(self.submit("15000"))
        self.assertEqual(r.status, S.RESERVED)
        self.assertEqual(svc.position(self.line, PERIOD).available, D("25000"))
        self.pay(r)
        p = svc.position(self.line, PERIOD)
        self.assertEqual((p.paid, p.reserved, p.available), (D("55000"), D("20000"), D("25000")))

    def test_not_reserved_during_approval_but_projected(self):
        self.submit("30000")
        p = svc.position(self.line, PERIOD)
        self.assertEqual((p.reserved, p.in_approval, p.projected), (D("0"), D("30000"), D("70000")))

    def test_reference_format(self):
        r = self.submit("1000")
        self.assertEqual(r.reference, f"MIS-{PERIOD.replace('-', '')}-001")
        self.assertEqual(self.submit("1000").reference[-3:], "002")


class AcceptanceScenarios(Base):
    def test_1_normal_request(self):
        r = self.submit("20000")
        self.assertEqual(r.route, ["head"])
        with self.assertRaises(PermissionDenied):
            svc.decide(self.pastor, r, "approve")       # reaches its own head, nobody else
        r = self.pay(self.approve_all(r))
        self.assertEqual(r.status, S.PAID)
        self.assertEqual(Payment.objects.get(request=r).outcome, "paid")

    def test_2_over_authority_and_over_budget(self):
        r = self.submit("60000")
        self.assertEqual(r.route, ["head", "pastor"])    # above the head's remit
        r2 = self.submit("70000")                        # projected over budget (60k already in approval)
        self.assertIn("treasurer", r2.route)
        self.assertGreater(r2.over_budget, 0)
        r3 = self.submit("200000")
        self.assertIn("treasurer", r3.route)             # over budget within any limit → Treasurer

    def test_3_concurrent_final_approvals_cannot_overspend(self):
        self.approve_all(self.submit("40000"))
        d = self.submit("10000")                        # fits when submitted
        self.assertEqual(d.route, ["head"])
        self.approve_all(self.submit("40000"))
        self.approve_all(self.submit("15000"))          # only 5,000 left now
        svc.decide(self.head, d, "approve")             # final recheck inside the locked transaction
        d.refresh_from_db()
        self.assertEqual(d.status, S.WITH_APPROVER)
        self.assertEqual(d.route, ["treasurer"])
        self.assertIn("over budget", d.exception_reason)
        self.assertEqual(svc.position(self.line, PERIOD).available, D("5000"))

    def test_4_missing_paper_and_bank_failure(self):
        r = self.approve_all(self.submit("10000"))
        with self.assertRaises(ValidationError):
            svc.verify(self.fin, r, True)              # originals not matched yet
        svc.verify(self.fin, r, False, "Original bill missing")
        r.refresh_from_db()
        self.assertEqual(r.status, S.PENDING_DOCS)
        self.assertTrue(OutboundEmail.objects.filter(subject__contains="documents missing").exists())
        ok = self.approve_all(self.submit("5000"))
        for x in (r, ok):
            x.refresh_from_db()
            svc.mark_originals(self.fin, x)
            svc.verify(self.fin, x, True)
        b = svc.create_batch(self.fin, date.today(), "transfer", [r, ok])
        svc.sign_batch(self.acct, b)
        rows = {p.request_id: p for p in b.rows.all()}
        svc.confirm_payment(self.ap, rows[ok.pk], True, "TT-9")
        svc.confirm_payment(self.ap, rows[r.pk], False)
        r.refresh_from_db()
        ok.refresh_from_db()
        self.assertEqual((ok.status, r.status), (S.PAID, S.FAILED))
        self.assertEqual(svc.position(self.line, PERIOD).reserved, D("10000"))   # failed stays reserved
        with self.assertRaises(ValidationError):
            svc.confirm_payment(self.ap, rows[ok.pk], True, "TT-9")              # paid only once

    def test_5_advance_across_centres_blocked(self):
        adv = self.pay(self.approve_all(self.submit("20000", kind="advance", payee=self.ruth, line=self.adm_line,
                                                    method="cash")))
        self.assertEqual(adv.status, S.PAID)
        r = self.submit("10000", kind="advance", payee=self.ruth, method="cash")      # Missions, different centre
        self.assertIn(adv.reference, r.exception_reason)
        self.assertEqual(r.route[-1], "treasurer")
        svc.decide(self.head, r, "approve")
        r.refresh_from_db()
        self.assertEqual(r.route, ["treasurer"])
        svc.decide(self.treasurer, r, "approve")                                     # the exception
        r.refresh_from_db()
        self.assertEqual(r.status, S.RESERVED)

    def test_6_settle_less_equal_more(self):
        adv = self.pay(self.approve_all(self.submit("10000", kind="advance", payee=self.ruth, method="cash")))
        Attachment.objects.create(request=adv, uploaded_by=self.req_user, file=ContentFile(b"r", name="r.txt"))
        with self.assertRaises(ValidationError):
            svc.submit_settlement(self.req_user, adv, D("8000"), D("1000"), "CR1")    # must return 2,000
        with self.assertRaises(ValidationError):
            svc.submit_settlement(self.req_user, adv, D("8000"), D("2000"), "")       # needs the slip
        svc.submit_settlement(self.req_user, adv, D("8000"), D("2000"), "CR-1")
        svc.head_review_settlement(self.head, adv, True)
        with self.assertRaises(ValidationError):
            svc.close_settlement(self.fin, adv, "")
        svc.close_settlement(self.fin, adv, "QB-JE-77")
        self.assertEqual(svc.position(self.line, PERIOD).paid, D("8000"))            # return restores the line
        self.assertEqual(svc.open_advances(self.ruth), [])

        adv2 = self.pay(self.approve_all(self.submit("10000", kind="advance", payee=self.ruth, method="cash")))
        Attachment.objects.create(request=adv2, uploaded_by=self.req_user, file=ContentFile(b"r", name="r.txt"))
        s = svc.submit_settlement(self.req_user, adv2, D("12000"), D("0"))
        self.assertEqual(s.excess, D("2000"))
        claim = self.submit("2000", kind="reimburse", payee=self.ruth, linked_advance=adv2)
        self.assertEqual(claim.linked_advance, adv2)
        with self.assertRaises(ValidationError):
            self.submit("2000", kind="reimburse", payee=self.ruth, linked_advance=adv2)   # already claimed

    def test_7_reminder_ownership(self):
        adv = self.pay(self.approve_all(self.submit("10000", kind="advance", payee=self.ruth, method="cash")))
        paid_on = Payment.objects.get(request=adv).paid_on
        OutboundEmail.objects.all().delete()
        for day, who in ((7, {"ruth"}), (14, {"ruth", "head"}), (21, {"committee"})):
            svc.send_reminders(paid_on + timedelta(days=day))
            e = OutboundEmail.objects.latest("pk")
            self.assertEqual({u.username for u in e.recipients.all()}, who)
        Attachment.objects.create(request=adv, uploaded_by=self.req_user, file=ContentFile(b"r", name="r.txt"))
        svc.submit_settlement(self.req_user, adv, D("10000"), D("0"))
        self.assertEqual(svc.send_reminders(paid_on + timedelta(days=14)), 0)        # paused once submitted

    def test_8_quickbooks_rows_exported_once(self):
        self.pay(self.approve_all(self.submit("10000")))
        exp = svc.quickbooks_export(self.fin)
        self.assertEqual(exp.row_count, 1)
        self.assertIn("MIS-", svc.export_csv(exp))
        with self.assertRaises(ValidationError):
            svc.quickbooks_export(self.fin)


class Controls(Base):
    def test_requester_cannot_approve_own(self):
        self.mis.requesters.add(self.head)
        r = svc.submit_request(self.head, line=self.line, period=PERIOD, kind="supplier", payee=self.supplier,
                               amount=D("1000"), purpose="x")
        with self.assertRaises(PermissionDenied):
            svc.decide(self.head, r, "approve")
        svc.decide(self.pastor, r, "approve")          # independent substitute
        r.refresh_from_db()
        self.assertEqual(r.status, S.RESERVED)

    def test_preparer_cannot_sign_batch(self):
        both = user("both", [Role.FINANCE, Role.ACCOUNTANT])
        r = self.approve_all(self.submit("1000"))
        svc.mark_originals(both, r)
        svc.verify(both, r, True)
        b = svc.create_batch(both, date.today(), "transfer", [r])
        with self.assertRaises(PermissionDenied):
            svc.sign_batch(both, b)

    def test_only_named_requesters(self):
        with self.assertRaises(PermissionDenied):
            svc.submit_request(self.pastor, line=self.line, period=PERIOD, kind="supplier", payee=self.supplier,
                               amount=D("1"), purpose="x")

    def test_no_budget_loaded(self):
        with self.assertRaises(ValidationError):
            svc.submit_request(self.req_user, line=self.line, period="2099-01", kind="supplier",
                               payee=self.supplier, amount=D("1"), purpose="x")


class Pages(TestCase):
    @classmethod
    def setUpTestData(cls):
        call_command("seed_demo", verbosity=0)

    def test_pages_for_each_role(self):
        r = PaymentRequest.objects.first()
        for name in ("ruth", "missions", "pastor", "treasurer", "finance", "accountant", "ap"):
            self.client.login(username=name, password="demo1234")
            for url in ("/", "/new/", "/requests/", "/approvals/", "/inbox/"):
                self.assertEqual(self.client.get(url).status_code, 200, f"{name} {url}")
        self.client.login(username="finance", password="demo1234")
        for url in ("/finance/", "/budgets/", f"/r/{r.pk}/", f"/r/{r.pk}/voucher/"):
            self.assertEqual(self.client.get(url).status_code, 200, url)

    def test_submit_via_form(self):
        self.client.login(username="ruth", password="demo1234")
        line = BudgetLine.objects.get(name="Camps & outreach")
        resp = self.client.post("/new/", {"line": line.pk, "period": PERIOD, "kind": "supplier",
                                          "payee": Person.objects.get(name="Hill Country Camp Site").pk,
                                          "amount": "12,500", "purpose": "Tents", "method": "transfer"})
        self.assertEqual(resp.status_code, 302)
        self.assertTrue(PaymentRequest.objects.filter(purpose="Tents", status=S.WITH_APPROVER).exists())
