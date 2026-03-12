# VCD-to-VCD Migration Toolkit

Migrate virtual machine infrastructure from one VMware Cloud Director environment to another using Terraform.

**Source:** Educloud (VMware Cloud Director)
**Destination:** ThinkOn (VMware Cloud Director)

---

## How It Works

```
┌──────────────┐     export_vms.py      ┌──────────────┐   generate_terraform.py   ┌──────────────┐
│   Educloud   │ ──── VCD REST API ───▶ │ inventory.json│ ─────────────────────────▶│  .tf files   │
│  (Source)    │                         │              │                            │              │
└──────────────┘                         └──────────────┘                            └──────┬───────┘
                                                                                           │
                                                                                    terraform apply
                                                                                           │
                                                                                    ┌──────▼───────┐
                                                                                    │   ThinkOn    │
                                                                                    │ (Destination)│
                                                                                    └──────────────┘
```

**Step 1** — `export_vms.py` connects to the source VCD API and exports every VM's specs (name, vCPUs, RAM, disks, networks, IPs) into a JSON file.

**Step 2** — `generate_terraform.py` reads that JSON and produces ready-to-use Terraform configuration files targeting the destination VCD.

**Step 3** — You review the plan, fill in destination-specific values, and run `terraform apply` to create matching infrastructure on ThinkOn.

