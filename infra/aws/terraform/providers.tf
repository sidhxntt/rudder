provider "aws" {
  region = var.region

  # Every taggable resource carries these tags, so the leftovers check and the
  # billing console can attribute anything this root creates.
  default_tags {
    tags = {
      platform   = "rudder"
      managed-by = "terraform"
    }
  }
}
