#provider "oci" {
#tenancy_ocid     = "${var.tenancy_ocid}"
#user_ocid        = "${var.user_ocid}"
#fingerprint      = "${var.fingerprint}"
#private_key_path = "${var.private_key_path}"
#region           = "${var.region}"
#}

# Provider for resources that must be managed in the tenancy home region.
provider "oci" {
  alias  = "home"
  region = var.home_region
}
