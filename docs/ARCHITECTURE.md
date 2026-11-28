# Architecture (summary)

The full design, options and costs are in the PCAG design document and the proposal sent to Arun.

- **Shape:** a Django monolith with server-rendered pages and one PostgreSQL database. Business rules live in `payments/services.py`; views are thin.
- **Consistency over availability:** one primary database, no replicas to disagree. Reserving funds and recording eligibility is one transaction that locks the budget-line row and the person row.
- **AI is advisory:** `payments/ai.py` reads bill photos through the OpenAI-compatible API (Gemini in the cloud, llama.cpp locally). It never decides an approval, an amount or eligibility.
- **Hosting:** Google Cloud (Cloud Run, Cloud SQL, Cloud Storage, Vertex AI) to start; `DEPLOYMENT=local` moves everything to a church server.
- **QuickBooks** stays the system of record: a weekly file of confirmed payments, each exported once. Settlements are posted by hand.
