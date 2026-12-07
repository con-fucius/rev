#!/usr/bin/env bash
set -euo pipefail
: "${REVENUE_IMAGE:?Set the approved image reference}"
: "${REVENUE_DEPLOY_DIR:?Set the absolute configuration directory}"
: "${REVENUE_KUBE_CONTEXT:?Set the intended Kubernetes context}"
namespace="${REVENUE_NAMESPACE:-rev}"
directory="$(cd "$(dirname "$0")" && pwd)"
test -f "$REVENUE_DEPLOY_DIR/app.env"
test -f "$REVENUE_DEPLOY_DIR/content/manifest.json"
k=(kubectl --context "$REVENUE_KUBE_CONTEXT" --namespace "$namespace")
kubectl --context "$REVENUE_KUBE_CONTEXT" create namespace "$namespace" --dry-run=client -o yaml | kubectl --context "$REVENUE_KUBE_CONTEXT" apply -f -
if test "$("${k[@]}" get job rev-migrate --ignore-not-found -o 'jsonpath={.status.active}')" = 1; then
  echo 'A migration is already running; wait for it before deploying.' >&2
  exit 1
fi
if "${k[@]}" get deployment rev >/dev/null 2>&1; then
  test "$("${k[@]}" get deployment rev -o 'jsonpath={.metadata.labels.app\.kubernetes\.io/managed-by}')" = rev-deploy
  "${k[@]}" scale deployment rev --replicas=0
  "${k[@]}" wait --for=delete pod --selector=app.kubernetes.io/name=rev --timeout=90s
fi
"${k[@]}" create secret generic rev-settings --from-env-file="$REVENUE_DEPLOY_DIR/app.env" --dry-run=client -o yaml | "${k[@]}" apply -f -
"${k[@]}" create configmap rev-content --from-file="$REVENUE_DEPLOY_DIR/content" --dry-run=client -o yaml | "${k[@]}" apply -f -
if test -d "$REVENUE_DEPLOY_DIR/trust"; then
  "${k[@]}" create configmap rev-trust --from-file="$REVENUE_DEPLOY_DIR/trust" --dry-run=client -o yaml | "${k[@]}" apply -f -
fi
"${k[@]}" delete job rev-migrate --ignore-not-found
"${k[@]}" set image --local -f "$directory/migrate.yaml" "*=$REVENUE_IMAGE" -o yaml | "${k[@]}" apply -f -
"${k[@]}" wait --for=condition=complete job/rev-migrate --timeout=250s
"${k[@]}" set image --local -f "$directory/app.yaml" "*=$REVENUE_IMAGE" -o yaml | "${k[@]}" apply -f -
"${k[@]}" apply -f "$directory/service.yaml"
"${k[@]}" scale deployment rev --replicas=1
"${k[@]}" rollout status deployment/rev --timeout=300s
echo 'Application deployed. Attach the company-authenticated HTTPS ingress to service rev:80; verify and enable query access in admin.'
