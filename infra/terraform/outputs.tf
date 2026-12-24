output "project_id" {
  value = var.project_id
}

output "enabled_observability_apis" {
  value = [for s in google_project_service.observability : s.service]
}

output "slo_breach_metric_name" {
  value = google_logging_metric.scada_gateway_slo_breach.name
}

output "finops_cost_metric_name" {
  value = google_logging_metric.scada_finops_token_cost.name
}
