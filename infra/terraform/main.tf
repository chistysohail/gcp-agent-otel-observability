terraform {
  required_version = ">= 1.6.0"

  required_providers {
    google = {
      source  = "hashicorp/google"
      version = "~> 6.0"
    }
  }
}

provider "google" {
  project = var.project_id
  region  = var.region
}

locals {
  observability_apis = toset([
    "telemetry.googleapis.com",
    "cloudtrace.googleapis.com",
    "logging.googleapis.com",
    "monitoring.googleapis.com",
  ])

  observability_roles = toset([
    "roles/telemetry.writer",
    "roles/cloudtrace.agent",
    "roles/logging.logWriter",
    "roles/monitoring.metricWriter",
  ])
}

resource "google_project_service" "observability" {
  for_each           = local.observability_apis
  project            = var.project_id
  service            = each.value
  disable_on_destroy = false
}

resource "google_project_iam_member" "observability_writers" {
  for_each = local.observability_roles
  project  = var.project_id
  role     = each.value
  member   = "serviceAccount:${var.deployer_service_account}"
}

resource "google_logging_metric" "scada_gateway_slo_breach" {
  name        = "scada_gateway_slo_breach_count"
  project     = var.project_id
  description = "Counts .NET 10 SCADA Gateway requests where slo.within_target=false"
  filter      = "jsonPayload.service=\"dotnet-scada-gateway\" AND jsonPayload.\"slo.within_target\"=false"

  metric_descriptor {
    metric_kind = "DELTA"
    value_type  = "INT64"
    unit        = "1"
  }

  depends_on = [google_project_service.observability]
}

resource "google_logging_metric" "scada_finops_token_cost" {
  name        = "scada_agent_finops_cost_usd"
  project     = var.project_id
  description = "Distribution of per-request Gemini LLM USD cost emitted by Python AI Agent"
  filter      = "jsonPayload.service=\"python-scada-ai-agent\" AND jsonPayload.\"finops.token_cost_usd\">=0"

  value_extractor = "EXTRACT(jsonPayload.\"finops.token_cost_usd\")"

  metric_descriptor {
    metric_kind = "DELTA"
    value_type  = "DISTRIBUTION"
    unit        = "USD"
  }

  bucket_options {
    exponential_buckets {
      num_finite_buckets = 16
      growth_factor      = 2.0
      scale              = 0.00001
    }
  }

  depends_on = [google_project_service.observability]
}

resource "google_monitoring_alert_policy" "slo_breach_alert" {
  project      = var.project_id
  display_name = "SCADA Polyglot Gateway Span Latency SLO Breach"
  combiner     = "OR"

  conditions {
    display_name = "Gateway SLO violations > 0 in 5m window"
    condition_threshold {
      filter          = "metric.type=\"logging.googleapis.com/user/${google_logging_metric.scada_gateway_slo_breach.name}\" AND resource.type=\"global\""
      comparison      = "COMPARISON_GT"
      threshold_value = 0
      duration        = "60s"

      aggregations {
        alignment_period   = "300s"
        per_series_aligner = "ALIGN_SUM"
      }
    }
  }

  documentation {
    content   = "SCADA Alarm Triage exceeded latency SLO (${var.gateway_slo_threshold_ms}ms). Inspect Cloud Trace for shared W3C trace_id across dotnet-scada-gateway and python-scada-ai-agent."
    mime_type = "text/markdown"
  }

  depends_on = [google_project_service.observability]
}

# Optional Cloud Run v2 services (disabled by default; cost guardrail max_instance_count = 2)
resource "google_cloud_run_v2_service" "python_ai_agent" {
  count    = var.deploy_cloud_run ? 1 : 0
  name     = "python-scada-ai-agent"
  location = var.region
  project  = var.project_id
  ingress  = "INGRESS_TRAFFIC_INTERNAL_ONLY"

  template {
    scaling {
      min_instance_count = 0
      max_instance_count = 2
    }

    service_account = var.deployer_service_account

    containers {
      image = var.agent_image

      env {
        name  = "AGENT_MODE"
        value = "live"
      }
      env {
        name  = "GEMINI_MODEL"
        value = "gemini-3.5-flash-lite"
      }
      env {
        name  = "GCP_PROJECT_ID"
        value = var.project_id
      }
      env {
        name  = "OTEL_ENABLE_GCP_TRACE"
        value = "true"
      }
      env {
        name = "GOOGLE_API_KEY"
        value_source {
          secret_key_ref {
            secret  = "google-api-key"
            version = "latest"
          }
        }
      }
    }
  }
}

resource "google_cloud_run_v2_service" "dotnet_scada_gateway" {
  count    = var.deploy_cloud_run ? 1 : 0
  name     = "dotnet-scada-gateway"
  location = var.region
  project  = var.project_id
  ingress  = "INGRESS_TRAFFIC_ALL"

  template {
    scaling {
      min_instance_count = 0
      max_instance_count = 2
    }

    service_account = var.deployer_service_account

    containers {
      image = var.gateway_image

      env {
        name  = "GCP_PROJECT_ID"
        value = var.project_id
      }
      env {
        name  = "PYTHON_AGENT_URL"
        value = google_cloud_run_v2_service.python_ai_agent[0].uri
      }
      env {
        name  = "OTEL_EXPORTER_OTLP_ENDPOINT"
        value = "https://telemetry.googleapis.com"
      }
    }
  }
}
