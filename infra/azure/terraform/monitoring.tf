# Cost guard. A resource-group budget would miss most of the bill: AKS puts
# the node VM scale sets, OS and data disks, the Standard Load Balancer and
# its public IPs in its own node resource group (MC_*). This budget is
# therefore subscription-scoped and filtered to both groups.
#
# Budgets alert; they never stop or cap spending. Subscription Owners are
# always notified, plus any alert_notification_emails.
#
# No Log Analytics workspace or Container Insights is created: both bill per
# GB ingested. The GKE root's Cloud Monitoring alert policies have no free
# Azure equivalent, so cluster alerting is left to the operator.
resource "azurerm_consumption_budget_subscription" "rudder" {
  name            = "${var.cluster_name}-monthly"
  subscription_id = "/subscriptions/${var.subscription_id}"
  amount          = var.monthly_budget_amount
  time_grain      = "Monthly"

  # Azure requires the first day of a month. The value is only used at
  # creation; ignore_changes below stops it from drifting every plan.
  time_period {
    start_date = formatdate("YYYY-MM-01'T'00:00:00Z", timestamp())
  }

  filter {
    dimension {
      name     = "ResourceGroupName"
      operator = "In"
      values = [
        azurerm_resource_group.rudder.name,
        azurerm_kubernetes_cluster.rudder.node_resource_group,
      ]
    }
  }

  dynamic "notification" {
    for_each = toset([50, 90, 100])

    content {
      enabled        = true
      threshold      = notification.value
      threshold_type = "Actual"
      operator       = "GreaterThanOrEqualTo"
      contact_emails = var.alert_notification_emails
      contact_roles  = ["Owner"]
    }
  }

  lifecycle {
    ignore_changes = [time_period]
  }
}
