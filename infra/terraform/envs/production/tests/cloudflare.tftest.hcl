# Tests of modules/cloudflare against a mock provider (no account, no credentials, nothing
# created): the tunnel's routing, the DNS records, the R2 buckets, and the Pages build.

mock_provider "cloudflare" {
  mock_data "cloudflare_zone" {
    defaults = {
      id = "0123456789abcdef0123456789abcdef"
    }
  }
}

variables {
  account_id = "fedcba9876543210fedcba9876543210"
  zone_name  = "example.com"
}

run "the_tunnel_routes_the_api_hostname_to_the_api_service" {
  command = plan

  module {
    source = "../../modules/cloudflare"
  }

  assert {
    condition     = cloudflare_zero_trust_tunnel_cloudflared.api.config_src == "cloudflare"
    error_message = "The tunnel must be remotely managed, so cloudflared needs only its token."
  }

  assert {
    condition     = cloudflare_zero_trust_tunnel_cloudflared_config.api.config.ingress[0].hostname == "api.example.com"
    error_message = "The first ingress rule must match the API hostname."
  }

  assert {
    # deploy/k8s/base/api.yaml: Service api, port 8000, in the filings namespace.
    condition     = cloudflare_zero_trust_tunnel_cloudflared_config.api.config.ingress[0].service == "http://api.filings.svc.cluster.local:8000"
    error_message = "The API hostname must reach the api Service on port 8000 in the filings namespace."
  }

  assert {
    condition     = cloudflare_zero_trust_tunnel_cloudflared_config.api.config.ingress[1].service == "http_status:404"
    error_message = "Everything else must get a 404 (cloudflared requires a catch-all rule)."
  }

  assert {
    condition     = cloudflare_dns_record.api[0].name == "api.example.com" && cloudflare_dns_record.api[0].type == "CNAME" && cloudflare_dns_record.api[0].proxied
    error_message = "The API hostname must be a proxied CNAME to the tunnel."
  }

  assert {
    condition     = output.api_url == "https://api.example.com" && output.web_url == "https://app.example.com"
    error_message = "The public URLs should follow the subdomain variables."
  }
}

run "the_bare_domain_redirects_to_the_website" {
  command = plan

  module {
    source = "../../modules/cloudflare"
  }

  variables {
    web_subdomain = "www"
  }

  assert {
    condition     = cloudflare_dns_record.apex[0].name == "example.com" && cloudflare_dns_record.apex[0].proxied && cloudflare_dns_record.apex[0].content == "100::"
    error_message = "The bare domain needs a proxied placeholder record for the redirect to answer on."
  }

  assert {
    condition = (
      cloudflare_ruleset.apex_redirect[0].phase == "http_request_dynamic_redirect"
      && cloudflare_ruleset.apex_redirect[0].rules[0].expression == "(http.host eq \"example.com\")"
      && cloudflare_ruleset.apex_redirect[0].rules[0].action_parameters.from_value.target_url.expression == "concat(\"https://www.example.com\", http.request.uri.path)"
      && cloudflare_ruleset.apex_redirect[0].rules[0].action_parameters.from_value.status_code == 301
      && cloudflare_ruleset.apex_redirect[0].rules[0].action_parameters.from_value.preserve_query_string
    )
    error_message = "example.com/<path>?<query> must redirect permanently to https://www.example.com/<path>?<query>."
  }
}

