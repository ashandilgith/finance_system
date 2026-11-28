"""Demo church: 5 cost centres, people, budgets for this month and requests in every stage.

    python manage.py seed_demo [--reset]      (all users: password demo1234)
"""
from datetime import date, timedelta
from decimal import Decimal as D

from django.contrib.auth.models import User
from django.core.files.base import ContentFile
from django.core.management.base import BaseCommand
from django.db import transaction

from payments import services as svc
from payments.models import (ApprovalRule, Attachment, AuditLog, BudgetLine, CostCentre, Member, MonthlyBudget,
                             OutboundEmail, Person, Role)

PW = "demo1234"


class Command(BaseCommand):
    def add_arguments(self, parser):
        parser.add_argument("--reset", action="store_true")

    @transaction.atomic
    def handle(self, *a, reset=False, **o):
        from payments import models as m
        if reset:
            for model in (m.OutboundEmail, m.AuditLog, m.QuickBooksExport, m.Settlement, m.Payment, m.PaymentBatch,
                          m.Attachment, m.Decision, m.PaymentRequest, m.ApprovalRule, m.Person, m.MonthlyBudget,
                          m.BudgetLine, m.CostCentre, m.Member):
                model.objects.all().delete()
        if CostCentre.objects.exists():
            self.stdout.write("Demo data exists (use --reset).")
            return
        U = {}
        for username, first, last, roles in [
            ("missions", "Priya", "Fernando", []), ("youth", "Kevin", "Perera", []), ("kids", "Anne", "Silva", []),
            ("admin_head", "Rohan", "Jayasuriya", []), ("worship", "Dilan", "Mendis", []),
            ("ruth", "Ruth", "Samuel", []), ("daniel", "Daniel", "Raj", []),
            ("pastor", "Senior", "Pastor", [Role.PASTOR]), ("treasurer", "Shanthi", "Rajan", [Role.TREASURER]),
            ("committee", "Finance", "Committee", [Role.COMMITTEE]), ("finance", "Nadeesha", "Wijesinghe", [Role.FINANCE]),
            ("accountant", "Suresh", "Kumar", [Role.ACCOUNTANT]), ("ap", "Malini", "Perera", [Role.AP]),
        ]:
            u, created = User.objects.get_or_create(username=username, defaults={
                "first_name": first, "last_name": last, "email": f"{username}@pcag-demo.lk"})
            if created:
                u.set_password(PW)
                u.save()
            Member.objects.update_or_create(user=u, defaults={"roles": [str(r) for r in roles]})
            U[username] = u
        admin, created = User.objects.get_or_create(username="admin", defaults={"is_staff": True, "is_superuser": True})
        if created:
            admin.set_password(PW)
            admin.save()

        period = date.today().strftime("%Y-%m")
        centres = {}
        for code, name, head, reqs, lines in [
            ("MIS", "Missions", "missions", ["ruth"], [("Camps & outreach", 600000), ("Missionary support", 400000)]),
            ("YTH", "Youth Ministry", "youth", ["daniel"], [("Events", 250000), ("Transport", 80000)]),
            ("KID", "Kids Ministry", "kids", [], [("Sunday school materials", 120000)]),
            ("ADM", "Administration & Maintenance", "admin_head", [], [("Utilities", 350000), ("Repairs", 200000)]),
            ("WOR", "Worship", "worship", [], [("Sound & equipment", 150000)]),
        ]:
            c = CostCentre.objects.create(code=code, name=name, head=U[head], head_substitute=U["pastor"],
                                          head_limit=D("50000"))
            c.requesters.set([U[r] for r in reqs])
            centres[code] = c
            for i, (ln, amt) in enumerate(lines):
                line = BudgetLine.objects.create(cost_centre=c, name=ln, account_code=f"6{len(centres)}{i}0 {ln}")
                MonthlyBudget.objects.create(line=line, period=period, approved=D(amt), authorised_by=U["treasurer"])
        ApprovalRule.objects.create(min_amount=D("50000"), roles=["pastor"])
        ApprovalRule.objects.create(min_amount=D("250000"), roles=["pastor", "treasurer"])
        ApprovalRule.objects.create(min_amount=D("500000"), roles=["pastor", "treasurer", "committee"])

        P = {n: Person.objects.create(name=n, **kw) for n, kw in [
            ("Ceylon Electricity Board", {"is_supplier": True, "bank_details": "CEB collection a/c"}),
            ("Hill Country Camp Site", {"is_supplier": True, "bank_details": "BOC 0012345678"}),
            ("Lanka Sound Hire", {"is_supplier": True, "bank_details": "COM 8800112233"}),
            ("Ruth Samuel", {"user": U["ruth"], "advance_limit": D("150000")}),
            ("Daniel Raj", {"user": U["daniel"], "advance_limit": D("100000")}),
        ]}
        L = {l.name: l for l in BudgetLine.objects.all()}

        def bill(req, text):
            Attachment.objects.create(request=req, uploaded_by=req.requester,
                                      file=ContentFile(f"SAMPLE – demo only\n{text}\n".encode(), name="bill.txt"))

        def through(req, *users):
            for u in users:
                svc.decide(u, req, "approve")
            req.refresh_from_db()
            return req

        today = date.today()
        # 1. Arun's example: Missions camp 100,000 – approved, verified, paid
        r = svc.submit_request(U["ruth"], line=L["Camps & outreach"], period=period, kind="supplier",
                               payee=P["Hill Country Camp Site"], amount=D("100000"), purpose="Youth camp site – deposit")
        bill(r, "Invoice HCS-221 100,000")
        through(r, U["missions"], U["pastor"])
        svc.mark_originals(U["finance"], r)
        svc.verify(U["finance"], r, True)
        b = svc.create_batch(U["finance"], today, "transfer", [r])
        svc.sign_batch(U["accountant"], b)
        svc.confirm_payment(U["ap"], b.rows.first(), True, "BOC-TT-55120")
        # 2. Utilities: reserved, paper missing (Pending Documentation)
        r = svc.submit_request(U["admin_head"], line=L["Utilities"], period=period, kind="supplier",
                               payee=P["Ceylon Electricity Board"], amount=D("142350"), purpose="Electricity – main hall")
        bill(r, "CEB bill 142,350")
        through(r, U["pastor"], U["pastor"])  # head is requester → substitute (pastor), then pastor route
        svc.verify(U["finance"], r, False, "Original electricity bill not received")
        # 3. Advance paid to Ruth, settled with cash returned, head approved – awaiting Finance close
        r = svc.submit_request(U["ruth"], line=L["Camps & outreach"], period=period, kind="advance",
                               payee=P["Ruth Samuel"], amount=D("40000"), purpose="Camp food & supplies advance",
                               method="cash")
        through(r, U["missions"])
        svc.mark_originals(U["finance"], r)
        svc.verify(U["finance"], r, True)
        b = svc.create_batch(U["finance"], today, "cash", [r])
        svc.sign_batch(U["accountant"], b)
        svc.confirm_payment(U["ap"], b.rows.first(), True, "PV-0911")
        r.refresh_from_db()
        bill(r, "Receipts 32,000")
        svc.submit_settlement(U["ruth"], r, D("32000"), D("8000"), "CR-1182", "Food 24,000; supplies 8,000")
        svc.head_review_settlement(U["missions"], r, True)
        # 4. Advance to Daniel paid and NOT settled → blocks a second advance
        r = svc.submit_request(U["daniel"], line=L["Events"], period=period, kind="advance", payee=P["Daniel Raj"],
                               amount=D("30000"), purpose="Youth night – snacks advance", method="cash")
        through(r, U["youth"])
        svc.mark_originals(U["finance"], r)
        svc.verify(U["finance"], r, True)
        b = svc.create_batch(U["finance"], today - timedelta(days=8), "cash", [r])
        svc.sign_batch(U["accountant"], b)
        svc.confirm_payment(U["ap"], b.rows.first(), True, "PV-0902", paid_on=today - timedelta(days=8))
        svc.submit_request(U["daniel"], line=L["Transport"], period=period, kind="advance", payee=P["Daniel Raj"],
                           amount=D("25000"), purpose="Bus hire advance – Kandy trip", method="cash")   # → exception
        # 5. Waiting for the head, and an over-budget one waiting for the route
        svc.submit_request(U["daniel"], line=L["Events"], period=period, kind="supplier", payee=P["Lanka Sound Hire"],
                           amount=D("45000"), purpose="Sound hire – youth night", requested_date=today + timedelta(days=5))
        svc.submit_request(U["worship"], line=L["Sound & equipment"], period=period, kind="supplier",
                           payee=P["Lanka Sound Hire"], amount=D("185000"), purpose="New wireless mic set")
        # 6. Ready for the Friday run
        r = svc.submit_request(U["ruth"], line=L["Missionary support"], period=period, kind="supplier",
                               payee=P["Hill Country Camp Site"], amount=D("35000"), purpose="Retreat venue balance")
        through(r, U["missions"])
        svc.mark_originals(U["finance"], r)
        svc.verify(U["finance"], r, True)
        svc.send_reminders(today)
        self.stdout.write(self.style.SUCCESS(f"Demo loaded. {OutboundEmail.objects.count()} simulated emails. "
                                             "Password for every user: demo1234"))
