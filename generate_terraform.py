#!/usr/bin/env python3
"""
generate_terraform.py — Generate Terraform config from VM inventory JSON.

Reads a JSON inventory (produced by export_vms.py) and generates Terraform
.tf files targeting a VMware Cloud Director destination environment.

Usage:
    python3 generate_terraform.py -i inventory.json
    python3 generate_terraform.py -i inventory.json --output-dir ./my-terraform
    python3 generate_terraform.py -i inventory.json --preview

Requirements:
    python-dotenv (optional, for .env support)
"""

import argparse
import json
import os
import re
import sys
import textwrap
from datetime import datetime, timezone

try:
    from dotenv import load_dotenv
    load_dotenv()
except ImportError:
    pass

# ---------------------------------------------------------------------------
# Terraform HCL Generation Helpers
# ---------------------------------------------------------------------------

def sanitize_tf_name(name):
    """
    Convert a string into a valid Terraform resource identifier.
    Must match: [a-zA-Z_][a-zA-Z0-9_-]*
    """
    # Replace common separators with underscores
    s = re.sub(r"[.\s/\\-]+", "_", name)
    # Remove any remaining invalid characters
    s = re.sub(r"[^a-zA-Z0-9_]", "", s)
    # Ensure it starts with a letter or underscore
    if s and not re.match(r"^[a-zA-Z_]", s):
        s = "vm_" + s
    # Fallback for empty strings
    if not s:
        s = "unnamed"
    return s.lower()


def hcl_string(value):
    """Escape a string for HCL."""
    if value is None:
        return '""'
    return '"' + str(value).replace("\\", "\\\\").replace('"', '\\"') + '"'


def indent(text, level=2):
    """Indent each line of text by `level` spaces."""
    prefix = " " * level
    return "\n".join(prefix + line if line.strip() else "" for line in text.split("\n"))


# ---------------------------------------------------------------------------
# Terraform File Generators
# ---------------------------------------------------------------------------

def generate_provider_tf(config):
    """Generate provider.tf with VCD provider configuration."""
    return textwrap.dedent(f"""\
    # =============================================================================
    # provider.tf — VMware Cloud Director Provider Configuration
    # Generated: {datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")}
    # =============================================================================

    terraform {{
      required_providers {{
        vcd = {{
          source  = "vmware/vcd"
          version = "~> 3.12"
        }}
      }}
      required_version = ">= 1.5.0"
    }}

    provider "vcd" {{
      url      = var.vcd_url
      user     = var.vcd_user
      password = var.vcd_password
      org      = var.vcd_org
      vdc      = var.vcd_vdc

      # Set to true if using self-signed certificates
      allow_unverified_ssl = var.vcd_allow_unverified_ssl

      logging = var.vcd_logging
    }}
    """)


