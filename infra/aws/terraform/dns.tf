# Delegated public zone for Rudder application routes. ExternalDNS and
# cert-manager write only inside this zone (see identity.tf).
#
# force_destroy = false is a deletion guard: Terraform cannot delete the zone
# while ExternalDNS or cert-manager records remain in it.
#
# GCP's zone has DNSSEC on. Route 53 DNSSEC signing needs a customer-managed
# asymmetric KMS key in us-east-1 (billed monthly) and a DS record at the
# parent, so it is left off here and is a later, explicit decision.
resource "aws_route53_zone" "rudder" {
  name          = trimsuffix(var.dns_name, ".")
  comment       = "Delegated public DNS zone for Rudder application routes"
  force_destroy = false
}
