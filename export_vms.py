#!/usr/bin/env python3
"""
export_vms.py — Export VM inventory from VMware Cloud Director (VCD).

Connects to the VCD REST API, retrieves all VM specifications,
and writes a structured JSON inventory file for use with generate_terraform.py.

Usage:
    python3 export_vms.py --url https://vcd.educloud.example.com \
                          --org MyOrg --user admin --vdc MyVDC \
                          -o inventory.json

Requirements:
    pip install requests python-dotenv
"""

import argparse
import json
import os
import sys
import time
import xml.etree.ElementTree as ET
from datetime import datetime, timezone
from getpass import getpass
from urllib.parse import urljoin

try:
    import requests
    import urllib3
except ImportError:
    print("Error: Required packages not installed.")
    print("Run:  pip install requests urllib3 python-dotenv")
    sys.exit(1)

try:
    from dotenv import load_dotenv
    load_dotenv()
except ImportError:
    pass  # dotenv is optional; user can set env vars directly

# Suppress SSL warnings for self-signed certs (common in private clouds)
urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------
VCD_NS = "{http://www.vmware.com/vcloud/v1.5}"
OVF_NS = "{http://schemas.dmtf.org/ovf/envelope/1}"
RASD_NS = "{http://schemas.dmtf.org/wbem/wscim/1/cim-schema/2/CIM_ResourceAllocationSettingData}"

RESOURCE_TYPES = {
    "3": "cpu",
    "4": "memory",
    "6": "scsi_controller",
    "10": "network_adapter",
    "17": "hard_disk",
}

VM_STATUS_MAP = {
    "-1": "FAILED_CREATION",
    "0": "UNRESOLVED",
    "1": "RESOLVED",
    "3": "SUSPENDED",
    "4": "POWERED_ON",
    "5": "WAITING_FOR_INPUT",
    "6": "UNKNOWN",
    "7": "UNRECOGNIZED",
    "8": "POWERED_OFF",
    "9": "INCONSISTENT_STATE",
    "10": "MIXED",
}