def generate_variables_tf(config, inventory):
    """Generate variables.tf with all configurable parameters."""

    # Collect unique vApp names and networks from inventory
    vapps = sorted(set(vm["vapp_name"] for vm in inventory["vms"]))
    networks = set()
    for vm in inventory["vms"]:
        for nic in vm.get("networks", []):
            net = nic.get("network", "")
            if net and net != "none":
                networks.add(net)
    networks = sorted(networks)

    # Build template mapping comment
    os_types = sorted(set(
        vm.get("guest_os", "Unknown") for vm in inventory["vms"]
    ))

    return textwrap.dedent(f"""\
    # =============================================================================
    # variables.tf — Input Variables
    # Generated: {datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")}
    #
    # Source VMs used the following OS types:
    #   {chr(10) + "    # ".join([""] + os_types) if os_types else "N/A"}
    #
    # Map each source OS to a catalog template in your destination environment.
    # =============================================================================

    # --- VCD Connection --------------------------------------------------------

    variable "vcd_url" {{
      description = "VMware Cloud Director URL (e.g., https://vcd.thinkon.com/api)"
      type        = string
    }}

    variable "vcd_user" {{
      description = "VCD username"
      type        = string
    }}

    variable "vcd_password" {{
      description = "VCD password"
      type        = string
      sensitive   = true
    }}

    variable "vcd_org" {{
      description = "VCD organization name"
      type        = string
    }}

    variable "vcd_vdc" {{
      description = "VCD Virtual Data Center name"
      type        = string
    }}

    variable "vcd_allow_unverified_ssl" {{
      description = "Allow self-signed SSL certificates"
      type        = bool
      default     = false
    }}

    variable "vcd_logging" {{
      description = "Enable VCD provider API logging"
      type        = bool
      default     = false
    }}

    # --- Catalog & Templates ---------------------------------------------------

    variable "catalog_name" {{
      description = "Catalog containing OS templates in the destination VCD"
      type        = string
    }}

    variable "template_map" {{
      description = <<-EOT
        Maps source guest OS types to destination catalog template names.
        Each VM will look up its template based on its guest_os value.
        If no match is found, the 'default' key is used.

        Example:
        {{
          "Ubuntu Linux (64-bit)"                       = "ubuntu-22.04-template"
          "Microsoft Windows Server 2019 (64-bit)"      = "win2019-template"
          "default"                                     = "ubuntu-22.04-template"
        }}
      EOT
      type        = map(string)
    }}

    # --- Network ---------------------------------------------------------------

    variable "network_map" {{
      description = <<-EOT
        Maps source network names to destination network names.
        If a source network isn't listed, the 'default' key is used.

        Source networks found: {", ".join(networks) if networks else "none"}

        Example:
        {{
          "BCnet-Internal" = "ThinkOn-Org-Network"
          "default"        = "ThinkOn-Org-Network"
        }}
      EOT
      type        = map(string)
    }}

    variable "ip_allocation_mode" {{
      description = "Default IP allocation mode: MANUAL, DHCP, POOL, or NONE"
      type        = string
      default     = "MANUAL"

      validation {{
        condition     = contains(["MANUAL", "DHCP", "POOL", "NONE"], var.ip_allocation_mode)
        error_message = "Must be one of: MANUAL, DHCP, POOL, NONE."
      }}
    }}

    # --- Storage ---------------------------------------------------------------

    variable "storage_profile" {{
      description = "Default storage profile in destination VCD (leave empty for VDC default)"
      type        = string
      default     = ""
    }}
    """)


def generate_tfvars_example(config, inventory):
    """Generate terraform.tfvars.example with realistic placeholder values."""

    # Collect OS types and networks from inventory
    os_types = sorted(set(
        vm.get("guest_os", "Unknown") for vm in inventory["vms"]
    ))
    networks = set()
    for vm in inventory["vms"]:
        for nic in vm.get("networks", []):
            net = nic.get("network", "")
            if net and net != "none":
                networks.add(net)
    networks = sorted(networks)

    # Build template_map entries
    template_entries = []
    for os_type in os_types:
        if "ubuntu" in os_type.lower():
            tpl = "ubuntu-22.04-template"
        elif "windows" in os_type.lower() and "2019" in os_type:
            tpl = "win2019-template"
        elif "windows" in os_type.lower():
            tpl = "windows-template"
        elif "centos" in os_type.lower() or "rhel" in os_type.lower():
            tpl = "rhel9-template"
        else:
            tpl = "REPLACE-WITH-TEMPLATE-NAME"
        template_entries.append(f'  "{os_type}"  = "{tpl}"')
    template_entries.append(f'  "default"  = "ubuntu-22.04-template"')

    # Build network_map entries
    network_entries = []
    for net in networks:
        network_entries.append(f'  "{net}"  = "DEST-NETWORK-NAME"')
    network_entries.append(f'  "default"  = "DEST-NETWORK-NAME"')

    return textwrap.dedent(f"""\
    # =============================================================================
    # terraform.tfvars — Variable Values for Destination VCD (ThinkOn)
    # Generated: {datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")}
    #
    # ⚠  IMPORTANT: Review and update ALL values before running terraform apply.
    #    Never commit this file to version control (it contains credentials).
    # =============================================================================

    # --- VCD Connection --------------------------------------------------------

    vcd_url  = "https://vcd.thinkon.com/api"
    vcd_org  = "YOUR-ORG-NAME"
    vcd_user = "YOUR-USERNAME"
    # vcd_password = ""  # Set via TF_VAR_vcd_password env var instead

    vcd_vdc                  = "YOUR-VDC-NAME"
    vcd_allow_unverified_ssl = false

    # --- Catalog & Templates ---------------------------------------------------

    catalog_name = "Public Catalog"

    template_map = {{
    {chr(10).join(template_entries)}
    }}

    # --- Network ---------------------------------------------------------------
    # Map source network names → destination network names.

    network_map = {{
    {chr(10).join(network_entries)}
    }}

    ip_allocation_mode = "MANUAL"

    # --- Storage ---------------------------------------------------------------

    storage_profile = ""  # Leave empty for VDC default
    """)


