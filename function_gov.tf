# Temporary image-based Function support until code-only Functions are available in Gov Cloud.
variable "is_gov_cloud" {
  type        = bool
  description = "Mirror the published IAD Function image into the Gov tenancy instead of deploying a code archive."
  default     = false
}

variable "gov_function_source_image" {
  type        = string
  description = "Published amd64 Function image in the public IAD registry."
  default     = "iad.ocir.io/idxzjcdglx2s/hpc-stack-function-gov:3.4"

  validation {
    condition     = can(regex("^iad[.]ocir[.]io/.+", var.gov_function_source_image))
    error_message = "The Gov Function source image must be published in iad.ocir.io."
  }
}

variable "gov_ocir_username" {
  type        = string
  description = "Full OCIR login for the pre-created token's owner: namespace/username or namespace/domain/username."
  default     = ""
}

variable "gov_ocir_auth_token" {
  type        = string
  description = "Pre-created auth token for the user pushing the Function image into the Gov repository."
  sensitive   = true
  default     = ""
}

locals {
  gov_ocir_host       = "ocir.${var.region}.oci.oraclegovcloud.com"
  gov_repository_name = "${local.cluster_name}-registry"
  # A new source reference must produce a new destination image so Terraform updates the Function.
  gov_function_image = var.is_gov_cloud ? format(
    "%s/%s/%s:mirrored-%s",
    local.gov_ocir_host,
    local.ocir_namespace,
    oci_artifacts_container_repository.gov_function[0].display_name,
    substr(sha256(var.gov_function_source_image), 0, 16),
  ) : null
}

resource "oci_artifacts_container_repository" "gov_function" {
  count          = var.is_gov_cloud ? 1 : 0
  compartment_id = var.targetCompartment
  display_name   = local.gov_repository_name
  is_public      = false

  freeform_tags = {
    "cluster_name"    = local.cluster_name
    "controller_name" = "${local.cluster_name}-controller"
  }
}

resource "oci_identity_policy" "gov_function_repository" {
  provider       = oci.home
  count          = var.is_gov_cloud && var.create_policies ? 1 : 0
  compartment_id = var.targetCompartment
  name           = "slurm-${local.cluster_name}-function-repository-policy"
  description    = "Allow Functions to read the Gov stack's private container repository."
  statements = [
    "Allow service FaaS to read repos in compartment id ${var.targetCompartment} where target.repo.name = '${local.gov_repository_name}'",
  ]

  lifecycle {
    ignore_changes = [defined_tags]
  }
}

resource "null_resource" "gov_function_image" {
  count = var.is_gov_cloud ? 1 : 0
  triggers = {
    source_image  = var.gov_function_source_image
    repository_id = oci_artifacts_container_repository.gov_function[0].id
    target_image  = local.gov_function_image
  }

  lifecycle {
    precondition {
      condition     = trimspace(var.gov_ocir_username) != "" && trimspace(var.gov_ocir_auth_token) != ""
      error_message = "Gov Cloud requires gov_ocir_username and a pre-created gov_ocir_auth_token."
    }
  }

  provisioner "local-exec" {
    interpreter = ["/bin/bash", "-c"]
    environment = {
      OCIR_HOST       = local.gov_ocir_host
      OCIR_USERNAME   = var.gov_ocir_username
      OCIR_AUTH_TOKEN = var.gov_ocir_auth_token
      SOURCE_IMAGE    = self.triggers.source_image
      TARGET_IMAGE    = self.triggers.target_image
    }
    command = <<-EOT
      set -euo pipefail
      command -v podman >/dev/null || { echo "Podman is required to mirror the Gov Function image." >&2; exit 1; }

      registry_auth_dir=$(mktemp -d)
      trap 'rm -rf "$registry_auth_dir"' EXIT
      authfile="$registry_auth_dir/auth.json"

      printf '%s' "$OCIR_AUTH_TOKEN" | podman login \
        --authfile "$authfile" \
        --username "$OCIR_USERNAME" \
        --password-stdin "$OCIR_HOST"
      podman pull --authfile "$authfile" --platform linux/amd64 "$SOURCE_IMAGE"
      podman tag "$SOURCE_IMAGE" "$TARGET_IMAGE"
      podman push --authfile "$authfile" "$TARGET_IMAGE"
    EOT
  }
}
