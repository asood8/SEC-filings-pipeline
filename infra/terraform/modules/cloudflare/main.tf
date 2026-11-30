# Cloudflare, free plan: the tunnel that publishes the API, the DNS records, the R2 buckets, and
# the Pages project for the website.
#
# Left to a person in the dashboard, because each is an account action rather than configuration
# (infra/terraform/README.md, "Accounts and credentials"):
# - Adding the domain to Cloudflare and pointing its nameservers at Cloudflare.
# - Enabling R2 on the account (accepting its terms; Cloudflare asks for a payment method even
#   for the free tier, which is a decision for the user).
# - Creating R2 API tokens (S3 access keys) for the services, scoped to one bucket each.
# - Installing the Cloudflare Pages GitHub app on the repository, before the first apply.

locals {
  # Without a domain (zone_name null) only the account-level pieces exist: the tunnel, serving
  # nothing yet, and the R2 buckets. The DNS records and the website wait for the domain: the
  # site would have no API to call, and sign-in needs both on one domain (ADR-0013).
  has_domain   = var.zone_name != null
  api_hostname = local.has_domain ? "${var.api_subdomain}.${var.zone_name}" : null
  web_hostname = local.has_domain ? "${var.web_subdomain}.${var.zone_name}" : null
  api_url      = local.has_domain ? "https://${local.api_hostname}" : null
  web_url      = local.has_domain ? "https://${local.web_hostname}" : null

  # The api Service, reached by cloudflared from inside the cluster. Plain HTTP is fine: the hop
  # never leaves the node, and Cloudflare terminates TLS for visitors.
  api_service_url = "http://${var.api_service_name}.${var.api_namespace}.svc.cluster.local:${var.api_port}"

  # The website's build settings. Vite reads VITE_* and GOOGLE_CLIENT_ID at build time
  # (web/vite.config.ts) and bakes them into the static files, so only public values belong here.
  # GOOGLE_CLIENT_ID is left out while empty, which builds the site with sign-in switched off.
  pages_env_vars = merge(
    {
      VITE_API_BASE_URL = { type = "plain_text", value = local.api_url }
      NODE_VERSION      = { type = "plain_text", value = var.node_version }
    },
    var.google_client_id == "" ? {} : {
      GOOGLE_CLIENT_ID = { type = "plain_text", value = var.google_client_id }
    },
  )
}

data "cloudflare_zone" "main" {
  count = local.has_domain ? 1 : 0

  filter = {
    name = var.zone_name
  }
}

# --- Tunnel: https://api.<zone> -> the api Service --------------------------------------------

# A remotely managed tunnel: its routing lives at Cloudflare (the config resource below), and the
# cloudflared Deployment (deploy/k8s/base/cloudflared.yaml) only needs the tunnel token. Its
# connections are outbound, so the VM opens no ports.
resource "cloudflare_zero_trust_tunnel_cloudflared" "api" {
  account_id = var.account_id
  name       = var.tunnel_name
  config_src = "cloudflare"
}

resource "cloudflare_zero_trust_tunnel_cloudflared_config" "api" {
  account_id = var.account_id
  tunnel_id  = cloudflare_zero_trust_tunnel_cloudflared.api.id

  config = {
    # Without a domain, only the catch-all: cloudflared runs, but nothing is public yet.
    ingress = slice([
      {
        hostname = local.api_hostname
        service  = local.api_service_url
      },
      # cloudflared requires a final catch-all rule: anything else gets a 404.
      {
        hostname = null
        service  = "http_status:404"
      },
    ], local.has_domain ? 0 : 1, 2)
  }
}

# The token the cloudflared pods run with (TUNNEL_TOKEN in the cloudflared Secret).
data "cloudflare_zero_trust_tunnel_cloudflared_token" "api" {
  account_id = var.account_id
  tunnel_id  = cloudflare_zero_trust_tunnel_cloudflared.api.id
}

