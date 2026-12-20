#!/usr/bin/env bash
# Connects QuoteBot to Zoho Books / Zoho Invoice, and optionally Zoho CRM (Deal + Quote per RFQ).
# Scopes for Generate Code (one line):
# ZohoBooks.estimates.CREATE,ZohoBooks.estimates.READ,ZohoBooks.contacts.READ,ZohoBooks.contacts.CREATE,ZohoBooks.settings.READ,ZohoCRM.modules.accounts.READ,ZohoCRM.modules.deals.CREATE,ZohoCRM.modules.deals.READ,ZohoCRM.modules.products.CREATE,ZohoCRM.modules.products.READ,ZohoCRM.modules.quotes.CREATE,ZohoCRM.modules.quotes.READ,ZohoCRM.settings.fields.READ,ZohoCRM.org.READ
# Run in Azure Cloud Shell from ~/quotebot:
#   bash deploy/connect-zoho.sh
# Secrets are typed here (hidden) and go straight into the web app settings; nothing is stored in files.
set -euo pipefail

RG="${RG:-rg-quotebot}"
# Cloud Shell can default to a disabled subscription (e.g. an expired trial); use the enabled one that has the bot.
if [ "$(az account show --query state -o tsv 2>/dev/null)" != "Enabled" ] || [ -n "${SUBSCRIPTION:-}" ]; then
  SUB="${SUBSCRIPTION:-}"
  if [ -z "$SUB" ]; then
    for s in $(az account list --query "[?state=='Enabled'].id" -o tsv); do
      if [ "$(az group exists -n "${RG:-rg-quotebot}" --subscription "$s")" = "true" ]; then SUB="$s"; break; fi
    done
    [ -n "$SUB" ] || SUB="$(az account list --query "[?state=='Enabled'] | [0].id" -o tsv)"
  fi
  [ -n "$SUB" ] || { echo "No enabled Azure subscription found."; exit 1; }
  az account set --subscription "$SUB"
fi
WEBAPP="${WEBAPP:-$(az webapp list -g "$RG" --query "[0].name" -o tsv)}"
[ -n "$WEBAPP" ] || { echo "No web app found in $RG"; exit 1; }
echo "Web app: $WEBAPP"

while true; do
  read -r -p "Zoho product behind Zoho Finance, type books or invoice [books]: " PRODUCT; PRODUCT="${PRODUCT:-books}"
  case "$PRODUCT" in books|invoice) break;; *) echo "  Type just: books  (or: invoice)";; esac
done
while true; do
  read -r -p "Zoho data center, from your Zoho address: com, sa, eu, in, com.au [com]: " DC; DC="${DC:-com}"
  case "$DC" in com|sa|eu|in|com.au|jp|ca|com.cn) break;; *) echo "  Type just the ending, e.g.: com";; esac
done
read -r -p "Client ID (from api-console.zoho.$DC, Self Client): " CID
read -r -s -p "Client Secret (hidden): " CSEC; echo
read -r -s -p "Code from 'Generate Code' (hidden, valid for a few minutes): " CODE; echo

json() { python3 -c "import sys,json; d=json.load(sys.stdin); print(d.get('$1',''))"; }

TOK="$(curl -s -X POST "https://accounts.zoho.$DC/oauth/v2/token" \
  --data-urlencode "grant_type=authorization_code" --data-urlencode "client_id=$CID" \
  --data-urlencode "client_secret=$CSEC" --data-urlencode "code=$CODE")"
REFRESH="$(echo "$TOK" | json refresh_token)"
ACCESS="$(echo "$TOK" | json access_token)"
if [ -z "$REFRESH" ]; then
  echo "Zoho did not return a refresh token: $(echo "$TOK" | json error)"
  echo "Usual causes: the code expired (generate a new one), wrong data center, or wrong Client ID/Secret."
  exit 1
fi
echo "Token received."

API="https://www.zohoapis.$DC/$PRODUCT/v3"
AUTH="Authorization: Zoho-oauthtoken $ACCESS"

echo; echo "Organizations in your Zoho account:"
ORGS="$(curl -s -H "$AUTH" "$API/organizations")"
echo "$ORGS" | python3 -c "import sys,json; json.load(sys.stdin)" 2>/dev/null || { echo "Zoho answered: ${ORGS:0:300}"; echo "Check the product (books/invoice) and data center, then run the script again with a new code."; exit 1; }
echo "$ORGS" | python3 -c "
import sys, json
for o in json.load(sys.stdin).get('organizations', []):
    print(f\"  {o['organization_id']}  {o.get('name','')}  ({o.get('currency_code','')})\")"
DEFAULT_ORG="$(echo "$ORGS" | python3 -c "import sys,json; o=json.load(sys.stdin).get('organizations',[]); print(o[0]['organization_id'] if len(o)==1 else '')")"
VALID_ORGS="$(echo "$ORGS" | python3 -c "import sys,json; print(' '.join(o['organization_id'] for o in json.load(sys.stdin).get('organizations',[])))")"
while true; do
  read -r -p "Organization ID to use (the number in the first column) [$DEFAULT_ORG]: " ORG; ORG="${ORG:-$DEFAULT_ORG}"
  case " $VALID_ORGS " in *" $ORG "*) [ -n "$ORG" ] && break;; esac
  echo "  Type one of: $VALID_ORGS"
