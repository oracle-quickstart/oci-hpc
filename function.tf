locals {
  function_shape = var.is_gov_cloud ? "GENERIC_X86" : var.function_shape
}

resource "oci_functions_application" "fn_application" {
  compartment_id = var.targetCompartment
  display_name   = "${local.cluster_name}-app"
  subnet_ids     = [local.subnet_id]
  shape          = local.function_shape
  config = {
    "REGION" : var.region
    "QUEUE_OCID" : local.queue_ocid
    "CLUSTER_NAME"    = local.cluster_name
    "CONTROLLER_NAME" = "${local.cluster_name}-controller"
    "ZONE_NAME"       = local.zone_name
    "VCN_COMPARTMENT" = var.vcn_compartment
    shape             = local.function_shape
  }
  freeform_tags = {
    "cluster_name"    = local.cluster_name
    "controller_name" = "${local.cluster_name}-controller"
  }
}

data "external" "function_archive" {
  count = var.is_gov_cloud ? 0 : 1
  query = {
    archive_object            = local.function_archive_source_object
    archive_par_url           = var.function_archive_par_url
    archive_par2_url          = var.function_archive_par2_url
    archive_sha256            = lower(var.function_archive_sha256)
    download_function_archive = tostring(var.download_function_archive)
    function_src              = local.function_src
    zip_path = var.download_function_archive ? (
      "${local.build_dir}/function-${lower(var.function_archive_sha256)}.zip"
      ) : (
      "${local.build_dir}/function-local.zip"
    )
  }

  program = ["python3", "${local.function_src}/prepare_archive.py"]
}

resource "oci_objectstorage_bucket" "function_archive" {
  count          = var.is_gov_cloud ? 0 : 1
  compartment_id = var.targetCompartment
  name           = "${local.cluster_name}-fn-build"
  namespace      = local.ocir_namespace

  freeform_tags = {
    "cluster_name"    = local.cluster_name
    "controller_name" = "${local.cluster_name}-controller"
  }
}

resource "oci_objectstorage_object" "function_archive" {
  count     = var.is_gov_cloud ? 0 : 1
  bucket    = oci_objectstorage_bucket.function_archive[0].name
  namespace = local.ocir_namespace
  object    = local.function_archive_object
  source    = data.external.function_archive[0].result.path
}

resource "oci_functions_function" "function" {
  depends_on = [
    oci_objectstorage_object.function_archive,
    oci_identity_policy.slurm_tenancy,
    oci_identity_policy.gov_function_repository,
    null_resource.gov_function_image,
  ]
  application_id     = oci_functions_application.fn_application.id
  display_name       = "write_node_function"
  image              = local.gov_function_image
  memory_in_mbs      = "128"
  timeout_in_seconds = "300"
  dynamic "source_details" {
    for_each = var.is_gov_cloud ? [] : [1]
    content {
      source_type = "ARCHIVE"
      handler     = "func.handler"

      archive_source_details {
        archive_source_type = "OBJECT_STORAGE_ARCHIVE"
        namespace           = local.ocir_namespace
        bucket              = oci_objectstorage_bucket.function_archive[0].name
        object              = oci_objectstorage_object.function_archive[0].object
      }

      runtime_config {
        runtime_config_type    = "FUNCTION_UPDATE"
        functions_runtime_name = var.functions_runtime_name
      }
    }
  }
  provisioned_concurrency_config {
    strategy = "CONSTANT"
    count    = 40
  }

  freeform_tags = {
    "cluster_name"    = local.cluster_name
    "controller_name" = "${local.cluster_name}-controller"
  }
}
