# EKS Karpenter FinOps and Automated IAM Outage Fallback

[![CI](https://github.com/varxnnn/eks_karpenter_finops/actions/workflows/ci.yml/badge.svg)](https://github.com/varxnnn/eks_karpenter_finops/actions/workflows/ci.yml)

A sanitized, production-style reference blueprint demonstrating AWS EKS 1.31 compute optimization with Karpenter v1 on Graviton ARM64, explicit Spot versus On Demand workload isolation for stateful systems, GitOps delivery via Terraform, Helmfile, and ArgoCD, and an automated 45-second fallback node group watchdog designed after a real on-call IAM outage.

All account IDs, domain names, VPC identifiers, and resource names are sanitized placeholders using RFC 2606 (`example.com`) and RFC 5737 conventions with dummy account `123456789012`.

## Why This Architecture Exists

Operating 6 Amazon EKS clusters for 80 developers on static Auto Scaling groups leads to low utilization, slow scaling bursts, and unnecessary EC2 spend. Moving compute management to Karpenter v1 on ARM64 Graviton delivered a 40% EC2 cost reduction and 85% sustained node utilization across stateless services.

At the same time, running every workload on Spot or trusting a single autoscaler IAM role introduces real availability risk. This repository codifies two invariants learned in production:

* **Stateful safety:** Stateless services run on Graviton Spot nodes with aggressive consolidation (`WhenEmptyOrUnderutilized`). In-cluster databases, Kafka brokers, and Redis caches schedule exclusively onto On Demand Graviton nodes with taint isolation (`workload-class=stateful:NoSchedule`) and gentle disruption rules (`WhenEmpty`, `consolidateAfter: 10m`).
* **Control-plane fallback:** An incident during a Karpenter upgrade recreated its IAM role and blocked new node provisioning. A warm AWS managed system node group keeps Karpenter and CoreDNS alive, while an in-cluster watchdog scales a standby On Demand managed node group if active Karpenter nodes remain at zero for 45 consecutive seconds.

## Architecture Overview

```mermaid
flowchart TB
    Dev["Product & Platform Teams"] --> Git["GitOps Repository (ArgoCD + Helmfile)"]
    Git --> KP["Karpenter v1 Controller (Warm System Node Group)"]
    TF["Terraform + EKS Pod Identity"] --> EKS["Amazon EKS 1.31 Cluster"]
    TF --> SQS["SQS Spot Interruption Queue"]
    SQS --> KP

    KP --> SpotPool["NodePool: stateless-spot (Graviton ARM64 Spot)"]
    KP --> StatefulPool["NodePool: stateful-ondemand (Graviton ARM64 On Demand)"]
    StatefulPool --> StateApps["In-Cluster DBs, Kafka Brokers, Redis Caches"]
    SpotPool --> Apps["Stateless Microservices & APIs"]

    Watch["In-Cluster Fallback Watchdog (15s poll, 45s threshold)"] -->|"Lists Ready Karpenter Nodes"| EKS
    Watch -->|"Zero active nodes >= 45s"| FallbackNG["Standby Managed Node Group (ON_DEMAND)"]
    Watch -->|"Publishes alert"| SNS["SNS Incident Topic (KMS Encrypted)"]
```

## Key Design Decisions

| Component | Design Choice | Production Tradeoff |
| :--- | :--- | :--- |
| Autoscaler API | Karpenter `v1` with `EC2NodeClass` on AL2023 ARM64 | Replaces deprecated `v1beta1` fields and adopts `WhenEmptyOrUnderutilized` plus disruption budgets |
| Capacity Split | Graviton Spot default; On Demand isolated via taint | Maximizes compute savings while preventing Kafka, Redis, and DB evictions |
| Stateful Consolidation | `WhenEmpty` with `consolidateAfter: 10m` | Avoids costly shard rebalances and cache cold starts |
| IAM Integration | EKS Pod Identity and Access Entries API | Removes manual `aws-auth` ConfigMap editing and shortens IRSA trust policy sprawl |
| Drift Safety | `ignore_changes` on fallback node group desired size | Prevents Terraform runs from prematurely shrinking an active incident recovery pool |
| Fallback Watchdog | In-cluster pod on `system_addons` polling every 15s | Achieves a 45-second trigger window, bypassing the 1-minute minimum schedule of EventBridge cron rules |

## Incident Context

Read the full failure timeline, 5-whys root cause analysis, and remediation mapping in [docs/postmortem_karpenter_iam_outage.md](docs/postmortem_karpenter_iam_outage.md).

## Local Verification

Commands executed and verified in this repository:

```powershell
# Python watchdog lint and unit tests
ruff check fallback_watchdog
python -m pytest -v fallback_watchdog

# Terraform formatting, initialization, and validation
terraform -chdir=terraform fmt -check -recursive
terraform -chdir=terraform init -backend=false
terraform -chdir=terraform validate

# YAML parsing across all manifests and workflows
python -c "import pathlib, yaml; [list(yaml.safe_load_all(p.open(encoding='utf-8'))) for p in pathlib.Path('.').rglob('*.y*ml')]"

# Trivy infrastructure and container security scan
trivy config --exit-code 1 --severity HIGH,CRITICAL .
```

## Deployment Quick Start

1. Copy `terraform/terraform.tfvars.example` to `terraform/terraform.tfvars` and supply your cluster, subnet, and alert values.
2. Apply infrastructure foundations:
   `terraform -chdir=terraform init && terraform -chdir=terraform plan`
3. Install the Karpenter v1 controller via Helmfile:
   `helmfile -f helmfile/helmfile.yaml.gotmpl apply`
4. Register the ArgoCD Application in `argocd/karpenter_application.yaml` and deploy `fallback_watchdog/deployment.yaml`.

## Repository Structure

```text
.
├── .gitattributes
├── .github/
│   └── workflows/
│       └── ci.yml
├── .gitignore
├── LICENSE
├── README.md
├── argocd/
│   └── karpenter_application.yaml
├── docs/
│   └── postmortem_karpenter_iam_outage.md
├── fallback_watchdog/
│   ├── Dockerfile
│   ├── deployment.yaml
│   ├── requirements-dev.txt
│   ├── requirements.txt
│   ├── test_watchdog.py
│   └── watchdog.py
├── helmfile/
│   └── helmfile.yaml.gotmpl
├── karpenter/
│   ├── ec2nodeclass_graviton.yaml
│   ├── nodepool_stateful_ondemand.yaml
│   ├── nodepool_stateless_spot.yaml
│   └── stateful_workload_example.yaml
└── terraform/
    ├── eks_and_karpenter.tf
    ├── fallback_watchdog.tf
    ├── outputs.tf
    ├── terraform.tfvars.example
    ├── variables.tf
    └── versions.tf
```

## License

MIT License.