done

if [ "$PRODUCT" = "invoice" ]; then
  TAXES="$(curl -s -H "$AUTH" -H "X-com-zoho-invoice-organizationid: $ORG" "$API/settings/taxes")"
else
  TAXES="$(curl -s -H "$AUTH" "$API/settings/taxes?organization_id=$ORG")"
fi
echo; echo "Taxes:"
echo "$TAXES" | python3 -c "
import sys, json
for t in json.load(sys.stdin).get('taxes', []):
    print(f\"  {t['tax_id']}  {t.get('tax_name','')}  {t.get('tax_percentage','')}%\")"
DEFAULT_TAX="$(echo "$TAXES" | python3 -c "
import sys, json
t=[x for x in json.load(sys.stdin).get('taxes',[]) if float(x.get('tax_percentage') or 0)==15]
print(t[0]['tax_id'] if len(t)==1 else '')")"
read -r -p "Tax ID for 15% VAT [$DEFAULT_TAX]: " TAX; TAX="${TAX:-$DEFAULT_TAX}"

CRM="0"; STAGE=""; CRMTAX=""
if [ "$PRODUCT" = "books" ]; then
  read -r -p "Also create the Quote in Zoho CRM for every estimate? (y/n) [y]: " YN; YN="${YN:-y}"
  if [ "$YN" = "y" ]; then
    CRMAPI="https://www.zohoapis.$DC/crm/v8"
    ACC="$(curl -s -o /dev/null -w '%{http_code}' -H "$AUTH" "$CRMAPI/Accounts?per_page=1&fields=Account_Name")"
    if [ "$ACC" != "200" ] && [ "$ACC" != "204" ]; then
      echo "Zoho CRM refused access (HTTP $ACC). The code was generated without the CRM scopes; see the guide, then run again."
      exit 1
    fi
    CRM="1"
    echo; echo "Deal stages in your CRM:"
    curl -s -H "$AUTH" "$CRMAPI/settings/fields?module=Deals" | python3 -c "
import sys, json
try:
    for f in json.load(sys.stdin).get('fields', []):
        if f.get('api_name') == 'Stage':
            for v in f.get('pick_list_values', []): print('  ' + v.get('actual_value', v.get('display_value', '')))
except Exception: print('  (could not read the list)')"
    read -r -p "Stage for new Deals, exactly as listed [Qualification]: " STAGE; STAGE="${STAGE:-Qualification}"
    echo; echo "Taxes in your CRM:"
    curl -s -H "$AUTH" "$CRMAPI/org/taxes" | python3 -c "
import sys, json
try:
    for t in json.load(sys.stdin).get('org_taxes', {}).get('taxes', []): print(f\"  {t.get('name','')}  {t.get('value','')}%\")
except Exception: print('  (could not read the list)')"
    read -r -p "CRM tax name for 15% VAT, exactly as listed (Enter for none): " CRMTAX
  fi
fi

az webapp config appsettings set -g "$RG" -n "$WEBAPP" -o none --settings \
  ZOHO_PRODUCT="$PRODUCT" ZOHO_DC="$DC" ZOHO_CLIENT_ID="$CID" ZOHO_CLIENT_SECRET="$CSEC" \
  ZOHO_REFRESH_TOKEN="$REFRESH" ZOHO_ORG_ID="$ORG" ZOHO_TAX_ID="$TAX" \
  ZOHO_CRM="$CRM" ZOHO_DEAL_STAGE="$STAGE" ZOHO_CRM_TAX="$CRMTAX"

HOST="$(az webapp show -g "$RG" -n "$WEBAPP" --query defaultHostName -o tsv)"
echo; echo "Saved. The bot restarts with the new settings (about 1-2 minutes)."
for i in $(seq 1 30); do
  if curl -fs --max-time 10 "https://$HOST/health" | grep -q '"zoho": true'; then echo "Zoho is connected: https://$HOST/health"; exit 0; fi
  sleep 10
done
echo "Settings saved, but /health does not show zoho=true yet. Open https://$HOST/health in a few minutes."
