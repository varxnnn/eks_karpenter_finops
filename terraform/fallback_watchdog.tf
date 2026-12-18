resource "aws_kms_key" "sns_alerts" {
  description             = "Customer-managed KMS key for Karpenter fallback SNS alerts"
  deletion_window_in_days = 7
  enable_key_rotation     = true
}

resource "aws_sns_topic" "karpenter_fallback" {
  name              = "${var.cluster_name}-karpenter-fallback-alerts"
  kms_master_key_id = aws_kms_key.sns_alerts.arn
}

resource "aws_sns_topic_subscription" "oncall_email" {
  topic_arn = aws_sns_topic.karpenter_fallback.arn
  protocol  = "email"
  endpoint  = var.alert_email
}

resource "aws_iam_role" "fallback_watchdog" {
  name = "${var.cluster_name}-fallback-watchdog-role"

  assume_role_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect    = "Allow"
      Principal = { Service = "pods.eks.amazonaws.com" }
      Action    = ["sts:AssumeRole", "sts:TagSession"]
    }]
  })
}

resource "aws_iam_role_policy" "fallback_watchdog" {
  name = "FallbackWatchdogLeastPrivilege"
  role = aws_iam_role.fallback_watchdog.id

  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Sid    = "ScaleStandbyNodeGroupOnly"
        Effect = "Allow"
        Action = [
          "eks:DescribeNodegroup",
          "eks:UpdateNodegroupConfig"
        ]
        Resource = aws_eks_node_group.fallback_compute.arn
      },
      {
        Sid      = "PublishIncidentAlert"
        Effect   = "Allow"
        Action   = "sns:Publish"
        Resource = aws_sns_topic.karpenter_fallback.arn
      }
    ]
  })
}

resource "aws_eks_pod_identity_association" "fallback_watchdog" {
  cluster_name    = aws_eks_cluster.this.name
  namespace       = "kube-system"
  service_account = "karpenter-fallback-watchdog"
  role_arn        = aws_iam_role.fallback_watchdog.arn

  depends_on = [aws_eks_addon.pod_identity_agent]
}
