data "aws_availability_zones" "available" {
  state = "available"

  filter {
    name   = "opt-in-status"
    values = ["opt-in-not-required"]
  }
}

locals {
  azs = slice(data.aws_availability_zones.available.names, 0, var.availability_zone_count)

  # Address plan for a /16 VPC (the default 10.80.0.0/16):
  #   nodes          /19 per AZ   10.80.0.0, 10.80.32.0, 10.80.64.0
  #   public         /24 per AZ   10.80.192.0, 10.80.193.0, 10.80.194.0
  #   control plane  /28 per AZ   inside 10.80.255.0/24
  # The VPC CNI gives every Pod a VPC address, so the node subnets are large.
  #
  # The EKS control-plane ENIs live in their own small subnets inside one /24.
  # Rudder's CNPG NetworkPolicy permits API-server egress to a single CIDR
  # (RUDDER_KUBERNETES_API_SERVER_ENDPOINT_CIDR). EKS replaces these ENIs on
  # upgrades, so a /32 would break; the node subnets would also work but would
  # open TCP 443 to every Pod. This /24 holds only control-plane ENIs.
  control_plane_cidr = cidrsubnet(var.vpc_cidr, 8, 255)

  node_subnet_cidrs          = [for index, _ in local.azs : cidrsubnet(var.vpc_cidr, 3, index)]
  public_subnet_cidrs        = [for index, _ in local.azs : cidrsubnet(var.vpc_cidr, 8, 192 + index)]
  control_plane_subnet_cidrs = [for index, _ in local.azs : cidrsubnet(local.control_plane_cidr, 4, index)]
}

resource "aws_vpc" "rudder" {
  cidr_block           = var.vpc_cidr
  enable_dns_support   = true
  enable_dns_hostnames = true

  tags = {
    Name = var.network_name
  }
}

# Remove every rule from the VPC's default security group, so nothing that
# lands on it by accident is reachable or can reach out.
resource "aws_default_security_group" "rudder" {
  vpc_id = aws_vpc.rudder.id
}

resource "aws_internet_gateway" "rudder" {
  vpc_id = aws_vpc.rudder.id

  tags = {
    Name = "${var.cluster_name}-igw"
  }
}

# Public subnets hold only the internet-facing NLB that the ingress-nginx
# Service creates, and the NAT gateway. Nodes never receive public addresses.
resource "aws_subnet" "public" {
  count = length(local.azs)

  vpc_id                  = aws_vpc.rudder.id
  availability_zone       = local.azs[count.index]
  cidr_block              = local.public_subnet_cidrs[count.index]
  map_public_ip_on_launch = false

  tags = {
    Name                                        = "${var.cluster_name}-public-${local.azs[count.index]}"
    "kubernetes.io/role/elb"                    = "1"
    "kubernetes.io/cluster/${var.cluster_name}" = "shared"
  }
}

resource "aws_subnet" "nodes" {
  count = length(local.azs)

  vpc_id            = aws_vpc.rudder.id
  availability_zone = local.azs[count.index]
  cidr_block        = local.node_subnet_cidrs[count.index]

  tags = {
    Name                                        = "${var.cluster_name}-nodes-${local.azs[count.index]}"
    "kubernetes.io/role/internal-elb"           = "1"
    "kubernetes.io/cluster/${var.cluster_name}" = "shared"
  }
}

resource "aws_subnet" "control_plane" {
  count = length(local.azs)

  vpc_id            = aws_vpc.rudder.id
  availability_zone = local.azs[count.index]
  cidr_block        = local.control_plane_subnet_cidrs[count.index]

  tags = {
    Name = "${var.cluster_name}-control-plane-${local.azs[count.index]}"
  }
}

resource "aws_route_table" "public" {
  vpc_id = aws_vpc.rudder.id

  route {
    cidr_block = "0.0.0.0/0"
    gateway_id = aws_internet_gateway.rudder.id
  }

  tags = {
    Name = "${var.cluster_name}-public"
  }
}

resource "aws_route_table_association" "public" {
  count = length(local.azs)

  subnet_id      = aws_subnet.public[count.index].id
  route_table_id = aws_route_table.public.id
}

# Cost trade-off: ONE NAT gateway for the whole VPC, not one per AZ.
# A NAT gateway bills per hour (about $0.045-0.06 depending on the region)
# plus per GB processed, from create to delete, and its Elastic IP bills as a
# public IPv4 address. One gateway per AZ would triple the hourly charge. The
# price is availability: if the NAT gateway's AZ fails, nodes in the other AZs
# lose outbound internet access (image pulls from public registries, ACME,
# GitHub). AWS APIs that have a gateway endpoint (S3 below) are unaffected.
resource "aws_eip" "nat" {
  domain = "vpc"

  tags = {
    Name = "${var.cluster_name}-nat"
  }

  depends_on = [aws_internet_gateway.rudder]
}

resource "aws_nat_gateway" "rudder" {
  allocation_id = aws_eip.nat.id
  subnet_id     = aws_subnet.public[0].id

  tags = {
    Name = "${var.cluster_name}-nat"
  }

  depends_on = [aws_internet_gateway.rudder]
}

resource "aws_route_table" "private" {
  vpc_id = aws_vpc.rudder.id

  route {
    cidr_block     = "0.0.0.0/0"
    nat_gateway_id = aws_nat_gateway.rudder.id
  }

  tags = {
    Name = "${var.cluster_name}-private"
  }
}

resource "aws_route_table_association" "nodes" {
  count = length(local.azs)

  subnet_id      = aws_subnet.nodes[count.index].id
  route_table_id = aws_route_table.private.id
}

resource "aws_route_table_association" "control_plane" {
  count = length(local.azs)

  subnet_id      = aws_subnet.control_plane[count.index].id
  route_table_id = aws_route_table.private.id
}

# S3 gateway endpoints are free. Backups, WAL archiving and ECR image layers
# (stored in S3) then bypass the NAT gateway and its per-GB charge. Interface
# endpoints bill per hour per AZ and are deliberately not created.
resource "aws_vpc_endpoint" "s3" {
  vpc_id            = aws_vpc.rudder.id
  service_name      = "com.amazonaws.${var.region}.s3"
  vpc_endpoint_type = "Gateway"
  route_table_ids   = [aws_route_table.private.id]

  tags = {
    Name = "${var.cluster_name}-s3"
  }
}