# ---------------------------------------------------------------------------
# VCD API Client
# ---------------------------------------------------------------------------
class VCDClient:
    """Minimal VMware Cloud Director REST API client."""

    def __init__(self, base_url, org, user, password, api_version="36.0",
                 verify_ssl=True, timeout=30):
        self.base_url = base_url.rstrip("/")
        self.org = org
        self.user = user
        self.password = password
        self.api_version = api_version
        self.verify_ssl = verify_ssl
        self.timeout = timeout
        self.session = requests.Session()
        self.auth_token = None

    # -- Authentication -----------------------------------------------------

    def login(self):
        """Authenticate and obtain a session token."""
        url = f"{self.base_url}/api/sessions"
        headers = {
            "Accept": f"application/*+json;version={self.api_version}",
        }
        try:
            resp = self.session.post(
                url,
                headers=headers,
                auth=(f"{self.user}@{self.org}", self.password),
                verify=self.verify_ssl,
                timeout=self.timeout,
            )
        except requests.exceptions.ConnectionError as exc:
            print(f"\n✗ Connection failed to {self.base_url}")
            print(f"  {exc}")
            sys.exit(1)
        except requests.exceptions.Timeout:
            print(f"\n✗ Connection timed out after {self.timeout}s")
            sys.exit(1)

        if resp.status_code == 401:
            print("\n✗ Authentication failed — check username, password, and org.")
            sys.exit(1)
        if resp.status_code == 403:
            print("\n✗ Access denied — your account may lack API access.")
            sys.exit(1)
        if resp.status_code not in (200, 201):
            print(f"\n✗ Login failed with HTTP {resp.status_code}")
            print(f"  Response: {resp.text[:500]}")
            sys.exit(1)

        # Token may be in different headers depending on VCD version
        self.auth_token = (
            resp.headers.get("x-vcloud-authorization")
            or resp.headers.get("X-VMWARE-VCLOUD-ACCESS-TOKEN")
        )
        if not self.auth_token:
            print("\n✗ Login succeeded but no auth token received.")
            print("  Check your VCD API version setting.")
            sys.exit(1)

        self.session.headers.update({
            "x-vcloud-authorization": self.auth_token,
            "Accept": f"application/*+json;version={self.api_version}",
        })
        return True

    def logout(self):
        """End the API session."""
        try:
            self.session.delete(
                f"{self.base_url}/api/session",
                verify=self.verify_ssl,
                timeout=10,
            )
        except Exception:
            pass  # Best-effort logout

    # -- API Helpers --------------------------------------------------------

    def _get_json(self, url):
        """GET request returning parsed JSON."""
        resp = self.session.get(
            url, verify=self.verify_ssl, timeout=self.timeout
        )
        if resp.status_code == 403:
            print(f"\n✗ Access denied: {url}")
            return None
        if resp.status_code != 200:
            print(f"\n⚠ HTTP {resp.status_code} for {url}")
            return None
        try:
            return resp.json()
        except Exception:
            return None

    def _get_xml(self, url):
        """GET request returning parsed XML ElementTree root."""
        headers = {
            "x-vcloud-authorization": self.auth_token,
            "Accept": f"application/*+xml;version={self.api_version}",
        }
        resp = self.session.get(
            url, headers=headers, verify=self.verify_ssl, timeout=self.timeout
        )
        if resp.status_code != 200:
            print(f"\n⚠ HTTP {resp.status_code} for {url}")
            return None
        try:
            return ET.fromstring(resp.content)
        except ET.ParseError as exc:
            print(f"\n⚠ XML parse error: {exc}")
            return None

    # -- VM Listing ---------------------------------------------------------

    def list_vms(self, vdc_name=None):
        """
        Query all VMs. Returns a list of VM summary records.
        Handles pagination automatically.
        """
        vms = []
        page = 1
        page_size = 128

        while True:
            url = (
                f"{self.base_url}/api/query?type=vm&format=records"
                f"&pageSize={page_size}&page={page}"
            )
            if vdc_name:
                url += f"&filter=(vdcName=={vdc_name})"

            data = self._get_json(url)
            if not data:
                break

            records = data.get("record", [])
            if not records:
                break

            vms.extend(records)

            total = int(data.get("total", 0))
            if len(vms) >= total:
                break
            page += 1

        return vms

    # -- VM Details ---------------------------------------------------------

    def get_vm_details(self, vm_href):
        """
        Fetch detailed VM info including disks and network connections.
        Uses XML API for reliable hardware section parsing.
        """
        root = self._get_xml(vm_href)
        if root is None:
            return None

        details = {
            "disks": [],
            "nics": [],
            "guest_os": "",
            "storage_profile": "",
            "description": "",
        }

        # Description
        desc_el = root.find(f"{VCD_NS}Description")
        if desc_el is not None and desc_el.text:
            details["description"] = desc_el.text.strip()

        # Guest OS (from OperatingSystemSection)
        os_section = root.find(f".//{OVF_NS}OperatingSystemSection")
        if os_section is not None:
            os_desc = os_section.find(f"{OVF_NS}Description")
            if os_desc is not None and os_desc.text:
                details["guest_os"] = os_desc.text.strip()
            # Also check the osType attribute
            os_type = os_section.get(f"{VCD_NS}osType", "")
            if os_type and not details["guest_os"]:
                details["guest_os"] = os_type

        # Storage Profile
        sp_el = root.find(f"{VCD_NS}StorageProfile")
        if sp_el is not None:
            details["storage_profile"] = sp_el.get("name", "")

        # Virtual Hardware Section — disks, NICs, etc.
        hw_section = root.find(f".//{OVF_NS}VirtualHardwareSection")
        if hw_section is not None:
            for item in hw_section.findall(f"{OVF_NS}Item"):
                res_type_el = item.find(f"{RASD_NS}ResourceType")
                if res_type_el is None:
                    continue
                res_type = res_type_el.text

                if res_type == "17":  # Hard disk
                    disk = self._parse_disk(item)
                    if disk:
                        details["disks"].append(disk)

                elif res_type == "10":  # Network adapter
                    nic = self._parse_nic_hw(item)
                    if nic:
                        details["nics"].append(nic)

        # Network Connection Section — IP addresses and allocation
        net_section = root.find(f".//{VCD_NS}NetworkConnectionSection")
        if net_section is not None:
            primary_idx = None
            primary_el = net_section.find(f"{VCD_NS}PrimaryNetworkConnectionIndex")
            if primary_el is not None and primary_el.text:
                primary_idx = primary_el.text

            for nc in net_section.findall(f"{VCD_NS}NetworkConnection"):
                idx = nc.get("needsCustomization", "")
                net_idx_el = nc.find(f"{VCD_NS}NetworkConnectionIndex")
                net_idx = net_idx_el.text if net_idx_el is not None else None

                ip_el = nc.find(f"{VCD_NS}IpAddress")
                mode_el = nc.find(f"{VCD_NS}IpAddressAllocationMode")
                mac_el = nc.find(f"{VCD_NS}MACAddress")
                connected_el = nc.find(f"{VCD_NS}IsConnected")
                adapter_el = nc.find(f"{VCD_NS}NetworkAdapterType")

                nic_info = {
                    "network": nc.get("network", "none"),
                    "ip_address": ip_el.text if ip_el is not None else "",
                    "allocation_mode": mode_el.text if mode_el is not None else "DHCP",
                    "mac_address": mac_el.text if mac_el is not None else "",
                    "is_connected": (
                        connected_el.text.lower() == "true"
                        if connected_el is not None else True
                    ),
                    "is_primary": (net_idx == primary_idx) if net_idx else False,
                    "adapter_type": adapter_el.text if adapter_el is not None else "",
                    "nic_index": int(net_idx) if net_idx else 0,
                }
                # Merge into existing NIC list or add
                self._merge_nic_info(details["nics"], nic_info)

        # Sort disks by bus:unit
        details["disks"].sort(key=lambda d: (d.get("bus_number", 0),
                                              d.get("unit_number", 0)))

        return details

    @staticmethod
    def _parse_disk(item):
        """Parse a hard disk item from VirtualHardwareSection."""
        host_res = item.find(f"{RASD_NS}HostResource")
        capacity_mb = 0
        bus_type = "paravirtual"
        bus_sub_type = ""

        if host_res is not None:
            cap = host_res.get(f"{VCD_NS}capacity")
            if cap:
                capacity_mb = int(cap)
            bus_type_val = host_res.get(f"{VCD_NS}busType", "6")
            bus_sub_type = host_res.get(f"{VCD_NS}busSubType", "")
            bus_type_map = {
                "5": "ide",
                "6": "paravirtual",
                "20": "sata",
            }
            bus_type = bus_type_map.get(bus_type_val, "paravirtual")

        addr_el = item.find(f"{RASD_NS}AddressOnParent")
        parent_el = item.find(f"{RASD_NS}Parent")
        name_el = item.find(f"{RASD_NS}ElementName")
        instance_el = item.find(f"{RASD_NS}InstanceID")

        # Determine bus_number from Parent (SCSI controller instance)
        # Typically the SCSI controller InstanceID maps to bus_number
        bus_number = 0
        if parent_el is not None and parent_el.text:
            # Parent references the controller's InstanceID
            # Controllers are usually numbered 0, 1, 2...
            # We'll use a simple heuristic: subtract the base controller ID
            try:
                parent_id = int(parent_el.text)
                # Common pattern: controller IDs start at 2 or 3
                if parent_id >= 2:
                    bus_number = parent_id - 2
            except ValueError:
                bus_number = 0

        return {
            "name": name_el.text if name_el is not None else "disk",
            "capacity_mb": capacity_mb,
            "bus_type": bus_type,
            "bus_sub_type": bus_sub_type,
            "bus_number": bus_number,
            "unit_number": int(addr_el.text) if addr_el is not None else 0,
            "instance_id": instance_el.text if instance_el is not None else "",
        }

    @staticmethod
    def _parse_nic_hw(item):
        """Parse a network adapter item from VirtualHardwareSection."""
        name_el = item.find(f"{RASD_NS}ElementName")
        addr_el = item.find(f"{RASD_NS}Address")  # MAC
        conn_el = item.find(f"{RASD_NS}Connection")
        sub_type_el = item.find(f"{RASD_NS}ResourceSubType")
        addr_on_parent = item.find(f"{RASD_NS}AddressOnParent")

        return {
            "network": conn_el.text if conn_el is not None else "none",
            "mac_address": addr_el.text if addr_el is not None else "",
            "adapter_type": sub_type_el.text if sub_type_el is not None else "",
            "nic_index": int(addr_on_parent.text) if addr_on_parent is not None else 0,
        }

    @staticmethod
    def _merge_nic_info(nic_list, net_info):
        """
        Merge NetworkConnectionSection data into existing NIC list
        from VirtualHardwareSection, matching by nic_index.
        """
        for nic in nic_list:
            if nic.get("nic_index") == net_info.get("nic_index"):
                nic.update({
                    k: v for k, v in net_info.items() if v
                })
                return
        # No match found — add as new entry
        nic_list.append(net_info)


