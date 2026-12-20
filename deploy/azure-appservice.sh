#!/usr/bin/env bash
# QuoteBot deployment to Azure App Service (no container build needed; works on free trial subscriptions).
# Run in Azure Cloud Shell (Bash) from the project folder:
#   LOC=uaenorth APPROVERS="<entra object id>" bash deploy/azure-appservice.sh
# Safe to run again to deploy a new version.
set -euo pipefail

RG="${RG:-rg-quotebot}"
BOT_NAME="${BOT_NAME:-SAT-QuoteBot}"
APP_ID="${APP_ID:-c2aae0b3-0433-4354-aaff-a2f969e55588}"
TENANT_ID="${TENANT_ID:-f7782b85-e244-41cc-9cb9-3663f3e4b868}"
APPROVERS="${APPROVERS:-}"
LOC="${LOC:-uaenorth}"
SUFFIX="$(echo -n "$(az account show --query id -o tsv)$RG" | md5sum | cut -c1-6)"
PG="${PG:-quotebot-pg-$SUFFIX-$(echo "$LOC" | cut -c1-6)}"
PLAN="${PLAN:-quotebot-plan}"
SKU="${SKU:-B1}"                                 # App Service size: B1, B2, S1, P0V3 ...
WEBAPP="${WEBAPP:-quotebot-$SUFFIX}"
STATE="$HOME/.quotebot"; mkdir -p "$STATE"; chmod 700 "$STATE"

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
echo "== Subscription: $(az account show --query "[name, subscriptionPolicies.quotaId]" -o tsv | tr '\n' ' ')"
for p in Microsoft.DBforPostgreSQL Microsoft.Web Microsoft.BotService; do az provider register -n "$p" --wait >/dev/null; done

echo "== 0/5 Resource group, bot identity and Azure Bot"
if [ "$(az group show -n "$RG" --query properties.provisioningState -o tsv 2>/dev/null)" = "Deleting" ]; then
  echo "   $RG is still being deleted, waiting..."
  az group wait -n "$RG" --deleted
fi
if [ "$(az group exists -n "$RG")" != "true" ]; then
  az group create -n "$RG" -l "$LOC" -o none
fi
if ! az ad app show --id "$APP_ID" >/dev/null 2>&1; then
  echo "   App registration $APP_ID not found, creating a new one"
  APP_ID="$(az ad app create --display-name "$BOT_NAME" --sign-in-audience AzureADMyOrg --query appId -o tsv)"
  rm -f "$STATE/botsecret"
fi
echo "$APP_ID" > "$STATE/appid"
if ! az bot show -g "$RG" -n "$BOT_NAME" >/dev/null 2>&1; then
  az bot create -g "$RG" -n "$BOT_NAME" --app-type SingleTenant --appid "$APP_ID" --tenant-id "$TENANT_ID" \
    --sku F0 -o none
fi
az bot msteams show -g "$RG" -n "$BOT_NAME" >/dev/null 2>&1 || az bot msteams create -g "$RG" -n "$BOT_NAME" -o none

echo "== 1/5 PostgreSQL database ($PG in $LOC)"
if ! az postgres flexible-server show -g "$RG" -n "$PG" >/dev/null 2>&1; then
  openssl rand -hex 20 > "$STATE/pg"
  az postgres flexible-server create -g "$RG" -n "$PG" -l "$LOC" --tier Burstable --sku-name Standard_B1ms \
    --storage-size 32 --version 16 --admin-user qbadmin --admin-password "$(cat "$STATE/pg")" \
    --public-access 0.0.0.0 --yes -o none
elif [ ! -s "$STATE/pg" ]; then
  openssl rand -hex 20 > "$STATE/pg"
  az postgres flexible-server update -g "$RG" -n "$PG" --admin-password "$(cat "$STATE/pg")" -o none
fi
if ! az postgres flexible-server db show -g "$RG" --server-name "$PG" --name quotebot >/dev/null 2>&1; then
  az postgres flexible-server db create -g "$RG" --server-name "$PG" --name quotebot -o none
fi
DBURL="postgresql+psycopg://qbadmin:$(cat "$STATE/pg")@${PG}.postgres.database.azure.com:5432/quotebot?sslmode=require"

echo "== 2/5 App Service plan and web app ($WEBAPP)"
az appservice plan show -g "$RG" -n "$PLAN" >/dev/null 2>&1 || \
  az appservice plan create -g "$RG" -n "$PLAN" -l "$LOC" --is-linux --sku "$SKU" -o none
