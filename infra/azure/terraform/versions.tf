terraform {
  required_version = ">= 1.8.0"

  # Initialise with the azurerm backend created by ../scripts/bootstrap-state.sh
  # (resource group, storage account, container and key are passed with
  # -backend-config at init). Keeping the backend configuration out of this
  # file lets a fresh subscription bootstrap the state account safely, and lets
  # CI run `terraform init -backend=false`.
  backend "azurerm" {}

  required_providers {
    azurerm = {
      source  = "hashicorp/azurerm"
      version = "~> 5.0"
    }
  }
}