# ---------------------------------------------------------------------------
# Inventory Builder
# ---------------------------------------------------------------------------
def build_inventory(client, vdc_name=None, include_powered_off=True,
                    progress=True):
    """
    Build a complete VM inventory from VCD.

    Returns a dict with metadata and a list of VM specs.
    """
    print("\n📋 Querying VM list...")
    vm_records = client.list_vms(vdc_name=vdc_name)

    if not vm_records:
        print("  No VMs found.")
        return {"metadata": {}, "vms": []}

    print(f"  Found {len(vm_records)} VM(s)")

    # Filter powered-off if requested
    if not include_powered_off:
        before = len(vm_records)
        vm_records = [
            v for v in vm_records
            if v.get("status") in ("POWERED_ON", "4")
        ]
        skipped = before - len(vm_records)
        if skipped:
            print(f"  Skipped {skipped} powered-off VM(s)")

    vms = []
    total = len(vm_records)

    for i, record in enumerate(vm_records, 1):
        vm_name = record.get("name", "unknown")
        vapp_name = record.get("containerName", "unknown")

        if progress:
            pct = int(i / total * 100)
            bar = "█" * (pct // 5) + "░" * (20 - pct // 5)
            print(f"\r  [{bar}] {pct:3d}% ({i}/{total}) {vm_name:<30s}", end="", flush=True)

        # Basic info from query record
        vm_info = {
            "name": vm_name,
            "vapp_name": vapp_name,
            "vdc_name": record.get("vdcName", vdc_name or ""),
            "vcpus": int(record.get("numberOfCpus", 0)),
            "memory_mb": int(record.get("memoryMB", 0)),
            "status": record.get("status", "UNKNOWN"),
            "is_deployed": record.get("isDeployed", False),
            "guest_os": record.get("guestOs", ""),
            "description": "",
            "storage_profile": "",
            "disks": [],
            "networks": [],
            "total_disk_mb": 0,
        }

        # Normalize status
        if vm_info["status"] in VM_STATUS_MAP:
            vm_info["status"] = VM_STATUS_MAP[vm_info["status"]]

        # Fetch detailed info (disks, NICs)
        href = record.get("href", "")
        if href:
            details = client.get_vm_details(href)
            if details:
                vm_info["disks"] = details["disks"]
                vm_info["networks"] = details["nics"]
                vm_info["total_disk_mb"] = sum(
                    d.get("capacity_mb", 0) for d in details["disks"]
                )
                if details["guest_os"]:
                    vm_info["guest_os"] = details["guest_os"]
                if details["storage_profile"]:
                    vm_info["storage_profile"] = details["storage_profile"]
                if details["description"]:
                    vm_info["description"] = details["description"]

        vms.append(vm_info)

    if progress:
        print()  # newline after progress bar

    # Sort by vApp name, then VM name
    vms.sort(key=lambda v: (v["vapp_name"].lower(), v["name"].lower()))

    # Build metadata
    metadata = {
        "source_url": client.base_url,
        "source_org": client.org,
        "source_vdc": vdc_name or "all",
        "exported_at": datetime.now(timezone.utc).isoformat(),
        "total_vms": len(vms),
        "total_vcpus": sum(v["vcpus"] for v in vms),
        "total_memory_mb": sum(v["memory_mb"] for v in vms),
        "total_disk_mb": sum(v["total_disk_mb"] for v in vms),
        "vapps": sorted(set(v["vapp_name"] for v in vms)),
    }

    return {"metadata": metadata, "vms": vms}


# ---------------------------------------------------------------------------
# Output & Display
# ---------------------------------------------------------------------------
def print_summary(inventory):
    """Print a human-readable summary of the inventory."""
    meta = inventory["metadata"]
    vms = inventory["vms"]

    if not vms:
        print("\n  No VMs to display.")
        return

    print("\n" + "=" * 72)
    print("  VM INVENTORY SUMMARY")
    print("=" * 72)
    print(f"  Source:     {meta.get('source_url', 'N/A')}")
    print(f"  Org:        {meta.get('source_org', 'N/A')}")
    print(f"  VDC:        {meta.get('source_vdc', 'N/A')}")
    print(f"  Exported:   {meta.get('exported_at', 'N/A')}")
    print("-" * 72)
    print(f"  Total VMs:        {meta['total_vms']}")
    print(f"  Total vCPUs:      {meta['total_vcpus']}")
    print(f"  Total RAM:        {meta['total_memory_mb']:,} MB "
          f"({meta['total_memory_mb'] / 1024:.1f} GB)")
    print(f"  Total Disk:       {meta['total_disk_mb']:,} MB "
          f"({meta['total_disk_mb'] / 1024:.1f} GB)")
    print(f"  vApps:            {len(meta['vapps'])}")
    print("-" * 72)

    # Table header
    print(f"  {'VM Name':<28s} {'vApp':<18s} {'CPU':>4s} {'RAM MB':>8s} "
          f"{'Disk MB':>10s} {'IP':<16s} {'Status':<10s}")
    print("  " + "-" * 98)

    current_vapp = None
    for vm in vms:
        if vm["vapp_name"] != current_vapp:
            current_vapp = vm["vapp_name"]

        # Get primary IP
        primary_ip = ""
        for nic in vm.get("networks", []):
            if nic.get("is_primary") or not primary_ip:
                ip = nic.get("ip_address", "")
                if ip:
                    primary_ip = ip

        print(f"  {vm['name']:<28s} {vm['vapp_name']:<18s} "
              f"{vm['vcpus']:>4d} {vm['memory_mb']:>8,d} "
              f"{vm['total_disk_mb']:>10,d} {primary_ip:<16s} "
              f"{vm['status']:<10s}")

    print("=" * 72)


def write_inventory(inventory, output_path):
    """Write inventory to JSON file."""
    with open(output_path, "w", encoding="utf-8") as f:
        json.dump(inventory, f, indent=2, ensure_ascii=False)
    size_kb = os.path.getsize(output_path) / 1024
    print(f"\n✔ Inventory written to: {output_path} ({size_kb:.1f} KB)")


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------
def parse_args():
    parser = argparse.ArgumentParser(
        description="Export VM inventory from VMware Cloud Director",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
Examples:
  %(prog)s --url https://vcd.example.com --org MyOrg --user admin --vdc MyVDC
  %(prog)s --url https://vcd.example.com --org MyOrg --user admin -o my_vms.json
  %(prog)s --url https://vcd.example.com --org MyOrg --user admin --no-powered-off

Environment variables (or .env file):
  SOURCE_VCD_URL, SOURCE_VCD_ORG, SOURCE_VCD_USER, SOURCE_VCD_PASSWORD,
  SOURCE_VCD_VDC, SOURCE_VCD_API_VERSION
        """,
    )
    parser.add_argument(
        "--url", default=os.getenv("SOURCE_VCD_URL"),
        help="VCD URL (e.g., https://vcd.example.com)",
    )
    parser.add_argument(
        "--org", default=os.getenv("SOURCE_VCD_ORG"),
        help="VCD organization name",
    )
    parser.add_argument(
        "--user", default=os.getenv("SOURCE_VCD_USER"),
        help="VCD username",
    )
    parser.add_argument(
        "--password", default=os.getenv("SOURCE_VCD_PASSWORD"),
        help="VCD password (will prompt if not provided)",
    )
    parser.add_argument(
        "--vdc", default=os.getenv("SOURCE_VCD_VDC"),
        help="Virtual Data Center name (optional, filters VMs to this VDC)",
    )
    parser.add_argument(
        "--api-version", default=os.getenv("SOURCE_VCD_API_VERSION", "36.0"),
        help="VCD API version (default: 36.0)",
    )
    parser.add_argument(
        "-o", "--output", default="inventory.json",
        help="Output JSON file path (default: inventory.json)",
    )
    parser.add_argument(
        "--no-powered-off", action="store_true",
        help="Exclude powered-off VMs",
    )
    parser.add_argument(
        "--no-verify-ssl", action="store_true",
        help="Skip SSL certificate verification (for self-signed certs)",
    )
    parser.add_argument(
        "--no-progress", action="store_true",
        help="Disable progress bar",
    )

    args = parser.parse_args()

    # Validate required fields
    missing = []
    if not args.url:
        missing.append("--url (or SOURCE_VCD_URL)")
    if not args.org:
        missing.append("--org (or SOURCE_VCD_ORG)")
    if not args.user:
        missing.append("--user (or SOURCE_VCD_USER)")

    if missing:
        parser.error(
            "Missing required arguments:\n  " + "\n  ".join(missing)
            + "\n\nSet them via CLI flags, environment variables, or a .env file."
        )

    # Prompt for password if not provided
    if not args.password:
        args.password = getpass(f"Password for {args.user}@{args.org}: ")

    return args


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------
def main():
    args = parse_args()

    print(f"\n🔌 Connecting to {args.url}")
    print(f"   Org: {args.org}  |  User: {args.user}  |  API: v{args.api_version}")
    if args.vdc:
        print(f"   VDC: {args.vdc}")

    client = VCDClient(
        base_url=args.url,
        org=args.org,
        user=args.user,
        password=args.password,
        api_version=args.api_version,
        verify_ssl=not args.no_verify_ssl,
    )

    # Login
    print("\n🔑 Authenticating...", end=" ", flush=True)
    client.login()
    print("OK")

    try:
        # Build inventory
        inventory = build_inventory(
            client,
            vdc_name=args.vdc,
            include_powered_off=not args.no_powered_off,
            progress=not args.no_progress,
        )

        # Display summary
        print_summary(inventory)

        # Write output
        write_inventory(inventory, args.output)

        print(f"\n✔ Next step: python3 generate_terraform.py -i {args.output}\n")

    finally:
        client.logout()


if __name__ == "__main__":
    main()
