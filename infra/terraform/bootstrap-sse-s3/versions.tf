terraform {
  required_version = "= 1.17.2"

  backend "local" {
    path = "bootstrap-sse-s3.tfstate"
  }

  required_providers {
    aws = {
      source  = "hashicorp/aws"
      version = "= 6.74.0"
    }
  }
}

provider "aws" {
  region = var.aws_region

  # Fail closed before managing resources in an unexpected account.
  allowed_account_ids = [var.aws_account_id]

  default_tags {
    tags = var.tags
  }
}