az webapp show -g "$RG" -n "$WEBAPP" >/dev/null 2>&1 || \
  az webapp create -g "$RG" -p "$PLAN" -n "$WEBAPP" --runtime "PYTHON:3.12" -o none
az webapp config set -g "$RG" -n "$WEBAPP" --always-on true --startup-file "python -m quotebot.bot.app" -o none
HOST="$(az webapp show -g "$RG" -n "$WEBAPP" --query defaultHostName -o tsv)"

echo "== 3/5 Bot secret and settings"
if [ ! -s "$STATE/botsecret" ]; then
  az ad app credential reset --id "$APP_ID" --append --display-name "quotebot-$(date +%Y%m%d)" --years 1 \
    --query password -o tsv > "$STATE/botsecret"
fi
SETTINGS=(SCM_DO_BUILD_DURING_DEPLOYMENT=true PORT=8000 WEBSITES_PORT=8000 FILES_DIR=/tmp/quotebot
  CONNECTIONS__SERVICE_CONNECTION__SETTINGS__CLIENTID="$APP_ID"
  CONNECTIONS__SERVICE_CONNECTION__SETTINGS__TENANTID="$TENANT_ID"
  CONNECTIONS__SERVICE_CONNECTION__SETTINGS__CLIENTSECRET="$(cat "$STATE/botsecret")"
  DATABASE_URL="$DBURL" PUBLIC_BASE_URL="https://$HOST" APPROVERS="$APPROVERS")
[ -n "${ANTHROPIC_API_KEY:-}" ] && SETTINGS+=(ANTHROPIC_API_KEY="$ANTHROPIC_API_KEY")
az webapp config appsettings set -g "$RG" -n "$WEBAPP" --settings "${SETTINGS[@]}" -o none

echo "== 4/5 Upload the code (the server installs the Python packages; takes a few minutes)"
rm -f /tmp/quotebot-app.zip
python3 - <<'PY'
import os, zipfile
with zipfile.ZipFile("/tmp/quotebot-app.zip", "w", zipfile.ZIP_DEFLATED) as z:
    z.write("requirements.txt")
    for root, dirs, files in os.walk("quotebot"):
        dirs[:] = [d for d in dirs if d != "__pycache__"]
        for f in files:
            z.write(os.path.join(root, f))
PY
# The upload call often times out (HTTP 504) while the server is still installing packages;
# the build carries on, so do not stop here, wait for the app to answer instead.
az webapp deploy -g "$RG" -n "$WEBAPP" --src-path /tmp/quotebot-app.zip --type zip --async true -o none \
  || echo "   (upload call timed out; the server keeps building, waiting for it)"
echo "   Waiting for the bot to start (up to 20 minutes)..."
UP=""
for i in $(seq 1 120); do
  if curl -fs --max-time 10 "https://$HOST/health" | grep -q '"ok": true'; then UP=1; echo "   Bot is up."; break; fi
  sleep 10
done
if [ -z "$UP" ]; then
  echo "   The bot did not answer yet. Check the build log with:"
  echo "   az webapp log deployment show -n $WEBAPP -g $RG"
  exit 1
fi

echo "== 5/5 Point the Azure Bot at the app"
az bot update -g "$RG" -n "$BOT_NAME" --endpoint "https://$HOST/api/messages" -o none

echo "== Teams app package"
python3 - "$APP_ID" <<'PY'
import json, sys, zipfile
app_id = sys.argv[1]
m = json.load(open("teams_app/manifest.json"))
m["id"] = app_id
m["bots"][0]["botId"] = app_id
m["webApplicationInfo"] = {"id": app_id, "resource": f"api://botid-{app_id}"}
with zipfile.ZipFile("QuoteBot-teams-app.zip", "w") as z:
    z.writestr("manifest.json", json.dumps(m, indent=2))
    z.write("teams_app/color.png", "color.png")
    z.write("teams_app/outline.png", "outline.png")
PY

echo
echo "Done."
echo "  Messaging endpoint: https://$HOST/api/messages"
echo "  Health check:       https://$HOST/health"
echo "  Bot App ID:         $APP_ID"
echo "  Teams app package:  ~/quotebot/QuoteBot-teams-app.zip  (download it: Manage files > Download)"
