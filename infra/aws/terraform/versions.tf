terraform {
  required_version = ">= 1.8.0"

  # Initialise with the versioned S3 state bucket created by
  # ../scripts/bootstrap-state.sh. The backend values (bucket, key, region and
  # use_lockfile) are passed at `terraform init` with -backend-config, so a
  # fresh account can bootstrap that bucket first. use_lockfile is deliberately
  # not set here: CI validates this root with Terraform 1.9.8 and
  # `init -backend=false`, and the owner opts into S3-native locking at init.
  backend "s3" {}

  required_providers {
    aws = {
      source = "hashicorp/aws"
      # 6.9.0 is the first release whose aws_eks_cluster accepts
      # deletion_protection (terraform-provider-aws CHANGELOG, 6.9.0,
      # August 14, 2025, #43779). Stay on the 6.x major.
      version = "~> 6.9"
    }
  }
}
