variable "aws_region" {
  description = "AWS region for the EKS cluster"
  type        = string
  default     = "eu-central-1"
}

variable "environment" {
  description = "Environment label"
  type        = string
  default     = "prod"
}

variable "cluster_name" {
  description = "Sanitized EKS cluster name"
  type        = string
  default     = "example-eks-prod"
}

variable "kubernetes_version" {
  description = "EKS Kubernetes control plane version"
  type        = string
  default     = "1.31"
}

variable "private_subnet_ids" {
  description = "Private subnet IDs for managed node groups (placeholder values)"
  type        = list(string)
  default     = ["subnet-01111111111111111", "subnet-02222222222222222", "subnet-03333333333333333"]
}

variable "fallback_target_desired_size" {
  description = "Number of managed fallback nodes to launch when Karpenter nodes stay at zero for 45 seconds"
  type        = number
  default     = 3
}

variable "alert_email" {
  description = "Placeholder email endpoint for SNS incident alerts"
  type        = string
  default     = "oncall@example.com"
}
