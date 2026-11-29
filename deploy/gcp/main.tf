terraform {
  required_providers {
    google = {
      source  = "hashicorp/google"
      version = "~> 5.0"
    }
  }
}

variable "project_id" {
  description = "GCP Project ID"
  type        = string
}

variable "region" {
  description = "GCP Region"
  type        = string
  default     = "us-central1"
}

variable "allow_public_access" {
  description = "Grant allUsers the Cloud Run invoker role. The app then relies on its own token check. When false, send the Cloud Run IAM token in X-Serverless-Authorization so that Authorization carries the application token."
  type        = bool
  default     = false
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

provider "google" {
  project = var.project_id
  region  = var.region
}

# Enable required APIs
resource "google_project_service" "run_api" {
  service            = "run.googleapis.com"
  disable_on_destroy = false
}

resource "google_project_service" "artifact_registry_api" {
  service            = "artifactregistry.googleapis.com"
  disable_on_destroy = false
}

# Create an Artifact Registry repository for the Docker image
resource "google_artifact_registry_repository" "repo" {
  location      = var.region
  repository_id = "${var.app_name}-repo"
  description   = "Docker repository for Retail Intel Agentic Demo"
  format        = "DOCKER"
  depends_on    = [google_project_service.artifact_registry_api]
}

# Define the Cloud Run Service
resource "google_cloud_run_v2_service" "default" {
  name     = var.app_name
  location = var.region
  ingress  = "INGRESS_TRAFFIC_ALL"

  template {
    # SQLite is shared by processes on one machine only.
    scaling {
      max_instance_count = 1
    }

    containers {
      image = "${var.region}-docker.pkg.dev/${var.project_id}/${google_artifact_registry_repository.repo.repository_id}/${var.app_name}:latest"
      
      dynamic "env" {
        for_each = {
          APP_ENV       = "production"
          AUTH_MODE     = "oidc"
          OIDC_ISSUER   = var.oidc_issuer
          OIDC_AUDIENCE = var.oidc_audience
          OIDC_JWKS_URL = var.oidc_jwks_url
          OBSERVATION_DB_PATH = var.observation_db_path
        }
        content {
          name  = env.key
          value = env.value
        }
      }
      
      resources {
        limits = {
          cpu    = "2"
          memory = "2048Mi"
        }
      }
    }
  }

  depends_on = [google_project_service.run_api]
}

# Optional public access (off by default; see variable description)
resource "google_cloud_run_service_iam_member" "public" {
  count    = var.allow_public_access ? 1 : 0
  location = google_cloud_run_v2_service.default.location
  project  = google_cloud_run_v2_service.default.project
  service  = google_cloud_run_v2_service.default.name
  role     = "roles/run.invoker"
  member   = "allUsers"
}

output "service_url" {
  value       = google_cloud_run_v2_service.default.uri
  description = "The public URL of the Cloud Run service."
}