def generate_vapp_tf(vapp_name, vms, config):
    """Generate a .tf file for one vApp and its VMs."""
    tf_vapp = sanitize_tf_name(vapp_name)

    lines = []
    lines.append(f"# =============================================================================")
    lines.append(f"# vapp_{tf_vapp}.tf — vApp: {vapp_name}")
    lines.append(f"# Contains {len(vms)} VM(s)")
    lines.append(f"# Generated: {datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M UTC')}")
    lines.append(f"# =============================================================================\n")

    # --- vApp resource ---
    lines.append(f'resource "vcd_vapp" "{tf_vapp}" {{')
    lines.append(f"  name        = {hcl_string(vapp_name)}")
    lines.append(f"  description = \"Migrated vApp: {vapp_name}\"")
    lines.append(f"  power_on    = false  # Do not power on until data migration is complete")
    lines.append(f"}}\n")

    # --- Attach org networks to vApp ---
    vapp_networks = set()
    for vm in vms:
        for nic in vm.get("networks", []):
            net = nic.get("network", "")
            if net and net != "none":
                vapp_networks.add(net)

    for net_name in sorted(vapp_networks):
        tf_net = sanitize_tf_name(net_name)
        lines.append(f'resource "vcd_vapp_org_network" "{tf_vapp}_net_{tf_net}" {{')
        lines.append(f"  vapp_name        = vcd_vapp.{tf_vapp}.name")
        lines.append(f"  org_network_name = lookup(var.network_map, {hcl_string(net_name)}, var.network_map[\"default\"])")
        lines.append(f"}}\n")

    # --- VM resources ---
    for vm in vms:
        lines.append(generate_vm_block(vm, tf_vapp, config))

    return "\n".join(lines)


