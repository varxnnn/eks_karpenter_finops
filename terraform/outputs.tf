output "cluster_name" {
  value = aws_eks_cluster.this.name
}

output "karpenter_node_role_name" {
  value = aws_iam_role.karpenter_node.name
}

output "interruption_queue_name" {
  value = aws_sqs_queue.karpenter_interruption.name
}

output "fallback_nodegroup_name" {
  value = aws_eks_node_group.fallback_compute.node_group_name
}

output "fallback_sns_topic_arn" {
  value = aws_sns_topic.karpenter_fallback.arn
}
