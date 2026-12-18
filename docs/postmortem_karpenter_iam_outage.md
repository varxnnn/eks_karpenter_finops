# Engineering Postmortem: Karpenter IAM Role Recreation Outage

## Incident Summary

During a scheduled Karpenter upgrade on an Amazon EKS cluster, Terraform reconciliation drift destroyed and recreated the Karpenter node IAM role (`KarpenterNodeRole-example-eks-prod`). Existing running EC2 nodes stayed healthy initially, while every new EC2 launch attempt failed IAM authorization. Pod scaling stalled as Karpenter drained and expired Spot nodes without being able to launch replacements, leaving newly scheduled pods stuck in `Pending` until on-call engineering launched AWS managed backup nodes, reconciled IAM state, and implemented automated recovery guardrails.

## Impact

* Zero new Karpenter capacity could launch during the outage window.
* Autoscaling bursts and replacement of interrupted Spot nodes stalled, causing `Pending` pods and elevated queue latency until manual managed node group scale-up completed.

## Timeline (UTC)

* **10:12**: Infrastructure pipeline applied a module refactor that changed the computed IAM role identifier for the Karpenter node role.
* **10:14**: Terraform destroyed and recreated `aws_iam_role.karpenter_node`; existing instances kept running with cached session tokens, masking the break initially.
* **10:21**: Normal Spot rebalancing and consolidation terminated Karpenter nodes; replacement `RunInstances` calls failed because the `EC2NodeClass` instance profile and cluster access entry no longer matched the live IAM role.
* **10:24**: Pending pod alerts paged the on-call SRE.
* **10:29**: On-call SRE identified the IAM authorization error in Karpenter controller logs and provisioned an emergency AWS managed On Demand node group bypassing Karpenter.
* **10:37**: Pending workloads scheduled onto managed fallback capacity; traffic and error budgets stabilized.
* **10:55**: Reconciled the Karpenter node IAM role, `aws_eks_access_entry.karpenter_node`, and `EC2NodeClass` reference; verified new Spot node provisioning before draining emergency nodes.

## Root Cause

A Terraform module refactor altered the IAM role name without `prevent_destroy` protection, causing Terraform to delete and recreate the node IAM role tied to `EC2NodeClass`. Karpenter continued issuing launch requests against stale instance profile and EKS access state, and no automated control-plane fallback existed to launch AWS managed nodes when Karpenter capacity dropped to zero.

## 5-Whys Analysis

1. **Why did new workloads stall in `Pending`?** Because Karpenter could not provision replacement EC2 instances after existing nodes terminated.
2. **Why could Karpenter not provision EC2 instances?** Because EC2 nodes launched by Karpenter failed IAM authorization and cluster join after the node IAM role was recreated.
3. **Why was the node IAM role recreated during a routine upgrade?** Because a naming change in Terraform triggered destroy-and-replace without a lifecycle `prevent_destroy` block.
4. **Why did the outage persist for ~15 minutes before mitigation?** Because an engineer had to manually diagnose Karpenter logs and create/scale a managed node group outside Karpenter.
5. **Why was there no automated sub-minute mitigation?** Because standard EventBridge schedules have a 1-minute minimum granularity and no in-cluster watchdog was monitoring Ready Karpenter nodes against a standby managed node group.

## Actionable Remediation Mapped to Code and Infrastructure

| Remediation Item | Target Artifact | Implementation Detail |
| :--- | :--- | :--- |
| Prevent accidental IAM role recreation | `terraform/eks_and_karpenter.tf` | Added `lifecycle { prevent_destroy = true }` on `aws_iam_role.eks_cluster`, `aws_iam_role.managed_nodes`, `aws_iam_role.karpenter_node`, and `aws_iam_role.karpenter_controller`. |
| Deterministic node authentication | `terraform/eks_and_karpenter.tf` | Migrated node join auth to `aws_eks_access_entry.karpenter_node` (`type = "EC2_LINUX"`) and EKS Pod Identity (`aws_eks_pod_identity_association.karpenter`). |
| Warm system control-plane isolation | `terraform/eks_and_karpenter.tf`, `helmfile/helmfile.yaml.gotmpl` | Pinned Karpenter controller (`replicas: 2`) and CoreDNS to the `system_addons` On Demand node group tainted `CriticalAddonsOnly=true:NoSchedule`. |
| Automated 45-second standby fallback | `fallback_watchdog/watchdog.py`, `fallback_watchdog/deployment.yaml` | Polls `/api/v1/nodes?labelSelector=karpenter.sh/nodepool` every 15s (`POLL_INTERVAL_SECONDS=15`); after 45s (`ZERO_NODE_GRACE_SECONDS=45`) of zero Ready Karpenter nodes, idempotently calls `eks:UpdateNodegroupConfig` on `fallback_compute` and publishes to SNS. |
| Least-privilege watchdog IAM and drift guard | `terraform/fallback_watchdog.tf`, `terraform/eks_and_karpenter.tf` | Scoped watchdog IAM strictly to `aws_eks_node_group.fallback_compute.arn` and `aws_sns_topic.karpenter_fallback.arn`, and added `ignore_changes = [scaling_config[0].desired_size]` so Terraform never shrinks an active incident pool. |
| Stateful workload Spot isolation | `karpenter/nodepool_stateful_ondemand.yaml` | Isolated Kafka, Redis, and databases onto an On Demand Graviton `NodePool` with `workload-class=stateful:NoSchedule` taint and `WhenEmpty` consolidation. |
