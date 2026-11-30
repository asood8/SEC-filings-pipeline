# Records that existed before Terraform managed them, taken over in place.

# Cloudflare Email Routing made the domain's SPF record when contact@ forwarding was set up. A
# domain may have only one, and email alerts add Oracle to it, so Terraform owns it from the apply
# that turns email alerts on (modules/cloudflare, "Email authentication"). Importing a record
# already in the state does nothing.
import {
  for_each = var.cloudflare_spf_import_id == null ? toset([]) : toset([var.cloudflare_spf_import_id])

  to = module.cloudflare.cloudflare_dns_record.spf[0]
  id = each.value
}
