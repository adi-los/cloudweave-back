"""
Application configuration — loaded from environment / .env file.
"""
from __future__ import annotations

import os
from pathlib import Path
from typing import Optional

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        case_sensitive=False,
        extra="ignore",
    )

    # App
    app_name: str = "Procia Cloud"
    app_version: str = "1.0.0"
    debug: bool = False
    host: str = "0.0.0.0"
    port: int = 8000

    # Security
    secret_key: str = "dev-secret-key-change-in-production"
    access_token_expire_minutes: int = 60

    # Cluster store (JSON fallback — ignored when database_url is set)
    cluster_store_path: Optional[str] = "./data/clusters.json"

    # PostgreSQL — must be set via DATABASE_URL env var or .env file
    database_url: str

    # kubeconfig
    default_kubeconfig: str = os.path.expanduser("~/.kube/config")

    # Prometheus
    prometheus_url: Optional[str] = None

    # Helm
    helm_bin: str = "helm"

    # SSH
    ssh_default_port: int = 22
    ssh_connect_timeout: int = 10

    # GitLab
    gitlab_url: str = "http://localhost"
    gitlab_token: str = ""

    # Keycloak
    keycloak_url: str = ""
    keycloak_realm: str = "master"
    keycloak_client_id: str = "procia-cloud"
    keycloak_client_secret: str = ""
    keycloak_admin_username: str = "admin"
    keycloak_admin_password: str = ""

    # Teleport
    teleport_proxy_url: str = ""
    teleport_cluster_name: str = ""
    teleport_token: str = ""

    # VPP API Configuration
    vpp_api_url: str = "http://172.16.16.104:8080"
    vpp_api_key: str = ""

    # Ceph Storage Pools — set in .env, never changes in code
    vm_storage_pool:  str = ""   # e.g. ceph-vms
    iso_storage_pool: str = ""   # e.g. ceph-iso

    # AI Providers
    openai_api_key: str = ""
    openai_base_url: str = "https://api.openai.com/v1"
    claude_api_key: str = ""
    claude_base_url: str = "https://api.anthropic.com"
    local_llm_url: str = "https://connector.procia.io/llm/v1"
    local_llm_api_key: str = ""
    default_model: str = "Qwen/Qwen2.5-VL-7B-Instruct"

    @property
    def store_path(self) -> Optional[Path]:
        if self.cluster_store_path:
            p = Path(self.cluster_store_path)
            p.parent.mkdir(parents=True, exist_ok=True)
            return p
        return None


settings = Settings()
