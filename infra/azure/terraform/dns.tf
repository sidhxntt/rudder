# Delegated public zone for Rudder application routes. ExternalDNS and
# cert-manager write records here through Workload ID (identity.tf).
#
# Deliberately no management lock: a lock on the zone is inherited by its
# record sets, so ExternalDNS could no longer delete the records it owns and
# cert-manager could not clean up DNS-01 challenge records. Deleting an Azure
# DNS zone also deletes every record set in it, so teardown removes the routes
# first and lets ExternalDNS clean up (docs/aks-operations.md). The parent
# domain's NS delegation is outside this root and must be removed by hand.
resource "azurerm_dns_zone" "rudder" {
  name                = trimsuffix(var.dns_name, ".")
  resource_group_name = azurerm_resource_group.rudder.name
  tags                = local.tags
}
