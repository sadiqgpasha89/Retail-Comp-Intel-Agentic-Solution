terraform {
  required_providers {
    aws = {
      source  = "hashicorp/aws"
      version = "~> 5.0"
    }
  }
}

variable "region" {
  description = "AWS Region"
  type        = string
  default     = "us-east-1"
}

variable "oidc_issuer" {
  description = "Issuer of the identity provider that signs API tokens"
  type        = string
}

variable "oidc_audience" {
  description = "Audience that API tokens must carry"
  type        = string
}

variable "oidc_jwks_url" {
  description = "HTTPS URL of the provider's signing keys (JWKS)"
  type        = string
}

variable "observation_db_path" {
  description = "Database file. It must be on durable storage that supports SQLite locks. A path on the container disk loses all records when the instance is replaced."
  type        = string
}

variable "app_name" {
  description = "Application Name"
  type        = string
  default     = "retail-intel-agentic"
}

provider "aws" {
  region = var.region
}

# Create an Elastic Container Registry (ECR) for the Docker image
resource "aws_ecr_repository" "repo" {
  name                 = var.app_name
  image_tag_mutability = "MUTABLE"

  image_scanning_configuration {
    scan_on_push = true
  }
}

# IAM Role for App Runner to pull from ECR
resource "aws_iam_role" "apprunner_access_role" {
  name = "${var.app_name}-apprunner-role"

  assume_role_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Action = "sts:AssumeRole"
        Effect = "Allow"
        Principal = {
          Service = "build.apprunner.amazonaws.com"
        }
      },
    ]
  })
}

resource "aws_iam_role_policy_attachment" "apprunner_ecr_access" {
  role       = aws_iam_role.apprunner_access_role.name
  policy_arn = "arn:aws:iam::aws:policy/service-role/AWSAppRunnerServicePolicyForECRAccess"
}

# Wait for image push (Handled externally via deploy.sh)
# The App Runner service assumes the image is already pushed to ECR before apply

# SQLite is shared by processes on one machine only.
resource "aws_apprunner_auto_scaling_configuration_version" "single" {
  auto_scaling_configuration_name = "single-instance"
  min_size                        = 1
  max_size                        = 1
}

resource "aws_apprunner_service" "default" {
  service_name                   = var.app_name
  auto_scaling_configuration_arn = aws_apprunner_auto_scaling_configuration_version.single.arn

  source_configuration {
    image_repository {
      image_configuration {
        port = "8000"
        runtime_environment_variables = {
          APP_ENV       = "production"
          AUTH_MODE     = "oidc"
          OIDC_ISSUER   = var.oidc_issuer
          OIDC_AUDIENCE = var.oidc_audience
          OIDC_JWKS_URL = var.oidc_jwks_url
          OBSERVATION_DB_PATH = var.observation_db_path
        }
      }
      image_identifier      = "${aws_ecr_repository.repo.repository_url}:latest"
      image_repository_type = "ECR"
    }
    authentication_configuration {
      access_role_arn = aws_iam_role.apprunner_access_role.arn
    }
  }
  
  instance_configuration {
    cpu    = "1024"
    memory = "2048"
  }
}

output "service_url" {
  value       = aws_apprunner_service.default.service_url
  description = "The public URL of the App Runner service."
}