resource "cloudflare_dns_record" "api" {
  count = local.has_domain ? 1 : 0

  zone_id = data.cloudflare_zone.main[0].id
  name    = local.api_hostname
  type    = "CNAME"
  content = "${cloudflare_zero_trust_tunnel_cloudflared.api.id}.cfargotunnel.com"
  proxied = true # required for a tunnel: the record only works through Cloudflare's proxy
  ttl     = 1    # "automatic", the only TTL for proxied records
  comment = "Cloudflare Tunnel to the filings API (Terraform)"
}

# --- R2: raw filings and Postgres backups -----------------------------------------------------

resource "cloudflare_r2_bucket" "raw" {
  account_id    = var.account_id
  name          = var.r2_raw_bucket_name
  location      = var.r2_location
  storage_class = var.r2_storage_class
}

resource "cloudflare_r2_bucket" "backups" {
  account_id    = var.account_id
  name          = var.r2_backup_bucket_name
  location      = var.r2_location
  storage_class = var.r2_storage_class
}

# Raw filings expire after raw_retention_days (half a year), as their parsed copies do in MongoDB, so
# storage stays bounded however long the project runs: within that time a filing can be parsed
# again without asking SEC; after it, the site keeps everything it shows (in Postgres) and links
# the original on EDGAR.
resource "cloudflare_r2_bucket_lifecycle" "raw" {
  account_id  = var.account_id
  bucket_name = cloudflare_r2_bucket.raw.name

  rules = [
    {
      id         = "expire-raw-filings"
      enabled    = true
      conditions = { prefix = "" }
      delete_objects_transition = {
        condition = {
          type    = "Age"
          max_age = var.raw_retention_days * 24 * 60 * 60 # seconds
        }
      }
      abort_multipart_uploads_transition = {
        condition = {
          type    = "Age"
          max_age = 7 * 24 * 60 * 60
        }
      }
    },
  ]
}

# Backups expire after backup_retention_days, which keeps storage bounded and inside the free
# tier.
resource "cloudflare_r2_bucket_lifecycle" "backups" {
  account_id  = var.account_id
  bucket_name = cloudflare_r2_bucket.backups.name

  rules = [
    {
      id         = "expire-backups"
      enabled    = true
      conditions = { prefix = "" }
      delete_objects_transition = {
        condition = {
          type    = "Age"
          max_age = var.backup_retention_days * 24 * 60 * 60 # seconds
        }
      }
      # Clean up uploads that were interrupted halfway, which are billed as storage too.
      abort_multipart_uploads_transition = {
        condition = {
          type    = "Age"
          max_age = 7 * 24 * 60 * 60
        }
      }
    },
  ]
}

# --- Pages: the website ----------------------------------------------------------------------

resource "cloudflare_pages_project" "web" {
  count = local.has_domain ? 1 : 0

  account_id        = var.account_id
  name              = var.pages_project_name
  production_branch = var.production_branch

  build_config = {
    root_dir        = "web"
    build_command   = "npm ci && npm run build"
    destination_dir = "dist" # web/dist
    build_caching   = true
  }

  deployment_configs = {
    production = { env_vars = local.pages_env_vars }
    preview    = { env_vars = local.pages_env_vars }
  }

  source = var.pages_github_integration ? {
    type = "github"
    config = {
      owner                          = var.github_owner
      repo_name                      = var.github_repo
      production_branch              = var.production_branch
      production_deployments_enabled = true
      preview_deployment_setting     = var.pages_preview_deployments ? "all" : "none"
      pr_comments_enabled            = var.pages_preview_deployments
      # Every push to the production branch builds. A filter of web/** skipped every Git build
      # after the launch (2026-11-14), even those that changed web/, apparently because the
      # paths are matched under root_dir. About 70 pushes a month, well inside the free 500;
      # other branches don't build (preview_deployment_setting).
      path_includes = ["*"]
    }
  } : null
}

