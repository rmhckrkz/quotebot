# QuoteBot core engine (Phase 1)

This is the engine behind SAT Microsystems' Teams procurement bot. It does four things:

- reads a vendor quote
- checks it against the client request
- applies the margin rules
- builds the draft estimate lines for Zoho

The Teams bot, mailbox and Zoho connection will be added on top of it.

## What's included
| Module | What it does |
|---|---|
| `quotebot/parsers/cisco_ccw_xlsx.py` | Reads Cisco CCW renewal exports (Westcon etc.). Groups instance rows into lines by end customer, SKU, dates and price. |
| `quotebot/parsers/exclusive_pdf.py` | Reads Exclusive Networks (Fortinet) PDF quotes: COTERM lines, the serial schedule per contract, validity and terms. |
| `quotebot/parsers/html_table.py` | Reads quote tables sent in an email body (Logicom-style). Finds columns by their header names and never takes "End Customer" price columns as cost. |
| `quotebot/matcher.py` | Gives each line a result: MATCH / MATCH_BY_DESCRIPTION / QTY_MISMATCH / MISSING / EXTRA / INCLUDED. Also checks the quote as a whole: expiry, totals, VAT, currency, end customer, conditions, revision, coverage dates. |
| `quotebot/pricing.py` | Margin rules (default, by brand, by vendor, per-line override), markup vs margin, rounding, VAT 15% |
| `quotebot/report.py` | Builds the Excel check report (Summary / Check / Estimate). Margin cells can be edited and prices are formulas. |

Quotes in formats that no fixed reader handles will go to the AI extractor (Claude API) in the service layer. It returns the same `Quote` model.

## Run
```
pip install -r requirements.txt
python -m pytest -q
python -m quotebot.cli --request samples/requests/alothaim_cisco_renewal.yaml \
  --quote samples/quotes/westcon_cisco_492051647_alothaim.xlsx \
  --margin 15 --mode markup --today 2026-12-13 --out out/check.xlsx
```
`pdftotext` (poppler-utils) is needed for PDF quotes.

## About the samples
- `samples/quotes`: the three real vendor quotes. The Logicom one is an HTML file copied by hand from the email screenshot.
- `samples/requests`: **assumed test requests** built from the quotes. Replace them with the real client requests.

# Teams bot (Phase 2)

| Module | What it does |
|---|---|
| `quotebot/bot/app.py` | Web server built on the Microsoft 365 Agents SDK. `/api/messages` takes Teams messages, `/files/<token>/<name>` serves reports, `/health` is a status check. Each turn runs in the background, so Teams never times out. |
| `quotebot/bot/handlers.py` | The RFQ workflow: one thread per RFQ, request card → confirm → vendor quote → check card (decisions) → margin card (approver only) → Zoho draft. Commands: `status`, `pending`, `margin rules`, `help`. |
| `quotebot/bot/cards.py` | The Adaptive Cards |
| `quotebot/bot/store.py` | Database: RFQs, files (stored in the DB), vendor quotes, settings, audit log. SQLite locally, PostgreSQL in Azure. |
| `quotebot/ai_extract.py` | Claude reader for client requests in any format, and for quotes that have no fixed reader |
| `quotebot/zoho.py` | Zoho Books / Invoice. Creates the estimate as a draft only. |
| `deploy/azure-deploy.sh` | One-command deployment from Azure Cloud Shell |
| `teams_app/` | Teams app manifest and icons |

## Settings (environment variables)
- Bot: `CONNECTIONS__SERVICE_CONNECTION__SETTINGS__CLIENTID`, `...__TENANTID`, `...__CLIENTSECRET`
- `DATABASE_URL`, `PUBLIC_BASE_URL`, `APPROVERS` (Entra object IDs or display names, comma-separated)
- AI: `ANTHROPIC_API_KEY`, `ANTHROPIC_MODEL`
- Zoho: `ZOHO_PRODUCT` (books|invoice), `ZOHO_DC` (com|sa|eu…), `ZOHO_CLIENT_ID`, `ZOHO_CLIENT_SECRET`, `ZOHO_REFRESH_TOKEN`, `ZOHO_ORG_ID`, `ZOHO_TAX_ID`

## Deploy
In Azure Cloud Shell (Bash): upload the zip, then:
```
unzip quotebot-bot.zip && cd quotebot
LOC=uaenorth APPROVERS="<object id>,<name>" bash deploy/azure-appservice.sh
```
`deploy/azure-appservice.sh` runs the app on App Service and works on free trial subscriptions.
`deploy/azure-deploy.sh` (Container Apps) needs ACR Tasks, which trial subscriptions block.
```
```

## Deploy on Render (pilot)
1. Put this folder in a private GitHub repository (`render.yaml` must be at the repository root).
2. Render Dashboard → **New → Blueprint** → pick the repository. Render reads `render.yaml` and creates the web service (Starter, always on) and the Postgres database.
3. When asked, paste the bot's client secret into `CONNECTIONS__SERVICE_CONNECTION__SETTINGS__CLIENTSECRET`. `ANTHROPIC_API_KEY` can stay empty.
4. Azure Bot → Configuration → Messaging endpoint: `https://<your-service>.onrender.com/api/messages`.

## Margin approval
- Each deal's margin card starts from the rules and can be changed for the whole deal or per line (up to 40 lines on the card).
- **Procurement** (`team procurement add <Teams name or Entra object id>`) can approve when every line is at or above its rule %.
- **Managers** (`APPROVERS` setting or `team manager add ...`) can approve any margin, including below the rule.
- `team` shows both lists. Only managers can change them or the margin rules.
