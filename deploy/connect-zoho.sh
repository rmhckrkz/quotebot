#!/usr/bin/env bash
# Connects QuoteBot to Zoho Books / Zoho Invoice. Run in Azure Cloud Shell from ~/quotebot:
#   bash deploy/connect-zoho.sh
# Secrets are typed here (hidden) and go straight into the web app settings; nothing is stored in files.
set -euo pipefail

RG="${RG:-rg-quotebot}"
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
read -r -p "Organization ID to use [$DEFAULT_ORG]: " ORG; ORG="${ORG:-$DEFAULT_ORG}"
[ -n "$ORG" ] || { echo "No organization chosen."; exit 1; }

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

az webapp config appsettings set -g "$RG" -n "$WEBAPP" -o none --settings \
  ZOHO_PRODUCT="$PRODUCT" ZOHO_DC="$DC" ZOHO_CLIENT_ID="$CID" ZOHO_CLIENT_SECRET="$CSEC" \
  ZOHO_REFRESH_TOKEN="$REFRESH" ZOHO_ORG_ID="$ORG" ZOHO_TAX_ID="$TAX"

HOST="$(az webapp show -g "$RG" -n "$WEBAPP" --query defaultHostName -o tsv)"
echo; echo "Saved. The bot restarts with the new settings (about 1-2 minutes)."
for i in $(seq 1 30); do
  if curl -fs --max-time 10 "https://$HOST/health" | grep -q '"zoho": true'; then echo "Zoho is connected: https://$HOST/health"; exit 0; fi
  sleep 10
done
echo "Settings saved, but /health does not show zoho=true yet. Open https://$HOST/health in a few minutes."