def generate_vm_block(vm, tf_vapp, config):
    """Generate a vcd_vapp_vm resource block for one VM."""
    vm_name = vm["name"]
    tf_vm = sanitize_tf_name(vm_name)
    guest_os = vm.get("guest_os", "Unknown")

    lines = []
    lines.append(f'# --- VM: {vm_name} ---')
    if vm.get("description"):
        lines.append(f'# {vm["description"]}')
    lines.append(f'# Source: {vm["vcpus"]} vCPU, {vm["memory_mb"]} MB RAM, '
                 f'{vm["total_disk_mb"]} MB disk, OS: {guest_os}')
    lines.append(f'')
    lines.append(f'resource "vcd_vapp_vm" "{tf_vapp}_{tf_vm}" {{')
    lines.append(f"  vapp_name     = vcd_vapp.{tf_vapp}.name")
    lines.append(f"  name          = {hcl_string(vm_name)}")
    lines.append(f"  computer_name = {hcl_string(vm_name[:15])}")  # VCD limit
    lines.append(f"  description   = {hcl_string(vm.get('description', ''))}")
    lines.append(f"")
    lines.append(f"  # --- Template ---")
    lines.append(f"  catalog_name  = var.catalog_name")
    lines.append(f'  template_name = lookup(var.template_map, {hcl_string(guest_os)}, var.template_map["default"])')
    lines.append(f"")
    lines.append(f"  # --- Compute ---")
    lines.append(f"  memory        = {vm['memory_mb']}")
    lines.append(f"  cpus          = {vm['vcpus']}")
    lines.append(f"  cpu_cores     = 1")
    lines.append(f"")
    lines.append(f"  # Do not power on during creation — migrate data first")
    lines.append(f"  power_on = false")
    lines.append(f"")

    # --- Storage profile ---
    if vm.get("storage_profile"):
        lines.append(f"  # Source storage profile was: {vm['storage_profile']}")

    # --- Disks ---
    disks = vm.get("disks", [])
    if disks:
        lines.append(f"  # --- Disks ({len(disks)} disk(s), {vm['total_disk_mb']} MB total) ---")

        # First disk: override the template disk
        first_disk = disks[0]
        lines.append(f"  override_template_disk {{")
        lines.append(f"    bus_type     = {hcl_string(first_disk.get('bus_type', 'paravirtual'))}")
        lines.append(f"    size_in_mb   = {first_disk['capacity_mb']}")
        lines.append(f"    bus_number   = {first_disk.get('bus_number', 0)}")
        lines.append(f"    unit_number  = {first_disk.get('unit_number', 0)}")
        if config.get("storage_profile"):
            lines.append(f'    storage_profile = {hcl_string(config["storage_profile"])}')
        lines.append(f"  }}")

        # Additional disks: use vcd_vm_internal_disk (as separate resource)
        # or add more override_template_disk blocks
        for i, disk in enumerate(disks[1:], 1):
            lines.append(f"")
            lines.append(f"  # Additional disk: {disk.get('name', f'disk_{i}')} "
                        f"({disk['capacity_mb']} MB)")

    lines.append(f"")

    # --- Network ---
    networks = vm.get("networks", [])
    if networks:
        lines.append(f"  # --- Network ---")
        for nic in sorted(networks, key=lambda n: n.get("nic_index", 0)):
            net_name = nic.get("network", "none")
            if net_name == "none":
                continue

            ip = nic.get("ip_address", "")
            mode = nic.get("allocation_mode", "DHCP")
            is_primary = nic.get("is_primary", False)
            adapter = nic.get("adapter_type", "")

            lines.append(f"  network {{")
            lines.append(f"    type               = \"org\"")
            lines.append(f"    name               = lookup(var.network_map, {hcl_string(net_name)}, var.network_map[\"default\"])")

            # IP handling depends on allocation mode config
            lines.append(f"    ip_allocation_mode = var.ip_allocation_mode")
            if ip and mode == "MANUAL":
                lines.append(f"    ip                 = var.ip_allocation_mode == \"MANUAL\" ? {hcl_string(ip)} : null")
                lines.append(f"    # Source IP: {ip}")
            lines.append(f"    is_primary         = {str(is_primary).lower()}")
            if adapter:
                lines.append(f"    adapter_type       = {hcl_string(adapter)}")
            lines.append(f"  }}")
    else:
        lines.append(f"  # No network connections found in source VM")

    # --- Guest customization (disabled for migration) ---
    lines.append(f"")
    lines.append(f"  # Disable guest customization — we are migrating existing OS data")
    lines.append(f"  guest_properties = {{}}")
    lines.append(f"")

    # --- Lifecycle ---
    lines.append(f"")
    lines.append(f"  lifecycle {{")
    lines.append(f"    # Safety: set to true after successful migration")
    lines.append(f"    prevent_destroy = false")
    lines.append(f"")
    lines.append(f"    # Ignore changes that VCD may make after initial creation")
    lines.append(f"    ignore_changes = [")
    lines.append(f"      guest_properties,")
    lines.append(f"    ]")
    lines.append(f"  }}")

    lines.append(f"}}")

    # --- Additional disks as separate resources ---
    for i, disk in enumerate(disks[1:], 1):
        tf_disk = f"{tf_vapp}_{tf_vm}_disk_{i}"
        lines.append(f"")
        lines.append(f'resource "vcd_vm_internal_disk" "{tf_disk}" {{')
        lines.append(f"  vapp_name    = vcd_vapp.{tf_vapp}.name")
        lines.append(f"  vm_name      = vcd_vapp_vm.{tf_vapp}_{tf_vm}.name")
        lines.append(f"  bus_type     = {hcl_string(disk.get('bus_type', 'paravirtual'))}")
        lines.append(f"  size_in_mb   = {disk['capacity_mb']}")
        lines.append(f"  bus_number   = {disk.get('bus_number', 0)}")
        lines.append(f"  unit_number  = {disk.get('unit_number', i)}")
        lines.append(f"  allow_vm_reboot = false")
        if config.get("storage_profile"):
            lines.append(f'  storage_profile = {hcl_string(config["storage_profile"])}')
        lines.append(f"}}")

    lines.append("")
    return "\n".join(lines)


