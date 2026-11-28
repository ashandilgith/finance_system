# PCAG Payments and Advances

Payment and advance control for People's Church AG, Colombo: about 25 cost centres, 400–500 payments a month.
It follows Arun's *Payment and Advance Workflow* brief. **One reference** (e.g. `MIS-202611-004`) carries each
payment through seven stages:

**Budget → Request → Approve → Verify → Pay → Settle → Reconcile**

This is the **first working version**, built while the architecture is being approved. It runs on SQLite with
simulated email, so it can be demonstrated for free. The same code runs on Google Cloud, or on the church's own
server, by changing settings only.

## Try it

```bash
python -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
python manage.py migrate && python manage.py seed_demo
python manage.py runserver
```

Every demo user's password is `demo1234`:

| User | Role | Try |
|---|---|---|
| `ruth`, `daniel` | Requesters (Missions, Youth) | **+ Request** with photos; Ruth settles an advance |
| `missions`, `youth`, `kids`, `admin_head`, `worship` | Cost-centre heads | **Approvals**; live paid / reserved / available per line on **Home** |
| `pastor` | Senior pastor; also the substitute when a head is the requester | Above-limit approvals |
| `treasurer` | Treasurer | Over-budget items and advance exceptions |
| `finance` | Finance | **Finance**: verify paper against digital, Pending Documentation, create Tue/Fri batches, close settlements, QuickBooks export |
| `accountant` | Accountant | Signs batches off (the preparer cannot) |
| `ap` | Accounts Payable | Confirms each payment as paid or failed |
| `admin` | Django admin at `/admin/` | Cost centres, budgets, approval rules, people |

Run the tests with `python manage.py test payments` (17 tests). They include the brief's eight pilot acceptance scenarios.

## What works in this version

- **Budgets:** monthly budgets per budget line, with *available = approved − paid − reserved*. Every approver also sees a *projected* figure that includes everything still in approval.
- **Requests:** a unique reference is issued at submission. The form takes photos, and only a centre's named requesters can submit.
- **Approval routing:** the head reviews first. Above the head's limit, the Treasurer's preset route follows (Pastor → Treasurer → Finance Committee by amount band). Over-budget requests always go to the Treasurer. A substitute approves when the head is the requester, and nobody approves their own request.
- **Advance checks:** a person's advances are checked across every cost centre. An unsettled advance, or one over the personal limit, needs a Treasurer exception.
- **Reservation:** at the final approval, the budget is rechecked and the money reserved in one locked transaction (`select_for_update` on the budget-line and person rows). Two approvals can't spend the same balance.
- **Finance verification:** paper originals are matched against the reference. Missing documents put the request into *Pending Documentation*, with notices to the requester and head.
- **Payment batches:** Tuesday/Friday batches are signed off by the accountant, and a bank upload CSV is produced. Accounts Payable confirms each row; a failed row stays reserved, and *reserved → paid* happens only once.
- **Settlements:** a settlement must return cash with a slip number, or an excess is claimed through a separate linked reimbursement that can't be claimed twice. The head approves, then Finance closes it with the QuickBooks posting reference.
- **Reminders:** advance reminders on day 7 (holder), day 14 (holder and head) and day 21 (Finance Committee), paused once a settlement is submitted.
- **QuickBooks export:** a weekly CSV of confirmed payments, each exported exactly once.
- **Printable voucher:** shows the reference and the approval trail.
- **Audit log:** append-only, read-only in the admin. Each decision stores the balances the approver saw.

## Not yet built

- Weekly QuickBooks trial-balance import and reconciliation (stage 7)
- The Treasurer, Finance and Committee dashboards beyond the budget table
- Real email through Outlook or Gmail (currently simulated in the in-app Inbox)
- A QR code on the voucher
- The day-2 Finance list and the Friday Treasurer report
- AI bill reading is wired in but switched off until a key is set
- Approver delegation has a data model but no screen
- Deployment to Google Cloud

## Settings switch: cloud or church server

`DEPLOYMENT=cloud` (the default) or `DEPLOYMENT=local` selects matching defaults (see `config/settings.py`):

| | cloud | local |
|---|---|---|
| Database | `DATABASE_URL` → Cloud SQL PostgreSQL | PostgreSQL on localhost (`USE_POSTGRES=1`) |
| Files | `MEDIA_ROOT` (Cloud Storage mount) | `/srv/pcag/media` |
| AI | Gemini through its OpenAI-compatible API | llama.cpp `llama-server` on port 8080 |

With no `DATABASE_URL`, SQLite is used, as in the free demo.

## Deploy to Google Cloud (planned)

Build the container with Cloud Build, run it on Cloud Run (Mumbai, `asia-south1`, one minimum instance) and
connect Cloud SQL for PostgreSQL. Bills go in Cloud Storage, mounted at `MEDIA_ROOT`; secrets go in Secret
Manager; Cloud Scheduler calls `send_reminders` daily. See `docs/ARCHITECTURE.md`.
