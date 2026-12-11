data "external" "stack_source" {
  count   = startswith(local.stack_source_manifest.source.revision, "$Format:") ? 1 : 0
  program = ["bash", "${path.module}/terraform/stack_source.sh", abspath(path.module)]
}

locals {
  stack_source_manifest = yamldecode(file("${path.module}/etc/manifest.yaml"))
  stack_source          = startswith(local.stack_source_manifest.source.revision, "$Format:") ? data.external.stack_source[0].result : local.stack_source_manifest.source
  stack_source_commit   = try(regex("^[0-9a-f]{40}$", local.stack_source.revision), null)
  stack_release_tag     = try(regex("^v[0-9]+\\.[0-9]+\\.[0-9]+$", local.stack_source.describe), null)

  stack_manifest = {
    schema_version = 1
    deployed_at    = timestamp()
    version = try(
      local.stack_source_manifest.version,
      local.stack_source_commit == null ? null : (
        local.stack_release_tag == "v${local.stack_source_manifest.base_version}" ? local.stack_source_manifest.base_version :
        "${local.stack_source_manifest.base_version}+${substr(local.stack_source_commit, 0, 12)}"
      )
    )
    source = {
      revision = local.stack_source_commit
      tag      = local.stack_release_tag
    }
  }
}