def generate_outputs_tf(inventory):
    """Generate outputs.tf to display created resource info."""
    lines = []
    lines.append(f"# =============================================================================")
    lines.append(f"# outputs.tf — Terraform Outputs")
    lines.append(f"# Generated: {datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M UTC')}")
    lines.append(f"# =============================================================================\n")

    # Group VMs by vApp
    vapps = {}
    for vm in inventory["vms"]:
        vapp = vm["vapp_name"]
        if vapp not in vapps:
            vapps[vapp] = []
        vapps[vapp].append(vm)

    # Output for each VM's assigned IP
    for vapp_name, vms in sorted(vapps.items()):
        tf_vapp = sanitize_tf_name(vapp_name)
        for vm in vms:
            tf_vm = sanitize_tf_name(vm["name"])
            lines.append(f'output "{tf_vapp}_{tf_vm}_ip" {{')
            lines.append(f'  description = "IP address for {vm["name"]}"')
            lines.append(f'  value       = try(vcd_vapp_vm.{tf_vapp}_{tf_vm}.network[0].ip, "N/A")')
            lines.append(f"}}\n")

    return "\n".join(lines)


# ---------------------------------------------------------------------------
# Preview & Summary
# ---------------------------------------------------------------------------

def print_preview(inventory, config):
    """Print a preview of what will be generated without writing files."""
    vms = inventory["vms"]
    meta = inventory.get("metadata", {})

    print("\n" + "=" * 72)
    print("  TERRAFORM GENERATION PREVIEW")
    print("=" * 72)
    print(f"  Source:         {meta.get('source_url', 'N/A')}")
    print(f"  VMs to create:  {len(vms)}")
    print(f"  Total vCPUs:    {sum(v['vcpus'] for v in vms)}")
    print(f"  Total RAM:      {sum(v['memory_mb'] for v in vms):,} MB")
    print(f"  Total Disk:     {sum(v['total_disk_mb'] for v in vms):,} MB")
    print("-" * 72)

    # Group by vApp
    vapps = {}
    for vm in vms:
        vapp = vm["vapp_name"]
        if vapp not in vapps:
            vapps[vapp] = []
        vapps[vapp].append(vm)

    print("\n  Files that will be generated:\n")
    print(f"    provider.tf              — VCD provider configuration")
    print(f"    variables.tf             — Input variable definitions")
    print(f"    terraform.tfvars.example — Example variable values (edit this!)")
    print(f"    outputs.tf               — Output definitions")

    for vapp_name, vapp_vms in sorted(vapps.items()):
        tf_name = sanitize_tf_name(vapp_name)
        print(f"    vapp_{tf_name}.tf        — vApp '{vapp_name}' ({len(vapp_vms)} VM(s))")

    print(f"\n  Resources that will be created:\n")
    total_disks = 0
    for vapp_name, vapp_vms in sorted(vapps.items()):
        print(f"    📁 vApp: {vapp_name}")
        for vm in vapp_vms:
            disk_count = len(vm.get("disks", []))
            extra_disks = max(0, disk_count - 1)
            total_disks += extra_disks
            primary_ip = ""
            for nic in vm.get("networks", []):
                if nic.get("is_primary") or not primary_ip:
                    if nic.get("ip_address"):
                        primary_ip = nic["ip_address"]
            print(f"       💻 {vm['name']:<25s} {vm['vcpus']}cpu / "
                  f"{vm['memory_mb']}MB / {vm['total_disk_mb']}MB disk"
                  f"  [{primary_ip}]")
            if extra_disks:
                print(f"          + {extra_disks} additional disk(s)")

    total_resources = (
        len(vapps)              # vApps
        + len(vms)              # VMs
        + total_disks           # extra disks
    )
    print(f"\n  Total Terraform resources: ~{total_resources}")
    print("=" * 72)


# ---------------------------------------------------------------------------
# Main Generation Logic
# ---------------------------------------------------------------------------

