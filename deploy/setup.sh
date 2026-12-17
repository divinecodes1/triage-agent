#!/usr/bin/env bash
# Bring up the TriageAgent lab: kind + demo shop + Prometheus + Loki + Chaos Mesh.
# Needs: docker, kind, kubectl, helm. ~8 GB RAM free.
set -euo pipefail
HERE=$(cd "$(dirname "$0")" && pwd)
ROOT=$(cd "$HERE/../.." && pwd)

kind create cluster --config "$HERE/kind-config.yaml" || true

# demo service image (also contains the load generator)
cp "$ROOT/loglens-mcp/demo/loadgen.py" "$ROOT/loglens-mcp/demo/services/loadgen.py"
docker build -t perflab/demo-svc:dev "$ROOT/loglens-mcp/demo/services"
kind load docker-image perflab/demo-svc:dev --name triage

helm repo add prometheus-community https://prometheus-community.github.io/helm-charts
helm repo add grafana https://grafana.github.io/helm-charts
helm repo add chaos-mesh https://charts.chaos-mesh.org
helm repo update

helm upgrade --install kps prometheus-community/kube-prometheus-stack -n monitoring --create-namespace \
  --set grafana.enabled=false --set prometheus.prometheusSpec.podMonitorSelectorNilUsesHelmValues=false
helm upgrade --install loki grafana/loki -n monitoring -f "$HERE/loki-values.yaml"
helm upgrade --install promtail grafana/promtail -n monitoring -f "$HERE/promtail-values.yaml"
helm upgrade --install chaos-mesh chaos-mesh/chaos-mesh -n chaos-mesh --create-namespace \
  --set chaosDaemon.runtime=containerd --set chaosDaemon.socketPath=/run/containerd/containerd.sock

kubectl apply -f "$HERE/k8s/shop.yaml"
kubectl -n shop rollout status deploy --timeout=180s

cat <<MSG
Lab is up. In separate terminals:
  kubectl -n monitoring port-forward svc/kps-kube-prometheus-stack-prometheus 9090
  kubectl -n monitoring port-forward svc/loki 3100
  LOGLENS_BACKEND=loki LOKI_URL=http://localhost:3100 loglens-mcp --http --port 8765
Then:
  export PROMETHEUS_URL=http://localhost:9090 LOGLENS_MCP=http://localhost:8765/mcp
  triage eval-chaos experiments/experiments.yaml
MSG
