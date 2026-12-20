locals {
  # azurerm has no provider-level default tags, so every taggable resource
  # carries these explicitly. scripts/azure-leftovers.sh finds resource groups
  # by the platform tag.
  tags = {
    platform     = "rudder"
    "managed-by" = "terraform"
  }

  # Registry, storage account and Key Vault names are global. Derive a stable
  # suffix from the subscription, as the GCP root derives bucket names from the
  # project ID.
  name_suffix          = var.name_suffix != "" ? var.name_suffix : substr(sha1(var.subscription_id), 0, 8)
  registry_name        = "rudder${local.name_suffix}"
  storage_account_name = "rudderbk${local.name_suffix}"
  key_vault_name       = "rudder-kv-${local.name_suffix}"
}

resource "azurerm_resource_group" "rudder" {
  name     = var.resource_group_name
  location = var.location
  tags     = local.tags
}

resource "azurerm_virtual_network" "rudder" {
  name                = var.network_name
  location            = azurerm_resource_group.rudder.location
  resource_group_name = azurerm_resource_group.rudder.name
  address_space       = [var.subnet_cidr]
  tags                = local.tags
}

# With Azure CNI Overlay only node NICs take addresses from this subnet. Pods
# use var.pods_cidr, which never appears in the VNet.
resource "azurerm_subnet" "nodes" {
  name                 = "${var.cluster_name}-nodes"
  resource_group_name  = azurerm_resource_group.rudder.name
  virtual_network_name = azurerm_virtual_network.rudder.name
  address_prefixes     = [var.subnet_cidr]
}

# Optional NAT gateway. The default outbound_type, loadBalancer, sends node
# egress through the Standard Load Balancer AKS already creates, so it adds no
# resource. A NAT gateway bills per hour plus per GB, and its Standard public IP
# bills per hour, so it exists only when explicitly selected.
resource "azurerm_public_ip" "nat" {
  count = var.outbound_type == "userAssignedNATGateway" ? 1 : 0

  name                = "${var.cluster_name}-nat-ip"
  location            = azurerm_resource_group.rudder.location
  resource_group_name = azurerm_resource_group.rudder.name
  allocation_method   = "Static"
  sku                 = "Standard"
  tags                = local.tags
}

resource "azurerm_nat_gateway" "rudder" {
  count = var.outbound_type == "userAssignedNATGateway" ? 1 : 0

  name                = "${var.cluster_name}-nat"
  location            = azurerm_resource_group.rudder.location
  resource_group_name = azurerm_resource_group.rudder.name
  sku_name            = "Standard"
  tags                = local.tags
}

resource "azurerm_nat_gateway_public_ip_association" "rudder" {
  count = var.outbound_type == "userAssignedNATGateway" ? 1 : 0

  nat_gateway_id       = azurerm_nat_gateway.rudder[0].id
  public_ip_address_id = azurerm_public_ip.nat[0].id
}

resource "azurerm_subnet_nat_gateway_association" "nodes" {
  count = var.outbound_type == "userAssignedNATGateway" ? 1 : 0

  subnet_id      = azurerm_subnet.nodes.id
  nat_gateway_id = azurerm_nat_gateway.rudder[0].id
}
