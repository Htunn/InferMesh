# deploy/k8s — SPEC-001 Kubernetes manifests

Applies the topology in [SPEC-001 §11](/Users/htunn/code/AI/InferMesh/docs/specs/SPEC-001-infermesh-v2.md) /
[SDR-001 §2](/Users/htunn/code/AI/InferMesh/docs/sdr/SDR-001-infermesh-v2-architecture.md).

## Prerequisites (assumed present, not installed by these manifests)

- NVIDIA device plugin or GPU Operator (so `nvidia.com/gpu` is schedulable and
  GPU nodes carry the `accelerator=nvidia-gpu` label)
- KEDA >= 2.x
- A reachable Prometheus (and, for `08-prometheus-rules.yaml`, the
  prometheus-operator CRDs — adapt to a plain `recording_rules.yml` otherwise)
- An ingress controller in front of `infermesh-frontend`

## Apply order

```sh
kubectl apply -f 00-namespaces.yaml
# Copy 01-secrets.example.yaml to a gitignored secrets.yaml with real values first:
kubectl apply -f secrets.yaml
kubectl apply -f 02-gateway-configmap.yaml
kubectl apply -f 03-pgvector-statefulset.yaml
kubectl apply -f 04-gateway-deployment.yaml
kubectl apply -f 05-frontend-deployment.yaml
kubectl apply -f 06-vllm-deployment.yaml
kubectl apply -f 07-keda-scaledobject.yaml   # requires KEDA
kubectl apply -f 08-prometheus-rules.yaml    # requires prometheus-operator
kubectl apply -f 09-networkpolicies.yaml
```

## Not validated in this session

These manifests have been checked for YAML syntax only. AC-12 (KEDA
scale-out), AC-13 (benchmark) and AC-14 (chaos run) require a real GPU/
Kubernetes cluster and have not been executed here — see SPEC-001 §26
Implementation Notes.
