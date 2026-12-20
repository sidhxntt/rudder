# The control-plane image repository. Tags are immutable: the bootstrap
# deploys only an @sha256 digest, and a tag must never move under it.
# force_delete = false is a deletion guard: Terraform cannot delete the
# repository while it still holds images.
#
# Per-service customer repositories (rudder/<service_id>) are not declared
# here. The control plane creates them on first build with
# ecr:CreateRepository (see the runtime role in identity.tf), so a teardown
# must delete them explicitly; scripts/aws-leftovers.sh lists them.
resource "aws_ecr_repository" "control_plane" {
  name                 = "rudder/control-plane"
  image_tag_mutability = "IMMUTABLE"
  force_delete         = false

  image_scanning_configuration {
    scan_on_push = true
  }

  encryption_configuration {
    encryption_type = "AES256"
  }
}

# Untagged images are never referenced by a release (releases pin a tagged
# push by digest), so expire them to bound storage cost.
resource "aws_ecr_lifecycle_policy" "control_plane" {
  repository = aws_ecr_repository.control_plane.name

  policy = jsonencode({
    rules = [
      {
        rulePriority = 1
        description  = "Expire untagged images after 14 days"
        selection = {
          tagStatus   = "untagged"
          countType   = "sinceImagePushed"
          countUnit   = "days"
          countNumber = 14
        }
        action = {
          type = "expire"
        }
      },
    ]
  })
}

# Basic scanning (free) on push for every Rudder repository, including the
# per-service repositories the control plane creates at run time.
resource "aws_ecr_registry_scanning_configuration" "rudder" {
  scan_type = "BASIC"

  rule {
    scan_frequency = "SCAN_ON_PUSH"

    repository_filter {
      filter      = "rudder/*"
      filter_type = "WILDCARD"
    }
  }
}
