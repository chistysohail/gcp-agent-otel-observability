variable "project_id" {
  description = "GCP project ID for OpenTelemetry observability and Cloud Run deployment"
  type        = string
  default     = "project-05778878-b8ca-4804-b1f"
}

variable "region" {
  description = "GCP region"
  type        = string
  default     = "us-central1"
}

variable "deployer_service_account" {
  description = "Service account email granted observability writer roles"
  type        = string
  default     = "ai-agent-deployer@project-05778878-b8ca-4804-b1f.iam.gserviceaccount.com"
}

variable "deploy_cloud_run" {
  description = "Toggle optional Cloud Run v2 deployment (disabled by default to keep $0 idle spend)"
  type        = bool
  default     = false
}

variable "gateway_image" {
  description = "Container image URI for .NET 10 SCADA Gateway"
  type        = string
  default     = "us-central1-docker.pkg.dev/project-05778878-b8ca-4804-b1f/scada-otel/dotnet-scada-gateway:latest"
}

variable "agent_image" {
  description = "Container image URI for Python AI Triage Agent"
  type        = string
  default     = "us-central1-docker.pkg.dev/project-05778878-b8ca-4804-b1f/scada-otel/python-ai-agent:latest"
}

variable "gateway_slo_threshold_ms" {
  description = "Latency SLO alert threshold in milliseconds for scada.gateway.ingest"
  type        = number
  default     = 5000
}
