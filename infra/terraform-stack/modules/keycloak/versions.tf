terraform {
  required_version = ">= 1.11.0"

  required_providers {
    random = {
      source  = "hashicorp/random"
      version = "= 3.9.1"
    }
    aws = {
      source  = "hashicorp/aws"
      version = "= 6.74.0"
    }
  }
}
