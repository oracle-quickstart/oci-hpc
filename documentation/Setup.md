# Stack Configuration

This page describes the stack configuration options needed to deploy and customize an OCI HPC cluster.

## Deployment version

After deployment, `/config/etc/manifest.yaml` on the controller records the Stack
version, source revision, release tag, and deployment time.

GitHub ZIP downloads include source metadata; Terraform reads Git metadata locally
when deploying from a checkout. If you modify the source before
deployment, uncomment `version` in `etc/manifest.yaml` and give it a descriptive
value, such as `3.3.0+custom-fix`.

## Cluster Configuration

### Public SSH key

User must provide a public ssh key to allow ssh connection to the management nodes (controller, controller backup, login and monitoring).

### Use custom cluster name

When using an existing VCN, it is possible to point to an `existing` NFS/FSS instead of creating a `new` one. If so, the name of the cluster should not be random and `Use custom cluster name` must be enabled to set `Name of the cluster`.

### LDAP

If the LDAP option is selected during the stack configuration, the controller node will act as an LDAP server for the cluster. In this case, it is strongly recommended to leave the default value for the shared home directory. User management can be performed from the controller using the `cluster` command. 

> [!NOTE]
> **Example**
>
> Add a new user:
>
> ```
> cluster user add name
> ```
>
> By default, a `privilege` group that has access to the NFS and can have sudo access on all nodes (defined at the stack creation step) is created with the ID 9876.
>
> Specify the new user’s group ID:
>
> ```
> cluster user add name --gid 9876
> ```
>
> To avoid generating a user-specific key for passwordless SSH between nodes, use the `--nossh` option:
>
> ```
> cluster user add name --nossh --gid 9876
> ```

## Functions and Events Configuration

### Run function prechecks

Select this option to make sure all policies are set. If checked, will invoke the function for a dry-run and report any missing rights.

### Using Default identity domain

Uncheck if current user belongs to non default identity domain.

### OCID of identity domain

Non-default identity domain OCID for the user.

### Function archive

In commercial regions, the serverless function is deployed from a code archive stored in Object Storage. The stack uses a prebuilt archive URL, object path, and SHA-256 checksum; it does not require OCIR, Docker registry credentials, or an auth token.

### Gov Cloud container Function

Enable **Gov Cloud container Function** (`is_gov_cloud = true`) while code-only
Functions are unavailable in Gov Cloud. The stack creates a private OCIR
repository and a Functions application, copies the published amd64 image from
IAD into the repository, and deploys the Function from that copy. Archive
downloads, archive buckets, and archive objects are disabled in this mode.

Create an auth token before deployment, then provide `gov_ocir_username` and
`gov_ocir_auth_token`. The username is the token owner's full OCIR login,
including the tenancy namespace and identity domain when applicable. The token
owner needs permission to push images to the target repository; the identity
running Terraform needs permission to create the repository and application.
The stack does not create or delete the user-supplied token.