> **Important:** Terraform creates the VM *shells* (compute, disk, network). The actual OS and data must be migrated separately (see [Data Migration](#data-migration) below).

---

## Prerequisites

| Tool | Version | Purpose |
|------|---------|---------|
| Python | 3.8+ | Run export and generator scripts |
| Terraform | 1.5+ | Infrastructure provisioning |
| `requests` | 2.28+ | Python HTTP library for VCD API |
| VCD API access | v36.0+ | Both source and destination environments |

**Install Python dependencies:**

```bash
pip install -r requirements.txt
```

**Install Terraform:**

```bash
# macOS (Homebrew)
brew install terraform

# Ubuntu/Debian
sudo apt-get install -y gnupg software-properties-common
wget -O- https://apt.releases.hashicorp.com/gpg | gpg --dearmor | sudo tee /usr/share/keyrings/hashicorp-archive-keyring.gpg
echo "deb [signed-by=/usr/share/keyrings/hashicorp-archive-keyring.gpg] https://apt.releases.hashicorp.com $(lsb_release -cs) main" | sudo tee /etc/apt/sources.list.d/hashicorp.list
sudo apt-get update && sudo apt-get install terraform

# Verify
terraform --version
```

---

## Quick Start

### 1. Export VM Inventory from Educloud

```bash
# Using command-line arguments
python3 export_vms.py \
  --url https://vcd.educloud.example.com \
  --org BCnet-Org \
  --user administrator \
  --vdc BCnet-VDC \
  -o inventory.json

# Or using a .env file (copy and edit .env.example)
cp .env.example .env
vim .env
python3 export_vms.py -o inventory.json
```

You'll be prompted for your password if not set. The script will:
- Authenticate to the VCD API
- Query all VMs (with pagination)
- Fetch detailed specs for each VM (CPU, RAM, every disk, every NIC)
- Write everything to `inventory.json`
- Print a summary table

**Options:**
- `--no-powered-off` — Skip powered-off VMs
- `--no-verify-ssl` — Skip SSL verification (for self-signed certs)
- `--vdc MyVDC` — Filter to a specific Virtual Data Center

### 2. Generate Terraform Configuration

```bash
python3 generate_terraform.py -i inventory.json

# Preview only (no files written)
python3 generate_terraform.py -i inventory.json --preview
```

This creates a `terraform/` directory with:

| File | Purpose |
|------|---------|
| `provider.tf` | VCD Terraform provider configuration |
| `variables.tf` | All input variable definitions |
| `terraform.tfvars.example` | Template for your destination values |
| `outputs.tf` | Output definitions (VM IPs after creation) |
| `vapp_*.tf` | One file per vApp with its VM resources |

### 3. Configure Destination Values

```bash
cd terraform
cp terraform.tfvars.example terraform.tfvars
vim terraform.tfvars
```

**You must configure:**

- **VCD connection** — URL, org, user, VDC for ThinkOn
- **`template_map`** — Map each source OS type to a catalog template available on ThinkOn
- **`network_map`** — Map source network names to destination network names
- **`ip_allocation_mode`** — `MANUAL` to preserve IPs, `DHCP` to get new ones

### 4. Initialize and Apply Terraform

```bash
# Download the VCD provider
terraform init

# Review what will be created (DRY RUN — no changes made)
terraform plan

# Create the infrastructure
terraform apply
```

> **Terraform will ask for confirmation before making any changes.** Always review the plan output carefully.

---

## Terraform Concepts for Beginners

### What is Terraform?

Terraform is an "infrastructure as code" tool. You describe what infrastructure you want in `.tf` files, and Terraform figures out how to create it. Key ideas:

- **Declarative** — You describe the desired end state, not step-by-step instructions
- **Plan before apply** — `terraform plan` shows exactly what will change before anything happens
- **State file** — Terraform keeps a `terraform.tfstate` file tracking what it has created. **Don't delete this file** or Terraform won't know what already exists
- **Idempotent** — Running `terraform apply` again after no changes does nothing

### Key Commands

```bash
terraform init      # Download providers, set up working directory (run once)
terraform plan      # Preview changes (safe, read-only)
terraform apply     # Create/update infrastructure (asks for confirmation)
terraform destroy   # Delete everything Terraform created (asks for confirmation)
terraform state list   # Show all resources Terraform is managing
terraform show         # Show current state details
```

### File Structure

Terraform reads ALL `.tf` files in a directory as one configuration. The filenames are for your organization only — Terraform doesn't care what they're called.

```
terraform/
├── provider.tf              # How to connect to VCD
├── variables.tf             # What inputs are needed
├── terraform.tfvars         # Your actual values (NEVER commit this)
├── terraform.tfvars.example # Template for values
├── outputs.tf               # What info to show after apply
├── vapp_web_stack.tf        # Resources for web-stack vApp
├── vapp_infra_services.tf   # Resources for infra-services vApp
├── terraform.tfstate        # State file (auto-managed, don't edit)
└── .terraform/              # Provider binaries (auto-managed)
```

### Variables and Secrets

**Never hardcode credentials in `.tf` files.** Use one of these methods:

```bash
# Option 1: terraform.tfvars file (excluded from git via .gitignore)
vcd_password = "my-secret-password"

# Option 2: Environment variable (recommended for CI/CD)
export TF_VAR_vcd_password="my-secret-password"
terraform apply

# Option 3: Prompted at runtime (most secure for interactive use)
# Just don't set vcd_password anywhere — Terraform will ask
```

---

## Data Migration

Terraform creates VM shells with the right specs, but you still need to migrate the actual OS and data. Here are your options, from simplest to most robust:

### Option A: OVF/OVA Export + Import (Recommended for small environments)

1. Export each VM as an OVA from Educloud (VCD UI → VM → Download OVA)
2. Upload OVA to ThinkOn's catalog
3. Update `template_map` in `terraform.tfvars` to point to the imported OVAs
4. Run `terraform apply` — VMs will be created from the imported images

**Pros:** Complete OS + data in one step
**Cons:** Large file transfers, requires downtime for consistency

### Option B: Fresh OS + rsync (Recommended for Linux servers)

1. Create VMs with Terraform using standard OS templates
2. Power on the new VMs
3. Use `rsync` to sync data from old to new:

```bash
# From the new VM (or a jump host):
rsync -avzP --exclude='/proc' --exclude='/sys' --exclude='/dev' \
  root@old-server:/important-data/ /important-data/
```

**Pros:** Minimal downtime, works across networks
**Cons:** Requires reconfiguring services, doesn't transfer OS customizations

### Option C: Block-Level Clone (Advanced)

For large databases or complex setups, use backup/restore tools:
- MySQL: `mysqldump` + restore, or replication
- PostgreSQL: `pg_dump` + restore
- Files: `rsync` or backup software

---

## Project Structure

```
vcd-migration/
├── README.md                 # This file
├── requirements.txt          # Python dependencies
├── .env.example              # Environment config template
├── .gitignore                # Git exclusions
├── export_vms.py             # Step 1: Export from source VCD
├── generate_terraform.py     # Step 2: Generate Terraform
├── sample_inventory.json     # Example inventory for testing
└── terraform/                # Step 3: Generated Terraform files
    ├── provider.tf
    ├── variables.tf
    ├── terraform.tfvars.example
    ├── outputs.tf
    └── vapp_*.tf
```

---

## Best Practices

### Before You Start

- [ ] Document all VMs, their purposes, and dependencies
- [ ] Verify you have VCD API access on both source and destination
- [ ] Confirm the destination VDC has enough resources (vCPU, RAM, storage)
- [ ] Set up catalog templates on ThinkOn matching your source OS types
- [ ] Create the destination org networks matching your network design
- [ ] Test with a single non-critical VM first

### During Migration

- [ ] Export the inventory and review it carefully before generating Terraform
- [ ] Always run `terraform plan` before `terraform apply`
- [ ] Migrate one vApp at a time if possible
- [ ] Keep VMs powered off until data migration is complete
- [ ] Verify network connectivity before migrating services

### After Migration

- [ ] Test each service thoroughly before decommissioning source VMs
- [ ] Update DNS records if IP addresses changed
- [ ] Set `prevent_destroy = true` in lifecycle blocks for production VMs
- [ ] Store `terraform.tfstate` securely (consider a remote backend)
- [ ] Keep the inventory JSON as documentation

### Security

- Never commit `.env`, `terraform.tfvars`, or `terraform.tfstate` to Git
- Use environment variables for passwords in CI/CD
- Restrict VCD API user permissions to the minimum needed
- Consider using a Terraform remote backend (S3, Azure Blob, etc.) for state

---

## Troubleshooting

### Export Script Issues

| Problem | Solution |
|---------|----------|
| `Connection failed` | Check URL, firewall rules, VPN |
| `Authentication failed` | Verify user@org and password, check account isn't locked |
| `No VMs found` | Check `--vdc` name matches exactly, or omit it to search all VDCs |
| SSL errors | Use `--no-verify-ssl` for self-signed certificates |
| Timeout | Some VCD instances are slow; the script uses 30s timeout by default |

### Terraform Issues

| Problem | Solution |
|---------|----------|
| `terraform init` fails | Check internet access; proxy may be needed |
| `Error: catalog not found` | Verify `catalog_name` in terraform.tfvars |
| `Error: template not found` | Check `template_map` values match actual catalog items |
| `Error: network not found` | Verify `network_map` destination names exist |
| `Error: IP already in use` | Another VM already has that IP; change IP or use DHCP |
| `Error: insufficient resources` | Destination VDC doesn't have enough quota |
| State lock error | Another `terraform apply` is running; wait or use `terraform force-unlock` |

### VCD API Version

If the export script fails with unexpected errors, the API version might not match. Common versions:

| VCD Version | API Version |
|-------------|-------------|
| 10.2 | 35.0 |
| 10.3 | 36.0 (default) |
| 10.4 | 37.0 |
| 10.5 | 38.0 |

Use `--api-version 37.0` to change it.

---

## Testing Without a Live VCD

Use the included `sample_inventory.json` to test the generator:

```bash
# Generate Terraform from sample data
python3 generate_terraform.py -i sample_inventory.json

# Preview only
python3 generate_terraform.py -i sample_inventory.json --preview
```

This lets you inspect the generated `.tf` files and understand the structure before connecting to a live environment.

---

## License

Internal tool for BCnet infrastructure migration.
