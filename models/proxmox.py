"""
Pydantic models for Proxmox datacenter registration, node, and PCE responses.
"""
from __future__ import annotations

from datetime import datetime
from typing import Optional

from pydantic import BaseModel, Field


# ── Request / Create ───────────────────────────────────────────────────────────

class ProxmoxDatacenterCreate(BaseModel):
    name: str                           = Field(..., min_length=1, max_length=128, description="Human-friendly label")
    host: str                           = Field(..., description="IP or hostname of the Proxmox node")
    port: int                           = Field(8006, description="HTTPS API port")
    username: str                       = Field("root@pam", description="Proxmox username (realm included)")
    password: str                       = Field(..., description="Proxmox password — stored but never returned")
    verify_ssl: bool                    = Field(False, description="Verify TLS certificate")


# ── Output ─────────────────────────────────────────────────────────────────────

class ProxmoxDatacenterOut(BaseModel):
    """Public-safe datacenter record (no password)."""
    id: str
    name: str
    host: str
    port: int
    username: str
    verify_ssl: bool
    status: str
    cluster_name: Optional[str]         = None
    node_count: int                     = 0
    default_vm_storage: Optional[str]   = None   # preferred pool for VM disks
    default_iso_storage: Optional[str]  = None   # preferred pool for ISOs
    template_vmid: Optional[int]        = None   # cloud-init template VMID (default 9000)
    created_at: datetime
    updated_at: datetime


# ── Node ───────────────────────────────────────────────────────────────────────

class ProxmoxNodeOut(BaseModel):
    """Human-readable representation of a Proxmox node."""
    node: str
    status: str
    cpu_percent: float                  = Field(0.0, description="CPU usage as 0–100%")
    maxcpu: int                         = Field(1,   description="Number of logical CPUs")
    mem_gb: float                       = Field(0.0, description="Used RAM in GB")
    maxmem_gb: float                    = Field(0.0, description="Total RAM in GB")
    disk_gb: float                      = Field(0.0, description="Used local storage in GB")
    maxdisk_gb: float                   = Field(0.0, description="Total local storage in GB")
    uptime_hours: float                 = Field(0.0, description="Node uptime in hours")
    ip: Optional[str]                   = Field(None, description="Primary IP address")


# ── PCE (Proxmox Compute Environment) ─────────────────────────────────────────

class ProxmoxPCEOut(BaseModel):
    """Human-readable representation of a Proxmox VM (QEMU) or container (LXC)."""
    vmid: int
    name: str
    node: str
    type: str                           = Field(..., description="'qemu' or 'lxc'")
    status: str                         = Field(..., description="'running', 'stopped', or 'paused'")
    cpus: int                           = Field(0,   description="Number of virtual CPUs")
    cpu_percent: float                  = Field(0.0, description="CPU usage as 0–100%")
    mem_gb: float                       = Field(0.0, description="Used RAM in GB")
    maxmem_gb: float                    = Field(0.0, description="Total allocated RAM in GB")
    disk_gb: float                      = Field(0.0, description="Used disk in GB")
    maxdisk_gb: float                   = Field(0.0, description="Total allocated disk in GB")
    uptime_hours: float                 = Field(0.0, description="Uptime in hours")
    ip: Optional[str]                   = Field(None, description="Primary IPv4 address (via QEMU agent)")
    os_type: Optional[str]              = Field(None, description="OS type string")
    tags: Optional[str]                 = Field(None, description="Comma-separated tags")
    template: bool                      = Field(False, description="True if this is a template")
    datacenter_id: str
    datacenter_name: str


# ── Cluster management ────────────────────────────────────────────────────────

class ClusterCreateRequest(BaseModel):
    cluster_name: str  = Field(..., description="Proxmox cluster name")
    link0: Optional[str] = Field(None, description="Corosync ring0 address")
    link1: Optional[str] = Field(None, description="Corosync ring1 address")


class ClusterJoinRequest(BaseModel):
    new_node_ip:       str  = Field(..., description="IP of the new Proxmox node to join")
    new_node_password: str  = Field(..., description="Root password of the new node")
    link0: Optional[str]    = Field(None, description="Corosync ring0 address on new node")
    link1: Optional[str]    = Field(None, description="Corosync ring1 address on new node")


class ClusterRemoveRequest(BaseModel):
    node_name: str = Field(..., description="Name of the node to remove")


# ── PCN (Physical Computer Network) — Bridge / Interface ──────────────────────

class ProxmoxBridgeOut(BaseModel):
    node: str
    iface: str
    type: str                            = Field("bridge", description="bridge | bond | eth | vlan | alias")
    active: bool                         = False
    autostart: bool                      = False
    cidr: Optional[str]                  = None
    address: Optional[str]               = None
    netmask: Optional[str]               = None
    gateway: Optional[str]               = None
    bridge_ports: Optional[str]          = None
    vlan_aware: bool                     = False
    comments: Optional[str]              = None
    datacenter_id: str


class ProxmoxBridgeCreate(BaseModel):
    node: str                            = Field(..., description="Target Proxmox node name")
    iface: str                           = Field(..., description="Interface name, e.g. vmbr100")
    type: str                            = Field("bridge", description="bridge | bond | vlan")
    cidr: Optional[str]                  = None
    gateway: Optional[str]               = None
    bridge_ports: Optional[str]          = None
    vlan_aware: bool                     = False
    comments: Optional[str]              = None
    apply: bool                          = Field(True, description="Apply network config after creation")


class ProxmoxBridgeUpdate(BaseModel):
    cidr: Optional[str]                  = None
    gateway: Optional[str]               = None
    bridge_ports: Optional[str]          = None
    vlan_aware: Optional[bool]           = None
    autostart: Optional[bool]            = None
    comments: Optional[str]              = None
    apply: bool                          = Field(True, description="Apply network config after update")


# ── Cluster summary ────────────────────────────────────────────────────────────

class ProxmoxClusterSummary(BaseModel):
    """High-level cluster statistics."""
    cluster_name: Optional[str]         = None
    node_count: int                     = 0
    online_nodes: int                   = 0
    total_pces: int                     = 0
    running_pces: int                   = 0
    status: str                         = "unknown"
