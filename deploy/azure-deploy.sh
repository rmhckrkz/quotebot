#!/usr/bin/env bash
# QuoteBot: one-time deployment to Azure. Run in Azure Cloud Shell (Bash) from the project folder:
#   unzip quotebot-bot.zip && cd quotebot && bash deploy/azure-deploy.sh
# Safe to run again later to deploy a new version (it reuses what already exists).
set -euo pipefail

RG="${RG:-rg-quotebot}"
BOT_NAME="${BOT_NAME:-SAT-QuoteBot}"
APP_ID="${APP_ID:-c2aae0b3-0433-4354-aaff-a2f969e55588}"
TENANT_ID="${TENANT_ID:-f7782b85-e244-41cc-9cb9-3663f3e4b868}"
APP="${APP:-quotebot}"
ENVN="${ENVN:-quotebot-env}"
APPROVERS="${APPROVERS:-}"                      # e.g. "3791e53d-93d6-415b-ada5-6868d7b001ff,Mohammed Altaieb"
LOC="${LOC:-$(az group show -n "$RG" --query location -o tsv)}"
SUFFIX="$(echo -n "$(az account show --query id -o tsv)$RG" | md5sum | cut -c1-6)"
PG="${PG:-quotebot-pg-$SUFFIX-$(echo "$LOC" | cut -c1-6)}"
STATE="$HOME/.quotebot"; mkdir -p "$STATE"; chmod 700 "$STATE"

echo "== Resource group $RG ($LOC)"
for p in Microsoft.App Microsoft.OperationalInsights Microsoft.ContainerRegistry Microsoft.DBforPostgreSQL; do
  az provider register -n "$p" --wait >/dev/null
done
az extension add -n containerapp --upgrade -y >/dev/null 2>&1 || true

echo "== 1/4 PostgreSQL database ($PG)"
if ! az postgres flexible-server show -g "$RG" -n "$PG" >/dev/null 2>&1; then
  openssl rand -hex 20 > "$STATE/pg"
  az postgres flexible-server create -g "$RG" -n "$PG" -l "$LOC" --tier Burstable --sku-name Standard_B1ms \
    --storage-size 32 --version 16 --admin-user qbadmin --admin-password "$(cat "$STATE/pg")" \
    --public-access 0.0.0.0 --yes -o none
elif [ ! -s "$STATE/pg" ]; then
  # New Cloud Shell session lost the saved password: set a fresh one on the existing server.
  openssl rand -hex 20 > "$STATE/pg"
  az postgres flexible-server update -g "$RG" -n "$PG" --admin-password "$(cat "$STATE/pg")" -o none
fi
if ! az postgres flexible-server db show -g "$RG" --server-name "$PG" --name quotebot >/dev/null 2>&1; then
  az postgres flexible-server db create -g "$RG" --server-name "$PG" --name quotebot -o none
fi
DBURL="postgresql+psycopg://qbadmin:$(cat "$STATE/pg")@${PG}.postgres.database.azure.com:5432/quotebot?sslmode=require"

echo "== 2/4 Build and deploy the app (takes a few minutes)"
az containerapp up -n "$APP" -g "$RG" -l "$LOC" --environment "$ENVN" --source . \
  --ingress external --target-port 3978
FQDN="$(az containerapp show -n "$APP" -g "$RG" --query properties.configuration.ingress.fqdn -o tsv)"

echo "== 3/4 Secrets and settings"
if [ ! -s "$STATE/botsecret" ]; then
  az ad app credential reset --id "$APP_ID" --append --display-name "quotebot-$(date +%Y%m%d)" --years 1 \
    --query password -o tsv > "$STATE/botsecret"
fi
SECRETS=(bot-secret="$(cat "$STATE/botsecret")" db-url="$DBURL")
EXTRA_ENV=()
if [ -n "${ANTHROPIC_API_KEY:-}" ]; then
  SECRETS+=(anthropic-key="$ANTHROPIC_API_KEY"); EXTRA_ENV+=(ANTHROPIC_API_KEY=secretref:anthropic-key)
fi
az containerapp secret set -n "$APP" -g "$RG" --secrets "${SECRETS[@]}" -o none
az containerapp update -n "$APP" -g "$RG" --min-replicas 1 --max-replicas 1 -o none --set-env-vars \
  CONNECTIONS__SERVICE_CONNECTION__SETTINGS__CLIENTID="$APP_ID" \
  CONNECTIONS__SERVICE_CONNECTION__SETTINGS__TENANTID="$TENANT_ID" \
  CONNECTIONS__SERVICE_CONNECTION__SETTINGS__CLIENTSECRET=secretref:bot-secret \
  DATABASE_URL=secretref:db-url PUBLIC_BASE_URL="https://$FQDN" APPROVERS="$APPROVERS" "${EXTRA_ENV[@]}"

echo "== 4/4 Point the Azure Bot at the app"
az bot update -g "$RG" -n "$BOT_NAME" --endpoint "https://$FQDN/api/messages" -o none

echo
echo "Done."
echo "  Messaging endpoint: https://$FQDN/api/messages"
echo "  Health check:       https://$FQDN/health"
