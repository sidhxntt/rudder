# EKS writes control-plane logs to /aws/eks/<cluster>/cluster. Terraform owns
# that group so it has a 7-day retention; a group EKS creates on its own never
# expires and keeps billing for storage after the cluster is gone.
resource "aws_cloudwatch_log_group" "cluster" {
  name              = "/aws/eks/${var.cluster_name}/cluster"
  retention_in_days = 7
}

# A monthly cost budget for the whole account, not just resources tagged by
# this root: the EKS control plane, NAT gateway, NLB, EBS volumes and public
# IPv4 addresses created by Kubernetes all count. Budgets alert; they do not
# cap spending. AWS evaluates actual spend a few times a day, so an alert can
# arrive hours after the threshold is crossed. Recipients live in the
# untracked tfvars file, never in Git.
#
# For scale: the EKS control plane alone bills about $0.10 per hour from create
# to delete, even with zero nodes (about $73 per month), before nodes, NAT,
# load balancer, storage and logs.
resource "aws_budgets_budget" "monthly" {
  name         = "rudder-${var.cluster_name}-monthly"
  budget_type  = "COST"
  limit_amount = format("%.2f", var.monthly_budget_amount)
  limit_unit   = "USD"
  time_unit    = "MONTHLY"

  notification {
    comparison_operator        = "GREATER_THAN"
    threshold                  = 50
    threshold_type             = "PERCENTAGE"
    notification_type          = "ACTUAL"
    subscriber_email_addresses = var.alert_notification_emails
  }

  notification {
    comparison_operator        = "GREATER_THAN"
    threshold                  = 90
    threshold_type             = "PERCENTAGE"
    notification_type          = "ACTUAL"
    subscriber_email_addresses = var.alert_notification_emails
  }

  notification {
    comparison_operator        = "GREATER_THAN"
    threshold                  = 100
    threshold_type             = "PERCENTAGE"
    notification_type          = "ACTUAL"
    subscriber_email_addresses = var.alert_notification_emails
  }
}