The Terraform execution environment, including the Resource Manager job, needs
Podman and network access to both `iad.ocir.io` and the destination Gov OCIR.
The repository and its IAM policy are defined in `function_gov.tf`. When
`create_policies = true`, the stack grants Functions read access to that
repository; otherwise create that policy manually as described in
[Prerequisites](Prerequisites.md#iam-policies-for-runtime).

## Controller Node Options

In this section, define controller node Availability Domain, shape, cores and memory (for Flex virtual machines) and size of the boot volume. The image is defined in the next section.

## Management Nodes Image Options

There are possibly up to 4 management nodes:
* Controller (required) : for cluster admin tasks (node management, user management, cluster resizing, etc.)
* Login: for users tasks (job submission, data management)
* Monitoring: monitoring tasks dedicated node (Prometheus, Grafana)
* Controller backup: for High Availability purpose (requires the File Storage Service to host a slurm MySQL HeatWave database)

Supported custom images are Oracle Linux 9, Ubuntu 22.04, and Ubuntu 24.04.
Username must be changed accordingly (default is `opc` for Oracle Linux, `ubuntu` for Ubuntu).

This Stack version no longer supports Oracle Linux 8 provisioning.

Select a custom image already imported into the selected compartment, or import an image by providing an HTTPS URI, including an Object Storage pre-authenticated request (PAR).

## Compute Nodes Options

For the compute nodes, first define the Availability Domain and the node shape. If RoCE V2 cluster network is enabled, only Bare Metal shapes that support RDMA are available. If not, any shape, VM or BM, can be used as compute nodes.

### Main (permanent) partition

The initial cluster size corresponds to the number of nodes of the permanent cluster.

Boot volume size can be set at this stage.

For compute nodes, select a custom image already imported into the selected compartment, or import an image by providing an HTTPS URI, including an Object Storage pre-authenticated request (PAR). Management node and compute node images do not have to be identical but they must be compatible. Example: Canonical-Ubuntu-22.04 for the management nodes and Canonical-Ubuntu-22.04-OFED-GPU-570-OPEN-CUDA-12.8 for the compute nodes (GPU Bare Metal).

### On-demand partition

This feature takes advantage of [Slurm Power Saving](https://slurm.schedmd.com/power_save.html) mechanism. One can add an additional "on-demand" partition by checking ```On-Demand Partition```. This will create a new slurm partition with name "ondemand".
To submit a job, specify the correct partition (i.e ```--partition ondemand```). When submitting the job, ```ResumeProgram``` specified in ```slurm.conf``` is triggered to bring the correct number of nodes in Oracle Cloud and register them in Slurm to run the job. Once the job has run and ```SuspendTime```is reached, ```SuspendProgram``` is triggered to unregister the node and terminate it in Oracle Cloud Infrastructure.

> [!WARNING]
> Currently, when defining an on-demand partition, the key ```stand_alone:``` should be ```true```. This is because we are not using [NodeSet](https://slurm.schedmd.com/slurm.conf.html#OPT_NodeSet) but rather [OPT_NodeName](https://slurm.schedmd.com/slurm.conf.html#OPT_NodeName) and the name of the node needs to be known beforehand. This is currently not possible with Cluster Networks and Instance Pools.

## Login Node Options

In this section, define login node Availability Domain, shape, cores and memory (for Flex virtual machines) and size of the boot volume. Image is defined in the [Management Nodes Image Options section](#management-nodes-image-options).

## Cluster Monitoring

HPC cluster monitoring tools can be installed. This includes alerting tools, and a monitoring node to host the tools with the same options as the controller and the login nodes.

## Storage Options

Depending on the requirements, different "hot" storage options can be configured:
* [OCI File Storage service](https://docs.oracle.com/en-us/iaas/Content/File/Concepts/filestorageoverview.htm)
* [OCI File Storage with Lustre service](https://docs.oracle.com/en-us/iaas/Content/lustre/overview.htm)
* Local Storage (NVMe)
* [Object Storage](https://docs.oracle.com/en-us/iaas/Content/Object/Concepts/objectstorageoverview.htm)

### Lustre Filesystem

The OCI File Storage with Lustre is a fully managed service that delivers the performance and scale benefits of Lustre, including:
* Milliseconds of meta-data latency
* Capacity to petabytes
* High throughput of terabytes per second
while eliminating the complexity of management.

Capacity is a multiple of 31.2 TB. Select a performance tier of 125, 250, 500, or 1000 MBps per provisioned TB.

### File Storage Service

The OCI File Storage managed service is a highly available network file system (NFS) that enables multiple servers to access data. It is elastic up to 8 exabytes with asynchronous replication, snapshot and clone capabilities.

The stack always creates a dedicated File Storage Service for `/config` in the cluster compartment and Availability Domain. It is published in private DNS as:

```
fss-config-<cluster_name>.<zone_name>
```

All nodes mount `/config` from that record.

Stack-created File Storage Service resources are protected from accidental deletion by default using OCI File Storage `DELETE` resource locks. This applies to the internal `/config` FSS and any optional stack-created FSS for `/home` or an extra mount such as `/fss`. If deletion protection is enabled, stack destroy will fail until the FSS delete locks are removed. Disable deletion protection only when you intentionally want stack-created FSS resources to be deletable with the stack.

The optional File Storage settings below now apply only to additional shared storage. They can be used to place `/home` on FSS and can also be used at the same time to mount a separate generic NFS/FSS export such as `/fss`.

For an `existing` FSS, provide the server hostname or IP in `nfs_source_host`, along with the export and local mount paths.

> [!WARNING]
> Existing FSS/NFS settings do not replace the stack-managed `/config` filesystem. If you provide a hostname in `NFS server hostname or IP`, that hostname must resolve correctly inside the VCN or private DNS environment used by the cluster. If you provide an IP address directly, no extra DNS record is required.

For a `new` FSS, you can either create dedicated mount targets for the optional extra FSS or set the number of dedicated FSS mount targets to `0` to reuse the stack-managed `/config` mount target and save resources. Reusing the `/config` mount target is appropriate for small clusters and test environments, but the optional extra FSS then shares mount-target bandwidth with `/config`.

If you choose dedicated mount targets, specify the number of mount targets. Mount target performance is 1 Gbps per default but can be upgraded to 20, 40 or 80 Gbps with High Performance Mount Targets (HPMT). HPMT-20, -40 and -80 respectively include 20, 40 and 80 TB of storage capacity.

Other options include the NFS mounting path, the NFS server path, Compartment and Availability Domain.

### Local Storage (NVMe)

Compute bare metal nodes feature one or more NVMe local disks.
The `Mount localdisk` option automatically mount all the disks on all the nodes (compute nodes and management nodes if applicable).
The `One Logical Volume` unifies all the disks to create one local storage point (RAID 0).
The `Redundancy` sets the disks configuration to RAID 1.

> [!WARNING]
> Local storage can be subject to hardware failure and does not benefit from any built-in replication, cloning or snapshot capabilities. Therefore, this storage solution must not be used for any valuable data. Prefer File Storage or File Storage with Lustre instead.

### Object Storage

This option creates a bucket and mounts it on all the nodes as a filesystem using the `s3fs` package. A dedicated customer secret key is automatically created for authentication. Files can be listed and copied from and to this bucket using standard Linux commands (respectively `ls` and `cp` commands and their options), making the bucket more seamless to use than the `oci-cli` toolkit.

### General

#### Shared home folder

By default, the `home` folder is located on the NFS shared between all nodes from the controller node. User has the possibility to use a Filesystem Service (FSS) to share the home directory as well to keep working if the controller node goes down.

The filesystem must be in the cluster Availability Domain. The stack creates a `/home` export on its `/config` mount target and mounts the filesystem root directly at `/home`. Existing HOME contents are preserved. Image-specific dotfiles will not be copied into the shared home directories.

## Network Options

### Using an existing VCN

This implementation uses Private DNS view. When using an existing VCN, provide a Private Zone Name. You can either select `Create Private DNS Zone` to let the stack create that zone in the VCN private DNS view, or leave it disabled when the zone already exists. You also must create the correct DHCP Options set to `Internet and VCN Resolver`, `Custom Search Domain` with the search domain corresponding to the private zone name. Finally, the DHCP Options of the different subnets must be set to that DHCP Options set and not "Default DHCP Options..."

> [!WARNING]
> If the DHCP Options and the Private Zone are not set properly, the deployment will fail. Make sure they exist, select `Create Private DNS Zone` for the zone, or do not use an existing VCN and deploy a new one with this stack.

### Private deployment

If `true`, this will create a private endpoint in order for Oracle Resource Manager to create the management nodes (controller, backup controller, login and monitoring) and the future nodes in private subnet(s). 
* If "Use Existing Network" is `false`, Terraform will create two private subnets, one for the management nodes and one for the compute nodes.  
* If "Use Existing Network" is `true`, the user must indicate a private subnet for the management nodes. For the compute nodes, they can reside either in the same private subnet as the management nodes or in another one.

> [!IMPORTANT]
> The management nodes will reside in a private subnet. Therefore, the creation of a [bastion service](https://docs.public.content.oci.oraclecloud.com/en-us/iaas/Content/Bastion/Concepts/bastionoverview.htm), a VPN or a FastConnect connection is required. If a public subnet exists in the VCN, adapting the security lists and creating a jump host also works. Finally, a peering connection can also be established between the private subnet and another VCN that is reachable by the user.

## Software

### Create a slurm backup controller

> [!IMPORTANT]
> A FSS must be used to have a shared directory for the state.

If checked, a managed MySQL database is created via [MySQL Heatwave](https://docs.oracle.com/en-us/iaas/mysql-database/home.htm). 
In the slurm configuration, the controller and its backup each have the following slurm services running:
* the `slurmctld` service (with [SlurmctldHost](https://slurm.schedmd.com/slurm.conf.html#OPT_SlurmctldHost) defined twice as controller and backup, [AccountingStorageHost](https://slurm.schedmd.com/slurm.conf.html#OPT_AccountingStorageHost) pointing to the controller and [AccountingStorageBackupHost](https://slurm.schedmd.com/slurm.conf.html#OPT_AccountingStorageBackupHost) pointing to the backup in `slurm.conf`),
* the `slurmdbd` service (with [DbdHost](https://slurm.schedmd.com/slurmdbd.conf.html#OPT_DbdHost) pointing to the controller, [DbdBackupHost](https://slurm.schedmd.com/slurmdbd.conf.html#OPT_DbdBackupHost) pointing to the backup and [StorageHost](https://slurm.schedmd.com/slurmdbd.conf.html#OPT_StorageHost) pointing to the database in `slurmdbd.conf`).

Both the controller and its backup can query the database if one of them is down.

> [!IMPORTANT]
> The current configuration is set to MySQL.4 with 4 ECPU, 32 GB of RAM and 1TB of storage (with automatic expansion enabled). This is estimated to 150$ per month at list price.

### Join [Slurm federation](https://slurm.schedmd.com/network.html#federation)

> [!IMPORTANT]
> Make sure you open the correct ports between VCN's. Remember that this automation will not open port on an existing VCN
> `slurmdbd` runs on port 6819 and `slurmctld` runs on port 6817 by default

If checked, the deployment will take an existing Munge key and use it to register with `slurmdbd` already running on another cluster. `slurmdbd` will not run on this deployment. The user can then create a Slurm federation using `sacctmgr`.
```
sacctmgr -i list cluster
sacctmgr -i add cluster <CLUSTER_1>
sacctmgr -i add cluster <CLUSTER_2>
sacctmgr show cluster
sacctmgr -i add federation <FEDERATION_NAME> clusters=<CLUSTER_1>,<CLUSTER_2>
scontrol show federation
```