def generate_all(inventory, output_dir, config):
    """Generate all Terraform files."""
    os.makedirs(output_dir, exist_ok=True)

    files_written = []

    # provider.tf
    path = os.path.join(output_dir, "provider.tf")
    with open(path, "w") as f:
        f.write(generate_provider_tf(config))
    files_written.append(path)

    # variables.tf
    path = os.path.join(output_dir, "variables.tf")
    with open(path, "w") as f:
        f.write(generate_variables_tf(config, inventory))
    files_written.append(path)

    # terraform.tfvars.example
    path = os.path.join(output_dir, "terraform.tfvars.example")
    with open(path, "w") as f:
        f.write(generate_tfvars_example(config, inventory))
    files_written.append(path)

    # outputs.tf
    path = os.path.join(output_dir, "outputs.tf")
    with open(path, "w") as f:
        f.write(generate_outputs_tf(inventory))
    files_written.append(path)

    # One file per vApp
    vapps = {}
    for vm in inventory["vms"]:
        vapp = vm["vapp_name"]
        if vapp not in vapps:
            vapps[vapp] = []
        vapps[vapp].append(vm)

    for vapp_name, vms in sorted(vapps.items()):
        tf_name = sanitize_tf_name(vapp_name)
        path = os.path.join(output_dir, f"vapp_{tf_name}.tf")
        with open(path, "w") as f:
            f.write(generate_vapp_tf(vapp_name, vms, config))
        files_written.append(path)

    return files_written


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def parse_args():
    parser = argparse.ArgumentParser(
        description="Generate Terraform configuration from VM inventory JSON",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
Examples:
  %(prog)s -i inventory.json
  %(prog)s -i inventory.json --output-dir ./terraform
  %(prog)s -i inventory.json --preview

Workflow:
  1. Export VMs:       python3 export_vms.py --url ... -o inventory.json
  2. Generate TF:      python3 generate_terraform.py -i inventory.json
  3. Configure:        cp terraform/terraform.tfvars.example terraform/terraform.tfvars
  4. Edit values:      vim terraform/terraform.tfvars
  5. Initialize:       cd terraform && terraform init
  6. Preview:          terraform plan
  7. Apply:            terraform apply
        """,
    )
    parser.add_argument(
        "-i", "--input", required=True,
        help="Input JSON inventory file (from export_vms.py)",
    )
    parser.add_argument(
        "--output-dir", default="terraform",
        help="Output directory for .tf files (default: ./terraform)",
    )
    parser.add_argument(
        "--preview", action="store_true",
        help="Show what would be generated without writing files",
    )
    parser.add_argument(
        "--storage-profile", default=os.getenv("DEST_STORAGE_PROFILE", ""),
        help="Destination storage profile name",
    )

    args = parser.parse_args()

    # Validate input file
    if not os.path.isfile(args.input):
        parser.error(f"Input file not found: {args.input}")

    return args


def main():
    args = parse_args()

    # Load inventory
    print(f"\n📂 Loading inventory from: {args.input}")
    try:
        with open(args.input, "r", encoding="utf-8") as f:
            inventory = json.load(f)
    except json.JSONDecodeError as exc:
        print(f"\n✗ Invalid JSON in {args.input}: {exc}")
        sys.exit(1)

    if "vms" not in inventory:
        print(f"\n✗ Invalid inventory format: missing 'vms' key")
        sys.exit(1)

    if not inventory["vms"]:
        print(f"\n✗ No VMs found in inventory")
        sys.exit(1)

    vm_count = len(inventory["vms"])
    print(f"  Found {vm_count} VM(s) in inventory")

    # Config from args/env
    config = {
        "storage_profile": args.storage_profile,
    }

    # Preview or generate
    if args.preview:
        print_preview(inventory, config)
    else:
        print_preview(inventory, config)

        print(f"\n📝 Generating Terraform files in: {args.output_dir}/\n")
        files = generate_all(inventory, args.output_dir, config)

        for f in files:
            print(f"  ✔ {f}")

        print(f"\n✅ Generated {len(files)} file(s)")

        # Next steps
        print(f"""
┌─────────────────────────────────────────────────────────────────────┐
│  NEXT STEPS                                                         │
├─────────────────────────────────────────────────────────────────────┤
│                                                                     │
│  1. Copy and edit the variables file:                               │
│     cp {args.output_dir}/terraform.tfvars.example \\
│        {args.output_dir}/terraform.tfvars
│     Then edit terraform.tfvars with your destination VCD details.   │
│                                                                     │
│  2. Initialize Terraform:                                           │
│     cd {args.output_dir}
│     terraform init                                                  │
│                                                                     │
│  3. Review the execution plan (DRY RUN):                            │
│     terraform plan                                                  │
│                                                                     │
│  4. Apply (creates infrastructure):                                 │
│     terraform apply                                                 │
│                                                                     │
│  ⚠  VMs will be created powered OFF.                                │
│     Migrate data before powering on.                                │
│                                                                     │
└─────────────────────────────────────────────────────────────────────┘
""")


if __name__ == "__main__":
    main()