run "without_a_domain_only_the_tunnel_and_the_buckets_are_made" {
  command = plan

  module {
    source = "../../modules/cloudflare"
  }

  variables {
    zone_name = null
  }

  assert {
    condition     = length(data.cloudflare_zone.main) == 0 && length(cloudflare_dns_record.api) == 0 && length(cloudflare_dns_record.web) == 0 && length(cloudflare_ruleset.apex_redirect) == 0
    error_message = "Without a domain, no zone is looked up and no DNS records are made."
  }

  assert {
    condition     = length(cloudflare_pages_project.web) == 0 && length(cloudflare_pages_domain.web) == 0
    error_message = "Without a domain, the website waits: it would have no API to call."
  }

  assert {
    condition = (
      length(cloudflare_zero_trust_tunnel_cloudflared_config.api.config.ingress) == 1
      && cloudflare_zero_trust_tunnel_cloudflared_config.api.config.ingress[0].service == "http_status:404"
    )
    error_message = "Without a domain, the tunnel exists but serves only the catch-all 404."
  }

  assert {
    condition     = output.api_url == null && output.web_url == null && output.pages_dev_url == null
    error_message = "Without a domain there are no public URLs."
  }

  assert {
    condition     = cloudflare_r2_bucket.raw.name == "filings-raw" && cloudflare_r2_bucket.backups.name == "filings-backups"
    error_message = "The R2 buckets don't depend on the domain."
  }
}

run "r2_buckets_are_free_standard_buckets_and_backups_expire" {
  command = plan

  module {
    source = "../../modules/cloudflare"
  }

  assert {
    # Names used by deploy/k8s/base/config.env (OBJECT_STORE_S3_BUCKET, BACKUP_S3_BUCKET).
    condition     = cloudflare_r2_bucket.raw.name == "filings-raw" && cloudflare_r2_bucket.backups.name == "filings-backups"
    error_message = "Bucket names must match the cluster's configuration."
  }

  assert {
    condition     = cloudflare_r2_bucket.raw.storage_class == "Standard" && cloudflare_r2_bucket.backups.storage_class == "Standard"
    error_message = "Only the Standard storage class is in R2's free tier."
  }

  assert {
    condition     = cloudflare_r2_bucket_lifecycle.backups.rules[0].delete_objects_transition.condition.max_age == 30 * 86400
    error_message = "Backups should expire after 30 days by default."
  }

  assert {
    condition     = cloudflare_r2_bucket_lifecycle.raw.bucket_name == "filings-raw" && cloudflare_r2_bucket_lifecycle.raw.rules[0].delete_objects_transition.condition.max_age == 180 * 86400
    error_message = "Raw filings should expire after half a year by default, like their parsed copies in MongoDB."
  }

  assert {
    condition     = output.r2_endpoint_url == "https://fedcba9876543210fedcba9876543210.r2.cloudflarestorage.com"
    error_message = "The S3 endpoint is per account."
  }
}

run "pages_builds_web_from_github_with_the_public_settings" {
  command = plan

  module {
    source = "../../modules/cloudflare"
  }

  variables {
    google_client_id = "1234567890-abc.apps.googleusercontent.com"
  }

  assert {
    condition = (
      cloudflare_pages_project.web[0].build_config.root_dir == "web" &&
      cloudflare_pages_project.web[0].build_config.build_command == "npm ci && npm run build" &&
      cloudflare_pages_project.web[0].build_config.destination_dir == "dist"
    )
    error_message = "Pages must build web/ with npm ci && npm run build into web/dist."
  }

  assert {
    condition     = cloudflare_pages_project.web[0].deployment_configs.production.env_vars["VITE_API_BASE_URL"].value == "https://api.example.com"
    error_message = "The website must call the API on its public hostname."
  }

  assert {
    condition     = cloudflare_pages_project.web[0].deployment_configs.production.env_vars["GOOGLE_CLIENT_ID"].value == "1234567890-abc.apps.googleusercontent.com"
    error_message = "The Google client ID must reach the build."
  }

  assert {
    condition     = cloudflare_pages_project.web[0].source.type == "github" && cloudflare_pages_project.web[0].source.config.path_includes == tolist(["*"])
    error_message = "Pages should build from GitHub, only when web/ changes."
  }

  assert {
    condition     = cloudflare_pages_project.web[0].source.config.preview_deployment_setting == "none"
    error_message = "Preview builds are off by default, to save the free plan's builds."
  }

  assert {
    condition     = cloudflare_pages_domain.web[0].name == "app.example.com"
    error_message = "The website is served on app.<domain>, beside the API (ADR-0013's cookie)."
  }
}