# The website on https://app.<zone>: Pages issues the certificate once the CNAME below resolves.
resource "cloudflare_pages_domain" "web" {
  count = local.has_domain ? 1 : 0

  account_id   = var.account_id
  project_name = cloudflare_pages_project.web[0].name
  name         = local.web_hostname
}

resource "cloudflare_dns_record" "web" {
  count = local.has_domain ? 1 : 0

  zone_id = data.cloudflare_zone.main[0].id
  name    = local.web_hostname
  type    = "CNAME"
  content = cloudflare_pages_project.web[0].subdomain
  proxied = true
  ttl     = 1
  comment = "Cloudflare Pages: the filings website (Terraform)"
}

# --- Email authentication -----------------------------------------------------------------------
# Mail providers trust email alerts from the domain when its DNS says who may send for it. One SPF
# record lists every sender: Cloudflare Email Routing's (contact@ forwarding, which made the
# record first; it was imported, envs/production) and Oracle Email Delivery's. A second SPF
# record would make both invalid. The DKIM CNAME points at the key Oracle signs with. DMARC tells
# providers the domain checks both; "none" only asks them to apply their own judgement.

resource "cloudflare_dns_record" "spf" {
  count = local.has_domain && length(var.spf_includes) > 0 ? 1 : 0

  zone_id = data.cloudflare_zone.main[0].id
  name    = var.zone_name
  type    = "TXT"
  content = "\"v=spf1 ${join(" ", [for host in var.spf_includes : "include:${host}"])} ~all\""
  ttl     = 1
  comment = "SPF: who may send email for the domain (Terraform)"
}

resource "cloudflare_dns_record" "dkim" {
  count = local.has_domain && var.dkim_record != null ? 1 : 0

  zone_id = data.cloudflare_zone.main[0].id
  name    = trimsuffix(var.dkim_record.name, ".") # Oracle's ends in a dot; Cloudflare stores none
  type    = "CNAME"
  content = var.dkim_record.value
  proxied = false # DNS only: mail providers look the key up through it
  ttl     = 1
  comment = "DKIM: Oracle Email Delivery's signing key (Terraform)"
}

resource "cloudflare_dns_record" "dmarc" {
  count = local.has_domain && var.dmarc_policy != null ? 1 : 0

  zone_id = data.cloudflare_zone.main[0].id
  name    = "_dmarc.${var.zone_name}"
  type    = "TXT"
  content = "\"v=DMARC1; p=${var.dmarc_policy}\""
  ttl     = 1
  comment = "DMARC (Terraform)"
}

# --- The bare domain ------------------------------------------------------------------------------
# People type filingwire.app without the www. A redirect rule (free plan: up to 10) answers at
# Cloudflare's edge, so the record it hangs on points nowhere: 100:: is the discard prefix,
# Cloudflare's documented placeholder for a proxied hostname that only redirects.
locals {
  apex_redirect = local.has_domain && var.redirect_apex_to_web
}

resource "cloudflare_dns_record" "apex" {
  count = local.apex_redirect ? 1 : 0

  zone_id = data.cloudflare_zone.main[0].id
  name    = var.zone_name
  type    = "AAAA"
  content = "100::"
  proxied = true
  ttl     = 1
  comment = "Placeholder for the redirect to the website (Terraform)"
}

resource "cloudflare_ruleset" "apex_redirect" {
  count = local.apex_redirect ? 1 : 0

  zone_id     = data.cloudflare_zone.main[0].id
  name        = "Redirects"
  description = "The bare domain to the website (Terraform)"
  kind        = "zone"
  phase       = "http_request_dynamic_redirect"

  rules = [{
    description = "${var.zone_name} to ${local.web_hostname}, keeping the path and query"
    expression  = "(http.host eq \"${var.zone_name}\")"
    action      = "redirect"
    action_parameters = {
      from_value = {
        status_code           = 301
        preserve_query_string = true
        target_url = {
          expression = "concat(\"${local.web_url}\", http.request.uri.path)"
        }
      }
    }
    enabled = true
  }]
}