run "sign_in_is_left_out_of_the_build_until_a_client_id_is_set" {
  command = plan

  module {
    source = "../../modules/cloudflare"
  }

  assert {
    condition     = !contains(keys(cloudflare_pages_project.web[0].deployment_configs.production.env_vars), "GOOGLE_CLIENT_ID")
    error_message = "An empty GOOGLE_CLIENT_ID should not be sent to Pages."
  }
}

run "direct_upload_project_without_github" {
  command = plan

  module {
    source = "../../modules/cloudflare"
  }

  variables {
    pages_github_integration = false
  }

  assert {
    condition     = cloudflare_pages_project.web[0].source == null
    error_message = "Without the GitHub integration, the project has no source."
  }
}

# --- Refused configurations --------------------------------------------------------------------

run "refuses_infrequent_access_storage" {
  command = plan

  module {
    source = "../../modules/cloudflare"
  }

  variables {
    r2_storage_class = "InfrequentAccess"
  }

  expect_failures = [var.r2_storage_class]
}

run "refuses_unbounded_backup_retention" {
  command = plan

  module {
    source = "../../modules/cloudflare"
  }

  variables {
    backup_retention_days = 3650
  }

  expect_failures = [var.backup_retention_days]
}

run "refuses_unbounded_raw_retention" {
  command = plan

  module {
    source = "../../modules/cloudflare"
  }

  variables {
    raw_retention_days = 3650
  }

  expect_failures = [var.raw_retention_days]
}

run "refuses_a_malformed_domain" {
  command = plan

  module {
    source = "../../modules/cloudflare"
  }

  variables {
    zone_name = "https://example.com"
  }

  expect_failures = [var.zone_name]
}

run "email_authentication_records" {
  command = plan

  module {
    source = "../../modules/cloudflare"
  }

  variables {
    spf_includes = ["_spf.mx.cloudflare.net", "rp.oracleemaildelivery.com"]
    dkim_record = {
      name  = "example-iad-20261130._domainkey.example.com." # as Oracle gives it
      value = "example-iad-20261130.example.com.dkim.iad1.oracleemaildelivery.com"
    }
    dmarc_policy = "none"
  }

  assert {
    condition     = cloudflare_dns_record.spf[0].name == "example.com" && cloudflare_dns_record.spf[0].content == "\"v=spf1 include:_spf.mx.cloudflare.net include:rp.oracleemaildelivery.com ~all\""
    error_message = "One SPF record on the domain must list every sender, quoted as Cloudflare stores TXT records."
  }

  assert {
    condition     = cloudflare_dns_record.dkim[0].type == "CNAME" && !cloudflare_dns_record.dkim[0].proxied
    error_message = "The DKIM CNAME must be DNS only: mail providers resolve the key through it."
  }

  assert {
    condition     = cloudflare_dns_record.dkim[0].name == "example-iad-20261130._domainkey.example.com"
    error_message = "The DKIM name without Oracle's trailing dot, as Cloudflare stores it (or every plan rewrites it)."
  }

  assert {
    condition     = cloudflare_dns_record.dmarc[0].name == "_dmarc.example.com" && cloudflare_dns_record.dmarc[0].content == "\"v=DMARC1; p=none\""
    error_message = "DMARC lives at _dmarc.<domain>."
  }
}

run "no_email_records_by_default" {
  command = plan

  module {
    source = "../../modules/cloudflare"
  }

  assert {
    condition     = length(cloudflare_dns_record.spf) == 0 && length(cloudflare_dns_record.dkim) == 0 && length(cloudflare_dns_record.dmarc) == 0
    error_message = "Without email settings the module leaves SPF, DKIM and DMARC alone."
  }
}

run "refuses_an_unknown_dmarc_policy" {
  command = plan

  module {
    source = "../../modules/cloudflare"
  }

  variables {
    dmarc_policy = "monitor"
  }

  expect_failures = [var.dmarc_policy]
}
