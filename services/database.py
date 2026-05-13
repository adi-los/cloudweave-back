"""
PostgreSQL connection pool + schema initialisation.

Schema: k8s
Table:  k8s.clusters
"""
from __future__ import annotations

import json
import logging
from typing import Optional

import psycopg2
from psycopg2 import pool as pg_pool

logger = logging.getLogger(__name__)

_pool: Optional[pg_pool.ThreadedConnectionPool] = None

# ── DDL ────────────────────────────────────────────────────────────────────────

_DDL = """
CREATE SCHEMA IF NOT EXISTS k8s;

CREATE TABLE IF NOT EXISTS k8s.clusters (
    id                  TEXT        PRIMARY KEY,
    name                TEXT        UNIQUE NOT NULL,
    display_name        TEXT,
    provider            TEXT,
    region              TEXT,
    access_method       TEXT        NOT NULL,
    status              TEXT        NOT NULL DEFAULT 'unknown',

    -- Kubernetes info (populated on healthcheck)
    k8s_version         TEXT,
    node_count          INTEGER,
    api_server          TEXT,
    cluster_cidr        TEXT,
    service_cidr        TEXT,

    -- Credentials (sensitive)
    kubeconfig_path     TEXT,
    kubeconfig_content  TEXT,
    sa_token            TEXT,
    ca_cert             TEXT,
    ssh_proxy           JSONB,

    -- Observability
    prometheus_url      TEXT,
    prometheus_skip_tls BOOLEAN     NOT NULL DEFAULT FALSE,

    -- Extra metadata
    tags                JSONB       NOT NULL DEFAULT '{}',
    created_at          TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    last_seen           TIMESTAMPTZ
);

CREATE TABLE IF NOT EXISTS k8s.helm_repos (
    id          TEXT        PRIMARY KEY DEFAULT gen_random_uuid()::text,
    name        TEXT        UNIQUE NOT NULL,
    url         TEXT        NOT NULL,
    username    TEXT,
    password    TEXT,
    created_at  TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS k8s.helm_chart_versions (
    id              SERIAL      PRIMARY KEY,
    repo_id         TEXT        NOT NULL REFERENCES k8s.helm_repos(id) ON DELETE CASCADE,
    chart_name      TEXT        NOT NULL,
    chart_version   TEXT        NOT NULL,
    app_version     TEXT,
    description     TEXT,
    synced_at       TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    UNIQUE (repo_id, chart_name, chart_version)
);

CREATE TABLE IF NOT EXISTS k8s.users (
    id              TEXT        PRIMARY KEY DEFAULT gen_random_uuid()::text,
    username        TEXT        UNIQUE NOT NULL,
    email           TEXT        UNIQUE NOT NULL,
    full_name       TEXT,
    hashed_password TEXT        NOT NULL,
    role            TEXT        NOT NULL DEFAULT 'viewer',
    is_active       BOOLEAN     NOT NULL DEFAULT TRUE,
    created_at      TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    last_login      TIMESTAMPTZ
);

CREATE TABLE IF NOT EXISTS k8s.user_preferences (
    id                  TEXT        PRIMARY KEY DEFAULT gen_random_uuid()::text,
    user_id             TEXT        UNIQUE REFERENCES k8s.users(id) ON DELETE CASCADE,
    theme               TEXT        NOT NULL DEFAULT 'dark',
    compact_mode        BOOLEAN     NOT NULL DEFAULT FALSE,
    auto_refresh_interval INTEGER   NOT NULL DEFAULT 30,
    critical_alerts     BOOLEAN     NOT NULL DEFAULT TRUE,
    warning_alerts      BOOLEAN     NOT NULL DEFAULT TRUE,
    deployment_updates  BOOLEAN     NOT NULL DEFAULT TRUE,
    email_notifications BOOLEAN     NOT NULL DEFAULT FALSE,
    slack_notifications BOOLEAN     NOT NULL DEFAULT FALSE,
    session_timeout     TEXT        NOT NULL DEFAULT '1h',
    two_factor_enabled  BOOLEAN     NOT NULL DEFAULT FALSE,
    created_at          TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS k8s.api_keys (
    id          TEXT        PRIMARY KEY DEFAULT gen_random_uuid()::text,
    user_id     TEXT        NOT NULL REFERENCES k8s.users(id) ON DELETE CASCADE,
    name        TEXT        NOT NULL,
    key_hash    TEXT        NOT NULL,
    key_preview TEXT        NOT NULL,
    environment TEXT        NOT NULL DEFAULT 'development',
    created_at  TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    last_used_at TIMESTAMPTZ,
    revoked_at  TIMESTAMPTZ
);

CREATE TABLE IF NOT EXISTS k8s.alert_configs (
    id                  TEXT        PRIMARY KEY DEFAULT gen_random_uuid()::text,
    cluster_id          TEXT        NOT NULL UNIQUE REFERENCES k8s.clusters(id) ON DELETE CASCADE,
    slack_webhook_url   TEXT,
    enabled             BOOLEAN     NOT NULL DEFAULT TRUE,
    cooldown_minutes    INTEGER     NOT NULL DEFAULT 60,
    created_at          TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS k8s.alert_dedup (
    fingerprint TEXT        PRIMARY KEY,
    fired_at    TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS k8s.notification_channels (
    id          TEXT        PRIMARY KEY DEFAULT gen_random_uuid()::text,
    name        TEXT        NOT NULL,
    type        TEXT        NOT NULL,
    webhook_url TEXT,
    email       TEXT,
    enabled     BOOLEAN     NOT NULL DEFAULT TRUE,
    created_at  TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS k8s.cluster_notification_channels (
    id               TEXT        PRIMARY KEY DEFAULT gen_random_uuid()::text,
    cluster_id       TEXT        NOT NULL REFERENCES k8s.clusters(id) ON DELETE CASCADE,
    channel_id       TEXT        NOT NULL REFERENCES k8s.notification_channels(id) ON DELETE CASCADE,
    cooldown_minutes INTEGER     NOT NULL DEFAULT 60,
    enabled          BOOLEAN     NOT NULL DEFAULT TRUE,
    UNIQUE (cluster_id, channel_id)
);

CREATE TABLE IF NOT EXISTS k8s.user_sessions (
    id              TEXT        PRIMARY KEY DEFAULT gen_random_uuid()::text,
    user_id         TEXT        NOT NULL REFERENCES k8s.users(id) ON DELETE CASCADE,
    jti             TEXT        NOT NULL UNIQUE,
    ip_address      TEXT,
    user_agent      TEXT,
    device_type     TEXT,
    browser         TEXT,
    os              TEXT,
    city            TEXT,
    country         TEXT,
    country_code    TEXT,
    created_at      TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    last_active_at  TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    revoked_at      TIMESTAMPTZ
);

CREATE INDEX IF NOT EXISTS user_sessions_user_id_idx ON k8s.user_sessions (user_id);
CREATE INDEX IF NOT EXISTS user_sessions_jti_idx     ON k8s.user_sessions (jti);

CREATE TABLE IF NOT EXISTS k8s.alert_scheduler (
    id               TEXT        PRIMARY KEY DEFAULT 'singleton',
    enabled          BOOLEAN     NOT NULL DEFAULT TRUE,
    interval_seconds INTEGER     NOT NULL DEFAULT 300,
    last_run_at      TIMESTAMPTZ,
    updated_at       TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

INSERT INTO k8s.alert_scheduler (id, enabled, interval_seconds)
VALUES ('singleton', TRUE, 300)
ON CONFLICT (id) DO NOTHING;

CREATE TABLE IF NOT EXISTS k8s.alert_events (
    id            TEXT        PRIMARY KEY DEFAULT gen_random_uuid()::text,
    cluster_id    TEXT        NOT NULL,
    cluster_name  TEXT        NOT NULL,
    alert_type    TEXT        NOT NULL,
    severity      TEXT        NOT NULL,
    title         TEXT        NOT NULL,
    namespace     TEXT,
    resource_name TEXT,
    is_read       BOOLEAN     NOT NULL DEFAULT FALSE,
    fired_at      TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS alert_events_fired_at_idx ON k8s.alert_events (fired_at DESC);
CREATE INDEX IF NOT EXISTS alert_events_is_read_idx  ON k8s.alert_events (is_read);

-- ── Infrastructure schema ──────────────────────────────────────────────────────
CREATE SCHEMA IF NOT EXISTS infra;

-- Proxmox datacenter connections (one per Proxmox cluster)
CREATE TABLE IF NOT EXISTS infra.proxmox_datacenters (
    id           TEXT        PRIMARY KEY DEFAULT gen_random_uuid()::text,
    name         TEXT        NOT NULL,
    host         TEXT        NOT NULL,
    port         INTEGER     NOT NULL DEFAULT 8006,
    username     TEXT        NOT NULL DEFAULT 'root@pam',
    password     TEXT        NOT NULL,
    verify_ssl   BOOLEAN     NOT NULL DEFAULT FALSE,
    status       TEXT        NOT NULL DEFAULT 'unknown',
    cluster_name TEXT,
    node_count   INTEGER     NOT NULL DEFAULT 0,
    created_at   TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at   TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

-- Physical nodes within a Proxmox datacenter (live cache, refreshed periodically)
CREATE TABLE IF NOT EXISTS infra.nodes (
    id               TEXT        PRIMARY KEY DEFAULT gen_random_uuid()::text,
    datacenter_id    TEXT        NOT NULL REFERENCES infra.proxmox_datacenters(id) ON DELETE CASCADE,
    node_name        TEXT        NOT NULL,
    status           TEXT        NOT NULL DEFAULT 'unknown',
    cpu_usage        FLOAT       NOT NULL DEFAULT 0,
    maxcpu           INTEGER     NOT NULL DEFAULT 0,
    mem_used_bytes   BIGINT      NOT NULL DEFAULT 0,
    maxmem_bytes     BIGINT      NOT NULL DEFAULT 0,
    disk_used_bytes  BIGINT      NOT NULL DEFAULT 0,
    maxdisk_bytes    BIGINT      NOT NULL DEFAULT 0,
    uptime_seconds   BIGINT      NOT NULL DEFAULT 0,
    ip_address       TEXT,
    pve_version      TEXT,
    kernel_version   TEXT,
    last_seen        TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    UNIQUE (datacenter_id, node_name)
);

-- Virtual machines and containers (qemu / lxc)
CREATE TABLE IF NOT EXISTS infra.vms (
    id               TEXT        PRIMARY KEY DEFAULT gen_random_uuid()::text,
    datacenter_id    TEXT        NOT NULL REFERENCES infra.proxmox_datacenters(id) ON DELETE CASCADE,
    node_name        TEXT        NOT NULL,
    vmid             INTEGER     NOT NULL,
    name             TEXT,
    type             TEXT        NOT NULL DEFAULT 'qemu',   -- qemu | lxc
    status           TEXT        NOT NULL DEFAULT 'stopped',
    cpus             INTEGER     NOT NULL DEFAULT 1,
    maxmem_bytes     BIGINT      NOT NULL DEFAULT 0,
    maxdisk_bytes    BIGINT      NOT NULL DEFAULT 0,
    mem_used_bytes   BIGINT      NOT NULL DEFAULT 0,
    cpu_usage        FLOAT       NOT NULL DEFAULT 0,
    uptime_seconds   BIGINT      NOT NULL DEFAULT 0,
    ip_address       TEXT,
    os_type          TEXT,
    template         BOOLEAN     NOT NULL DEFAULT FALSE,
    tags             TEXT,
    ha_state         TEXT,
    last_seen        TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    UNIQUE (datacenter_id, vmid)
);

CREATE TABLE IF NOT EXISTS infra.external_gateways (
    id               TEXT        PRIMARY KEY DEFAULT gen_random_uuid()::text,
    datacenter_id    TEXT        NOT NULL REFERENCES infra.proxmox_datacenters(id) ON DELETE CASCADE,
    vpc_id           TEXT        NOT NULL,
    zone_name        TEXT        NOT NULL,
    status           TEXT        NOT NULL DEFAULT 'creating',
    p2p_cidr         TEXT        NOT NULL,
    host_interface   TEXT,
    vpp_tap_interface TEXT,
    error_message    TEXT,
    created_at       TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at       TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    UNIQUE (vpc_id)
);

-- Network interfaces / bridges per node
CREATE TABLE IF NOT EXISTS infra.bridges (
    id            TEXT        PRIMARY KEY DEFAULT gen_random_uuid()::text,
    datacenter_id TEXT        NOT NULL REFERENCES infra.proxmox_datacenters(id) ON DELETE CASCADE,
    node_name     TEXT        NOT NULL,
    iface         TEXT        NOT NULL,
    type          TEXT,                          -- bridge | bond | eth | vlan
    address       TEXT,                          -- CIDR e.g. 192.168.0.1/24
    gateway       TEXT,
    vlan_aware    BOOLEAN     NOT NULL DEFAULT FALSE,
    bridge_ports  TEXT,
    autostart     BOOLEAN     NOT NULL DEFAULT FALSE,
    active        BOOLEAN     NOT NULL DEFAULT FALSE,
    comments      TEXT,
    last_seen     TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    UNIQUE (datacenter_id, node_name, iface)
);

-- Storage pools (dir, lvm, zfspool, rbd/ceph, nfs, cifs …)
CREATE TABLE IF NOT EXISTS infra.storage_pools (
    id              TEXT        PRIMARY KEY DEFAULT gen_random_uuid()::text,
    datacenter_id   TEXT        NOT NULL REFERENCES infra.proxmox_datacenters(id) ON DELETE CASCADE,
    storage_name    TEXT        NOT NULL,
    type            TEXT        NOT NULL,          -- dir|lvm|zfspool|rbd|nfs|cifs|cephfs
    content         TEXT,                          -- comma-sep: images,rootdir,backup…
    total_bytes     BIGINT      NOT NULL DEFAULT 0,
    used_bytes      BIGINT      NOT NULL DEFAULT 0,
    avail_bytes     BIGINT      NOT NULL DEFAULT 0,
    enabled         BOOLEAN     NOT NULL DEFAULT TRUE,
    shared          BOOLEAN     NOT NULL DEFAULT FALSE,
    nodes           TEXT,                          -- comma-sep node list, NULL = all
    last_seen       TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    UNIQUE (datacenter_id, storage_name)
);

-- Ceph pools
CREATE TABLE IF NOT EXISTS infra.ceph_pools (
    id                TEXT        PRIMARY KEY DEFAULT gen_random_uuid()::text,
    datacenter_id     TEXT        NOT NULL REFERENCES infra.proxmox_datacenters(id) ON DELETE CASCADE,
    pool_name         TEXT        NOT NULL,
    pool_id           INTEGER,
    size              INTEGER     NOT NULL DEFAULT 3,
    min_size          INTEGER     NOT NULL DEFAULT 2,
    crush_rule        TEXT,
    pg_num            INTEGER,
    pg_autoscale_mode TEXT,
    total_bytes       BIGINT      NOT NULL DEFAULT 0,
    used_bytes        BIGINT      NOT NULL DEFAULT 0,
    percent_used      FLOAT       NOT NULL DEFAULT 0,
    last_seen         TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    UNIQUE (datacenter_id, pool_name)
);

-- VM snapshots
CREATE TABLE IF NOT EXISTS infra.snapshots (
    id            TEXT        PRIMARY KEY DEFAULT gen_random_uuid()::text,
    datacenter_id TEXT        NOT NULL REFERENCES infra.proxmox_datacenters(id) ON DELETE CASCADE,
    node_name     TEXT        NOT NULL,
    vmid          INTEGER     NOT NULL,
    snap_name     TEXT        NOT NULL,
    description   TEXT,
    snaptime      TIMESTAMPTZ,
    parent        TEXT,
    has_vmstate   BOOLEAN     NOT NULL DEFAULT FALSE,
    created_at    TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    UNIQUE (datacenter_id, vmid, snap_name)
);

CREATE INDEX IF NOT EXISTS infra_nodes_dc_idx        ON infra.nodes         (datacenter_id);
CREATE INDEX IF NOT EXISTS infra_vms_dc_node_idx     ON infra.vms           (datacenter_id, node_name);
CREATE INDEX IF NOT EXISTS infra_vms_status_idx      ON infra.vms           (status);
CREATE INDEX IF NOT EXISTS infra_bridges_dc_node_idx ON infra.bridges       (datacenter_id, node_name);
CREATE INDEX IF NOT EXISTS infra_storage_dc_idx      ON infra.storage_pools (datacenter_id);
CREATE INDEX IF NOT EXISTS infra_snapshots_vm_idx    ON infra.snapshots     (datacenter_id, vmid);
"""


# ── Pool lifecycle ─────────────────────────────────────────────────────────────

def init_db(database_url: str, minconn: int = 1, maxconn: int = 10) -> None:
    """
    Create the connection pool and ensure the k8s schema + table exist.
    Called once at application startup.
    Raises SystemExit if the database is unreachable — the app cannot run without it.
    """
    global _pool
    try:
        _pool = pg_pool.ThreadedConnectionPool(
            minconn=minconn,
            maxconn=maxconn,
            dsn=database_url,
        )
        conn = _pool.getconn()
        try:
            with conn.cursor() as cur:
                cur.execute(_DDL)
                # Migrations: add columns introduced after initial schema
                cur.execute("""
                    ALTER TABLE k8s.clusters
                    ADD COLUMN IF NOT EXISTS prometheus_skip_tls BOOLEAN NOT NULL DEFAULT FALSE
                """)
                cur.execute("""
                    CREATE TABLE IF NOT EXISTS k8s.helm_repos (
                        id          TEXT        PRIMARY KEY DEFAULT gen_random_uuid()::text,
                        name        TEXT        UNIQUE NOT NULL,
                        url         TEXT        NOT NULL,
                        username    TEXT,
                        password    TEXT,
                        created_at  TIMESTAMPTZ NOT NULL DEFAULT NOW()
                    )
                """)
                cur.execute("""
                    CREATE TABLE IF NOT EXISTS k8s.users (
                        id              TEXT        PRIMARY KEY DEFAULT gen_random_uuid()::text,
                        username        TEXT        UNIQUE NOT NULL,
                        email           TEXT        UNIQUE NOT NULL,
                        full_name       TEXT,
                        hashed_password TEXT        NOT NULL,
                        role            TEXT        NOT NULL DEFAULT 'viewer',
                        is_active       BOOLEAN     NOT NULL DEFAULT TRUE,
                        created_at      TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                        last_login      TIMESTAMPTZ
                    )
                """)
                cur.execute("""
                    ALTER TABLE k8s.users
                    ADD COLUMN IF NOT EXISTS timezone TEXT DEFAULT 'UTC',
                    ADD COLUMN IF NOT EXISTS organization TEXT,
                    ADD COLUMN IF NOT EXISTS job_title TEXT
                """)
                cur.execute("""
                    CREATE TABLE IF NOT EXISTS k8s.user_preferences (
                        id                  TEXT        PRIMARY KEY DEFAULT gen_random_uuid()::text,
                        user_id             TEXT        UNIQUE REFERENCES k8s.users(id) ON DELETE CASCADE,
                        theme               TEXT        NOT NULL DEFAULT 'dark',
                        compact_mode        BOOLEAN     NOT NULL DEFAULT FALSE,
                        auto_refresh_interval INTEGER   NOT NULL DEFAULT 30,
                        critical_alerts     BOOLEAN     NOT NULL DEFAULT TRUE,
                        warning_alerts      BOOLEAN     NOT NULL DEFAULT TRUE,
                        deployment_updates  BOOLEAN     NOT NULL DEFAULT TRUE,
                        email_notifications BOOLEAN     NOT NULL DEFAULT FALSE,
                        slack_notifications BOOLEAN     NOT NULL DEFAULT FALSE,
                        session_timeout     TEXT        NOT NULL DEFAULT '1h',
                        two_factor_enabled  BOOLEAN     NOT NULL DEFAULT FALSE,
                        created_at          TIMESTAMPTZ NOT NULL DEFAULT NOW()
                    )
                """)
                cur.execute("""
                    ALTER TABLE k8s.user_preferences
                    ADD COLUMN IF NOT EXISTS accent_color        TEXT    NOT NULL DEFAULT '#06B6D4',
                    ADD COLUMN IF NOT EXISTS default_cluster_id  TEXT,
                    ADD COLUMN IF NOT EXISTS default_namespace   TEXT    NOT NULL DEFAULT 'default',
                    ADD COLUMN IF NOT EXISTS default_time_range  TEXT    NOT NULL DEFAULT '1h',
                    ADD COLUMN IF NOT EXISTS auto_refresh        BOOLEAN NOT NULL DEFAULT TRUE
                """)
                cur.execute("""
                    CREATE TABLE IF NOT EXISTS k8s.api_keys (
                        id          TEXT        PRIMARY KEY DEFAULT gen_random_uuid()::text,
                        user_id     TEXT        NOT NULL REFERENCES k8s.users(id) ON DELETE CASCADE,
                        name        TEXT        NOT NULL,
                        key_hash    TEXT        NOT NULL,
                        key_preview TEXT        NOT NULL,
                        environment TEXT        NOT NULL DEFAULT 'development',
                        created_at  TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                        last_used_at TIMESTAMPTZ,
                        revoked_at  TIMESTAMPTZ
                    )
                """)
                cur.execute("""
                    CREATE TABLE IF NOT EXISTS k8s.alert_configs (
                        id                  TEXT        PRIMARY KEY DEFAULT gen_random_uuid()::text,
                        cluster_id          TEXT        NOT NULL UNIQUE REFERENCES k8s.clusters(id) ON DELETE CASCADE,
                        slack_webhook_url   TEXT,
                        enabled             BOOLEAN     NOT NULL DEFAULT TRUE,
                        cooldown_minutes    INTEGER     NOT NULL DEFAULT 60,
                        created_at          TIMESTAMPTZ NOT NULL DEFAULT NOW()
                    )
                """)
                cur.execute("""
                    CREATE TABLE IF NOT EXISTS k8s.alert_dedup (
                        fingerprint TEXT        PRIMARY KEY,
                        fired_at    TIMESTAMPTZ NOT NULL DEFAULT NOW()
                    )
                """)
                cur.execute("""
                    CREATE TABLE IF NOT EXISTS k8s.notification_channels (
                        id          TEXT        PRIMARY KEY DEFAULT gen_random_uuid()::text,
                        name        TEXT        NOT NULL,
                        type        TEXT        NOT NULL,
                        webhook_url TEXT,
                        email       TEXT,
                        enabled     BOOLEAN     NOT NULL DEFAULT TRUE,
                        created_at  TIMESTAMPTZ NOT NULL DEFAULT NOW()
                    )
                """)
                cur.execute("""
                    CREATE TABLE IF NOT EXISTS k8s.cluster_notification_channels (
                        id               TEXT        PRIMARY KEY DEFAULT gen_random_uuid()::text,
                        cluster_id       TEXT        NOT NULL REFERENCES k8s.clusters(id) ON DELETE CASCADE,
                        channel_id       TEXT        NOT NULL REFERENCES k8s.notification_channels(id) ON DELETE CASCADE,
                        cooldown_minutes INTEGER     NOT NULL DEFAULT 60,
                        enabled          BOOLEAN     NOT NULL DEFAULT TRUE,
                        UNIQUE (cluster_id, channel_id)
                    )
                """)
                cur.execute("""
                    CREATE TABLE IF NOT EXISTS k8s.alert_scheduler (
                        id               TEXT        PRIMARY KEY DEFAULT 'singleton',
                        enabled          BOOLEAN     NOT NULL DEFAULT TRUE,
                        interval_seconds INTEGER     NOT NULL DEFAULT 300,
                        last_run_at      TIMESTAMPTZ,
                        updated_at       TIMESTAMPTZ NOT NULL DEFAULT NOW()
                    )
                """)
                cur.execute("""
                    INSERT INTO k8s.alert_scheduler (id, enabled, interval_seconds)
                    VALUES ('singleton', TRUE, 300)
                    ON CONFLICT (id) DO NOTHING
                """)
                cur.execute("""
                    CREATE TABLE IF NOT EXISTS k8s.user_sessions (
                        id              TEXT        PRIMARY KEY DEFAULT gen_random_uuid()::text,
                        user_id         TEXT        NOT NULL REFERENCES k8s.users(id) ON DELETE CASCADE,
                        jti             TEXT        NOT NULL UNIQUE,
                        ip_address      TEXT,
                        user_agent      TEXT,
                        device_type     TEXT,
                        browser         TEXT,
                        os              TEXT,
                        city            TEXT,
                        country         TEXT,
                        country_code    TEXT,
                        created_at      TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                        last_active_at  TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                        revoked_at      TIMESTAMPTZ
                    )
                """)
                cur.execute("CREATE INDEX IF NOT EXISTS user_sessions_user_id_idx ON k8s.user_sessions (user_id)")
                cur.execute("CREATE INDEX IF NOT EXISTS user_sessions_jti_idx ON k8s.user_sessions (jti)")
                cur.execute("""
                    CREATE TABLE IF NOT EXISTS k8s.alert_events (
                        id            TEXT        PRIMARY KEY DEFAULT gen_random_uuid()::text,
                        cluster_id    TEXT        NOT NULL,
                        cluster_name  TEXT        NOT NULL,
                        alert_type    TEXT        NOT NULL,
                        severity      TEXT        NOT NULL,
                        title         TEXT        NOT NULL,
                        namespace     TEXT,
                        resource_name TEXT,
                        is_read       BOOLEAN     NOT NULL DEFAULT FALSE,
                        fired_at      TIMESTAMPTZ NOT NULL DEFAULT NOW()
                    )
                """)
                cur.execute("CREATE INDEX IF NOT EXISTS alert_events_fired_at_idx ON k8s.alert_events (fired_at DESC)")
                cur.execute("CREATE INDEX IF NOT EXISTS alert_events_is_read_idx  ON k8s.alert_events (is_read)")
                cur.execute("""
                    ALTER TABLE k8s.user_preferences
                    ADD COLUMN IF NOT EXISTS language TEXT NOT NULL DEFAULT 'en'
                """)
                cur.execute("""
                    CREATE TABLE IF NOT EXISTS k8s.audit_logs (
                        id              TEXT        PRIMARY KEY DEFAULT gen_random_uuid()::text,
                        actor_id        TEXT        NOT NULL,
                        actor_username  TEXT        NOT NULL,
                        action          TEXT        NOT NULL,
                        resource_type   TEXT        NOT NULL,
                        resource_id     TEXT,
                        resource_name   TEXT,
                        details         TEXT,
                        ip_address      TEXT,
                        success         BOOLEAN     NOT NULL DEFAULT TRUE,
                        created_at      TIMESTAMPTZ NOT NULL DEFAULT NOW()
                    )
                """)
                cur.execute("CREATE INDEX IF NOT EXISTS audit_logs_actor_idx ON k8s.audit_logs (actor_username)")
                cur.execute("CREATE INDEX IF NOT EXISTS audit_logs_resource_idx ON k8s.audit_logs (resource_type)")
                cur.execute("CREATE INDEX IF NOT EXISTS audit_logs_created_at_idx ON k8s.audit_logs (created_at DESC)")
                cur.execute("""
                    CREATE TABLE IF NOT EXISTS k8s.access_cluster_assignments (
                        id                  TEXT        PRIMARY KEY DEFAULT gen_random_uuid()::text,
                        user_id             TEXT        NOT NULL,
                        username            TEXT        NOT NULL,
                        cluster_id          TEXT        NOT NULL,
                        cluster_name        TEXT        NOT NULL,
                        allowed_namespaces  TEXT        NOT NULL DEFAULT '[]',
                        k8s_role            TEXT        NOT NULL DEFAULT 'viewer',
                        created_at          TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                        updated_at          TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                        UNIQUE (user_id, cluster_id)
                    )
                """)
                cur.execute("""
                    CREATE TABLE IF NOT EXISTS k8s.access_vm_assignments (
                        id              TEXT        PRIMARY KEY DEFAULT gen_random_uuid()::text,
                        user_id         TEXT        NOT NULL,
                        username        TEXT        NOT NULL,
                        vm_name         TEXT        NOT NULL,
                        vm_host         TEXT        NOT NULL,
                        environment     TEXT        NOT NULL DEFAULT 'dev',
                        access_level    TEXT        NOT NULL DEFAULT 'standard',
                        ssh_user        TEXT        DEFAULT 'ubuntu',
                        teleport_role   TEXT,
                        created_at      TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                        updated_at      TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                        UNIQUE (user_id, vm_name)
                    )
                """)
                cur.execute("""
                    CREATE TABLE IF NOT EXISTS k8s.access_gitlab_assignments (
                        id               TEXT        PRIMARY KEY DEFAULT gen_random_uuid()::text,
                        user_id          TEXT        NOT NULL,
                        username         TEXT        NOT NULL,
                        gitlab_user_id   INTEGER,
                        project_id       INTEGER     NOT NULL,
                        project_name     TEXT        NOT NULL,
                        project_url      TEXT,
                        access_level     TEXT        NOT NULL DEFAULT 'developer',
                        access_level_int INTEGER     NOT NULL DEFAULT 30,
                        created_at       TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                        updated_at       TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                        UNIQUE (user_id, project_id)
                    )
                """)

                # ── AI Chat Tables ──────────────────────────────────────────
                cur.execute("""
                    CREATE TABLE IF NOT EXISTS k8s.ai_conversations (
                        id          TEXT        PRIMARY KEY DEFAULT gen_random_uuid()::text,
                        user_id     TEXT        NOT NULL REFERENCES k8s.users(id) ON DELETE CASCADE,
                        title       TEXT        NOT NULL DEFAULT 'New Chat',
                        provider    TEXT        NOT NULL DEFAULT 'local',
                        model       TEXT        NOT NULL DEFAULT 'Qwen/Qwen2.5-VL-7B-Instruct',
                        created_at  TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                        updated_at  TIMESTAMPTZ NOT NULL DEFAULT NOW()
                    )
                """)
                cur.execute("""
                    CREATE TABLE IF NOT EXISTS k8s.ai_messages (
                        id                  TEXT        PRIMARY KEY DEFAULT gen_random_uuid()::text,
                        conversation_id     TEXT        NOT NULL REFERENCES k8s.ai_conversations(id) ON DELETE CASCADE,
                        role                TEXT        NOT NULL CHECK (role IN ('user', 'assistant', 'system')),
                        content             TEXT        NOT NULL,
                        created_at          TIMESTAMPTZ NOT NULL DEFAULT NOW()
                    )
                """)
                cur.execute("CREATE INDEX IF NOT EXISTS ai_messages_conv_idx ON k8s.ai_messages (conversation_id, created_at)")
                cur.execute("CREATE INDEX IF NOT EXISTS ai_conversations_user_idx ON k8s.ai_conversations (user_id, updated_at DESC)")

                # ── infra schema + all tables ───────────────────────────────
                cur.execute("CREATE SCHEMA IF NOT EXISTS infra")
                cur.execute("""
                    CREATE TABLE IF NOT EXISTS infra.proxmox_datacenters (
                        id           TEXT        PRIMARY KEY DEFAULT gen_random_uuid()::text,
                        name         TEXT        NOT NULL,
                        host         TEXT        NOT NULL,
                        port         INTEGER     NOT NULL DEFAULT 8006,
                        username     TEXT        NOT NULL DEFAULT 'root@pam',
                        password     TEXT        NOT NULL,
                        verify_ssl   BOOLEAN     NOT NULL DEFAULT FALSE,
                        status       TEXT        NOT NULL DEFAULT 'unknown',
                        cluster_name TEXT,
                        node_count   INTEGER     NOT NULL DEFAULT 0,
                        created_at   TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                        updated_at   TIMESTAMPTZ NOT NULL DEFAULT NOW()
                    )
                """)
                cur.execute("""
                    CREATE TABLE IF NOT EXISTS infra.nodes (
                        id               TEXT        PRIMARY KEY DEFAULT gen_random_uuid()::text,
                        datacenter_id    TEXT        NOT NULL REFERENCES infra.proxmox_datacenters(id) ON DELETE CASCADE,
                        node_name        TEXT        NOT NULL,
                        status           TEXT        NOT NULL DEFAULT 'unknown',
                        cpu_usage        FLOAT       NOT NULL DEFAULT 0,
                        maxcpu           INTEGER     NOT NULL DEFAULT 0,
                        mem_used_bytes   BIGINT      NOT NULL DEFAULT 0,
                        maxmem_bytes     BIGINT      NOT NULL DEFAULT 0,
                        disk_used_bytes  BIGINT      NOT NULL DEFAULT 0,
                        maxdisk_bytes    BIGINT      NOT NULL DEFAULT 0,
                        uptime_seconds   BIGINT      NOT NULL DEFAULT 0,
                        ip_address       TEXT,
                        pve_version      TEXT,
                        kernel_version   TEXT,
                        last_seen        TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                        UNIQUE (datacenter_id, node_name)
                    )
                """)
                cur.execute("""
                    CREATE TABLE IF NOT EXISTS infra.vms (
                        id               TEXT        PRIMARY KEY DEFAULT gen_random_uuid()::text,
                        datacenter_id    TEXT        NOT NULL REFERENCES infra.proxmox_datacenters(id) ON DELETE CASCADE,
                        node_name        TEXT        NOT NULL,
                        vmid             INTEGER     NOT NULL,
                        name             TEXT,
                        type             TEXT        NOT NULL DEFAULT 'qemu',
                        status           TEXT        NOT NULL DEFAULT 'stopped',
                        cpus             INTEGER     NOT NULL DEFAULT 1,
                        maxmem_bytes     BIGINT      NOT NULL DEFAULT 0,
                        maxdisk_bytes    BIGINT      NOT NULL DEFAULT 0,
                        mem_used_bytes   BIGINT      NOT NULL DEFAULT 0,
                        cpu_usage        FLOAT       NOT NULL DEFAULT 0,
                        uptime_seconds   BIGINT      NOT NULL DEFAULT 0,
                        ip_address       TEXT,
                        os_type          TEXT,
                        template         BOOLEAN     NOT NULL DEFAULT FALSE,
                        tags             TEXT,
                        ha_state         TEXT,
                        last_seen        TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                        UNIQUE (datacenter_id, vmid)
                    )
                """)
                cur.execute("""
                    CREATE TABLE IF NOT EXISTS infra.external_gateways (
                        id               TEXT        PRIMARY KEY DEFAULT gen_random_uuid()::text,
                        datacenter_id    TEXT        NOT NULL REFERENCES infra.proxmox_datacenters(id) ON DELETE CASCADE,
                        vpc_id           TEXT        NOT NULL,
                        zone_name        TEXT        NOT NULL,
                        status           TEXT        NOT NULL DEFAULT 'creating',
                        p2p_cidr         TEXT        NOT NULL,
                        host_interface   TEXT,
                        vpp_tap_interface TEXT,
                        error_message    TEXT,
                        created_at       TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                        updated_at       TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                        UNIQUE (vpc_id)
                    )
                """)
                cur.execute("""
                    CREATE TABLE IF NOT EXISTS infra.bridges (
                        id            TEXT        PRIMARY KEY DEFAULT gen_random_uuid()::text,
                        datacenter_id TEXT        NOT NULL REFERENCES infra.proxmox_datacenters(id) ON DELETE CASCADE,
                        node_name     TEXT        NOT NULL,
                        iface         TEXT        NOT NULL,
                        type          TEXT,
                        address       TEXT,
                        gateway       TEXT,
                        vlan_aware    BOOLEAN     NOT NULL DEFAULT FALSE,
                        bridge_ports  TEXT,
                        autostart     BOOLEAN     NOT NULL DEFAULT FALSE,
                        active        BOOLEAN     NOT NULL DEFAULT FALSE,
                        comments      TEXT,
                        last_seen     TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                        UNIQUE (datacenter_id, node_name, iface)
                    )
                """)
                cur.execute("""
                    CREATE TABLE IF NOT EXISTS infra.storage_pools (
                        id              TEXT        PRIMARY KEY DEFAULT gen_random_uuid()::text,
                        datacenter_id   TEXT        NOT NULL REFERENCES infra.proxmox_datacenters(id) ON DELETE CASCADE,
                        storage_name    TEXT        NOT NULL,
                        type            TEXT        NOT NULL,
                        content         TEXT,
                        total_bytes     BIGINT      NOT NULL DEFAULT 0,
                        used_bytes      BIGINT      NOT NULL DEFAULT 0,
                        avail_bytes     BIGINT      NOT NULL DEFAULT 0,
                        enabled         BOOLEAN     NOT NULL DEFAULT TRUE,
                        shared          BOOLEAN     NOT NULL DEFAULT FALSE,
                        nodes           TEXT,
                        last_seen       TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                        UNIQUE (datacenter_id, storage_name)
                    )
                """)
                cur.execute("""
                    CREATE TABLE IF NOT EXISTS infra.ceph_pools (
                        id                TEXT        PRIMARY KEY DEFAULT gen_random_uuid()::text,
                        datacenter_id     TEXT        NOT NULL REFERENCES infra.proxmox_datacenters(id) ON DELETE CASCADE,
                        pool_name         TEXT        NOT NULL,
                        pool_id           INTEGER,
                        size              INTEGER     NOT NULL DEFAULT 3,
                        min_size          INTEGER     NOT NULL DEFAULT 2,
                        crush_rule        TEXT,
                        pg_num            INTEGER,
                        pg_autoscale_mode TEXT,
                        total_bytes       BIGINT      NOT NULL DEFAULT 0,
                        used_bytes        BIGINT      NOT NULL DEFAULT 0,
                        percent_used      FLOAT       NOT NULL DEFAULT 0,
                        last_seen         TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                        UNIQUE (datacenter_id, pool_name)
                    )
                """)
                cur.execute("""
                    CREATE TABLE IF NOT EXISTS infra.snapshots (
                        id            TEXT        PRIMARY KEY DEFAULT gen_random_uuid()::text,
                        datacenter_id TEXT        NOT NULL REFERENCES infra.proxmox_datacenters(id) ON DELETE CASCADE,
                        node_name     TEXT        NOT NULL,
                        vmid          INTEGER     NOT NULL,
                        snap_name     TEXT        NOT NULL,
                        description   TEXT,
                        snaptime      TIMESTAMPTZ,
                        parent        TEXT,
                        has_vmstate   BOOLEAN     NOT NULL DEFAULT FALSE,
                        created_at    TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                        UNIQUE (datacenter_id, vmid, snap_name)
                    )
                """)
                cur.execute("CREATE INDEX IF NOT EXISTS infra_nodes_dc_idx        ON infra.nodes         (datacenter_id)")
                cur.execute("CREATE INDEX IF NOT EXISTS infra_vms_dc_node_idx     ON infra.vms           (datacenter_id, node_name)")
                cur.execute("CREATE INDEX IF NOT EXISTS infra_vms_status_idx      ON infra.vms           (status)")
                cur.execute("CREATE INDEX IF NOT EXISTS infra_bridges_dc_node_idx ON infra.bridges       (datacenter_id, node_name)")
                cur.execute("CREATE INDEX IF NOT EXISTS infra_storage_dc_idx      ON infra.storage_pools (datacenter_id)")
                cur.execute("CREATE INDEX IF NOT EXISTS infra_snapshots_vm_idx    ON infra.snapshots     (datacenter_id, vmid)")

                # Migrate existing data from k8s.proxmox_datacenters → infra (if old table exists)
                cur.execute("""
                    DO $$
                    BEGIN
                        IF EXISTS (
                            SELECT 1 FROM information_schema.tables
                            WHERE table_schema = 'k8s' AND table_name = 'proxmox_datacenters'
                        ) THEN
                            INSERT INTO infra.proxmox_datacenters
                                SELECT * FROM k8s.proxmox_datacenters
                            ON CONFLICT (id) DO NOTHING;
                        END IF;
                    END $$;
                """)
                # Add last_synced_at if not present (migration)
                cur.execute("""
                    ALTER TABLE infra.proxmox_datacenters
                    ADD COLUMN IF NOT EXISTS last_synced_at TIMESTAMPTZ
                """)
                # Storage + template configuration per datacenter
                cur.execute("""
                    ALTER TABLE infra.proxmox_datacenters
                    ADD COLUMN IF NOT EXISTS default_vm_storage  TEXT,
                    ADD COLUMN IF NOT EXISTS default_iso_storage TEXT,
                    ADD COLUMN IF NOT EXISTS template_vmid       INTEGER
                """)
                # OS images / ISO catalog
                cur.execute("""
                    CREATE TABLE IF NOT EXISTS infra.os_images (
                        id            TEXT        PRIMARY KEY DEFAULT gen_random_uuid()::text,
                        datacenter_id TEXT        NOT NULL REFERENCES infra.proxmox_datacenters(id) ON DELETE CASCADE,
                        storage_name  TEXT        NOT NULL,
                        volid         TEXT        NOT NULL,
                        filename      TEXT        NOT NULL,
                        content_type  TEXT        NOT NULL DEFAULT 'iso',
                        format        TEXT,
                        size_bytes    BIGINT      NOT NULL DEFAULT 0,
                        os_name       TEXT,
                        os_version    TEXT,
                        os_family     TEXT,
                        arch          TEXT,
                        ctime         TIMESTAMPTZ,
                        last_seen     TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                        UNIQUE (datacenter_id, volid)
                    )
                """)
                cur.execute("CREATE INDEX IF NOT EXISTS infra_os_images_dc_idx ON infra.os_images (datacenter_id)")

                # ── IPAM schema ─────────────────────────────────────────────────
                cur.execute("CREATE SCHEMA IF NOT EXISTS ipam")
                cur.execute("""
                    CREATE TABLE IF NOT EXISTS ipam.vrfs (
                        id          TEXT        PRIMARY KEY DEFAULT gen_random_uuid()::text,
                        name        TEXT        UNIQUE NOT NULL,
                        description TEXT,
                        created_at  TIMESTAMPTZ NOT NULL DEFAULT NOW()
                    )
                """)
                cur.execute("""
                    CREATE TABLE IF NOT EXISTS ipam.subnets (
                        id          TEXT        PRIMARY KEY DEFAULT gen_random_uuid()::text,
                        name        TEXT        NOT NULL,
                        cidr        TEXT        NOT NULL,
                        gateway     TEXT,
                        vrf_id      TEXT        REFERENCES ipam.vrfs(id) ON DELETE SET NULL,
                        vpc_id      TEXT,
                        vlan_id     INTEGER,
                        description TEXT,
                        created_at  TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                        UNIQUE (cidr)
                    )
                """)
                cur.execute("""
                    ALTER TABLE ipam.subnets
                    ADD COLUMN IF NOT EXISTS vpc_id TEXT REFERENCES infra.vpcs(id) ON DELETE SET NULL
                """)
                cur.execute("""
                    CREATE TABLE IF NOT EXISTS ipam.ip_addresses (
                        id           TEXT        PRIMARY KEY DEFAULT gen_random_uuid()::text,
                        ip           TEXT        NOT NULL UNIQUE,
                        subnet_id    TEXT        NOT NULL REFERENCES ipam.subnets(id) ON DELETE CASCADE,
                        status       TEXT        NOT NULL DEFAULT 'available'
                                     CHECK (status IN ('available','reserved','used')),
                        instance_id  TEXT,
                        hostname     TEXT,
                        description  TEXT,
                        reserved_at  TIMESTAMPTZ,
                        allocated_at TIMESTAMPTZ,
                        created_at   TIMESTAMPTZ NOT NULL DEFAULT NOW()
                    )
                """)
                cur.execute("CREATE INDEX IF NOT EXISTS ipam_ip_subnet_status_idx ON ipam.ip_addresses (subnet_id, status)")

                # ── PCE Instances ───────────────────────────────────────────────
                cur.execute("""
                    CREATE TABLE IF NOT EXISTS infra.pce_instances (
                        id            TEXT        PRIMARY KEY DEFAULT gen_random_uuid()::text,
                        name          TEXT        NOT NULL,
                        datacenter_id TEXT        NOT NULL REFERENCES infra.proxmox_datacenters(id),
                        node_name     TEXT        NOT NULL,
                        vmid          INTEGER,
                        status        TEXT        NOT NULL DEFAULT 'pending'
                                      CHECK (status IN ('pending','creating','running','stopped','failed','deleted')),
                        cpu_cores     INTEGER     NOT NULL DEFAULT 1,
                        memory_mb     INTEGER     NOT NULL DEFAULT 2048,
                        disk_gb       INTEGER     NOT NULL DEFAULT 40,
                        os_image_id   TEXT        REFERENCES infra.os_images(id) ON DELETE SET NULL,
                        os_volid      TEXT,
                        ip_id         TEXT        REFERENCES ipam.ip_addresses(id) ON DELETE SET NULL,
                        ip_address    TEXT,
                        bridge        TEXT        NOT NULL DEFAULT 'vmbr0',
                        storage       TEXT        NOT NULL DEFAULT 'local',
                        cpu_type      TEXT        NOT NULL DEFAULT 'host',
                        error_message TEXT,
                        created_by    TEXT,
                        created_at    TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                        updated_at    TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                        started_at    TIMESTAMPTZ,
                        deleted_at    TIMESTAMPTZ
                    )
                """)
                cur.execute("CREATE INDEX IF NOT EXISTS infra_pce_status_idx ON infra.pce_instances (status)")
                cur.execute("CREATE INDEX IF NOT EXISTS infra_pce_dc_idx     ON infra.pce_instances (datacenter_id)")

                # ── VPP / Network nodes ─────────────────────────────────────────────
                cur.execute("""
                    CREATE TABLE IF NOT EXISTS infra.vpp_nodes (
                        id            TEXT        PRIMARY KEY DEFAULT gen_random_uuid()::text,
                        name          TEXT        NOT NULL,
                        host          TEXT        NOT NULL,
                        port          INTEGER     NOT NULL DEFAULT 22,
                        username      TEXT        NOT NULL DEFAULT 'root',
                        password      TEXT        NOT NULL,
                        vpp_container TEXT        NOT NULL DEFAULT 'frr',
                        status        TEXT        NOT NULL DEFAULT 'unknown',
                        created_at    TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                        updated_at    TIMESTAMPTZ NOT NULL DEFAULT NOW()
                    )
                """)
                cur.execute("""
                    CREATE TABLE IF NOT EXISTS infra.vpp_vrfs (
                        id              TEXT        PRIMARY KEY DEFAULT gen_random_uuid()::text,
                        node_id         TEXT        NOT NULL REFERENCES infra.vpp_nodes(id) ON DELETE CASCADE,
                        name            TEXT        NOT NULL,
                        vxlan_id        INTEGER     NOT NULL,
                        ip_prefix       TEXT        NOT NULL,
                        gateway_ip      TEXT        NOT NULL,
                        host_tap_name   TEXT,
                        vpp_tap_iface   TEXT,
                        vpp_bvi_iface   TEXT,
                        status          TEXT        NOT NULL DEFAULT 'pending',
                        error_message   TEXT,
                        created_at      TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                        updated_at      TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                        UNIQUE (node_id, vxlan_id)
                    )
                """)
                cur.execute("CREATE INDEX IF NOT EXISTS infra_vpp_vrfs_node_idx ON infra.vpp_vrfs (node_id)")

                # ── VPCs (VPP bridge-domain backed virtual private clouds) ────────────
                cur.execute("""
                    CREATE TABLE IF NOT EXISTS infra.vpcs (
                        id               TEXT        PRIMARY KEY DEFAULT gen_random_uuid()::text,
                        node_id          TEXT        NOT NULL REFERENCES infra.vpp_nodes(id) ON DELETE CASCADE,
                        datacenter_id    TEXT        REFERENCES infra.proxmox_datacenters(id) ON DELETE SET NULL,
                        name             TEXT        NOT NULL,
                        bridge_domain_id INTEGER     NOT NULL,
                        vpp_tap_iface    TEXT,
                        vpp_bvi_iface    TEXT,
                        host_tap_name    TEXT,
                        tags             TEXT        NOT NULL DEFAULT '',
                        status           TEXT        NOT NULL DEFAULT 'creating'
                                         CHECK (status IN ('creating','active','error','deleting','deleted')),
                        error_message    TEXT,
                        created_at       TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                        updated_at       TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                        UNIQUE (node_id, bridge_domain_id),
                        UNIQUE (node_id, name)
                    )
                """)
                cur.execute("""
                    ALTER TABLE infra.vpcs
                    ADD COLUMN IF NOT EXISTS datacenter_id TEXT REFERENCES infra.proxmox_datacenters(id) ON DELETE SET NULL
                """)
                cur.execute("CREATE INDEX IF NOT EXISTS infra_vpcs_node_idx ON infra.vpcs (node_id)")
                cur.execute("CREATE INDEX IF NOT EXISTS infra_vpcs_status_idx ON infra.vpcs (status)")
                
                # Resolving deferred foreign keys now that ALL tables securely exist:
                cur.execute("""
                    ALTER TABLE ipam.subnets
                    DROP CONSTRAINT IF EXISTS subnets_vpc_id_fkey,
                    ADD CONSTRAINT subnets_vpc_id_fkey FOREIGN KEY (vpc_id) REFERENCES infra.vpcs(id) ON DELETE SET NULL
                """)
                cur.execute("""
                    ALTER TABLE infra.external_gateways
                    DROP CONSTRAINT IF EXISTS external_gateways_vpc_id_fkey,
                    ADD CONSTRAINT external_gateways_vpc_id_fkey FOREIGN KEY (vpc_id) REFERENCES infra.vpcs(id) ON DELETE CASCADE
                """)

                # ── XKS (Procia Kubernetes Service) ───────────────────────────
                cur.execute("""
                    CREATE TABLE IF NOT EXISTS infra.xks_clusters (
                        id               TEXT PRIMARY KEY DEFAULT gen_random_uuid()::text,
                        datacenter_id    TEXT REFERENCES infra.proxmox_datacenters(id) ON DELETE SET NULL,
                        subnet_id        TEXT,
                        name             TEXT NOT NULL UNIQUE,
                        node_name        TEXT,
                        bridge           TEXT NOT NULL DEFAULT 'mgmt',
                        status           TEXT NOT NULL DEFAULT 'provisioning',
                        progress_message TEXT,
                        error_message    TEXT,
                        mgmt_ip          TEXT,
                        mgmt_ip_id       TEXT,
                        master_ip        TEXT,
                        master_ip_id     TEXT,
                        worker_count     INT  NOT NULL DEFAULT 1,
                        talos_version    TEXT DEFAULT 'v1.13.0',
                        k8s_version      TEXT DEFAULT 'v1.32.0',
                        kubeconfig       TEXT,
                        talosconfig      TEXT,
                        created_by       TEXT,
                        started_at       TIMESTAMPTZ,
                        deleted_at       TIMESTAMPTZ,
                        last_synced_at   TIMESTAMPTZ,
                        node_count       INT DEFAULT 0,
                        k8s_api_up       BOOLEAN DEFAULT FALSE,
                        created_at       TIMESTAMPTZ NOT NULL DEFAULT NOW(),
                        updated_at       TIMESTAMPTZ NOT NULL DEFAULT NOW()
                    )
                """)
                # Add columns that may be missing on existing deployments
                cur.execute("ALTER TABLE infra.xks_clusters ADD COLUMN IF NOT EXISTS last_synced_at TIMESTAMPTZ")
                cur.execute("ALTER TABLE infra.xks_clusters ADD COLUMN IF NOT EXISTS node_count INT DEFAULT 0")
                cur.execute("ALTER TABLE infra.xks_clusters ADD COLUMN IF NOT EXISTS k8s_api_up BOOLEAN DEFAULT FALSE")
                # worker_template stores the base worker.yaml so new workers can be added later
                cur.execute("ALTER TABLE infra.xks_clusters ADD COLUMN IF NOT EXISTS worker_template TEXT")
                cur.execute("""
                    CREATE TABLE IF NOT EXISTS infra.xks_nodes (
                        id          TEXT PRIMARY KEY DEFAULT gen_random_uuid()::text,
                        cluster_id  TEXT NOT NULL REFERENCES infra.xks_clusters(id) ON DELETE CASCADE,
                        role        TEXT NOT NULL,
                        ip_address  TEXT,
                        ip_id       TEXT,
                        vmid        INT,
                        status      TEXT DEFAULT 'provisioning',
                        created_at  TIMESTAMPTZ NOT NULL DEFAULT NOW()
                    )
                """)
                cur.execute("CREATE INDEX IF NOT EXISTS xks_clusters_status_idx ON infra.xks_clusters (status)")
                cur.execute("CREATE INDEX IF NOT EXISTS xks_nodes_cluster_idx   ON infra.xks_nodes (cluster_id)")
            conn.commit()
            logger.info("PostgreSQL connected — schema k8s.clusters ready")
        finally:
            _pool.putconn(conn)
        # Seed default admin user
        from services.user_store import seed_admin
        seed_admin()
        
        # Seed default VPP configuration if env var provided
        from services.vpp_service import seed_vpp_node
        seed_vpp_node()
    except psycopg2.OperationalError as exc:
        logger.critical(
            "Cannot connect to PostgreSQL at %s\n"
            "  Error: %s\n"
            "  Set DATABASE_URL in your .env file and make sure the server is reachable.",
            database_url,
            exc,
        )
        raise SystemExit(1) from exc
    except Exception as exc:
        logger.critical("Database initialisation failed: %s", exc)
        raise SystemExit(1) from exc


def get_conn():
    """
    Context manager — borrows a connection from the pool, commits on exit,
    rolls back on exception, always returns the connection.

    Usage::
        with get_conn() as conn:
            with conn.cursor(cursor_factory=RealDictCursor) as cur:
                cur.execute(...)
    """
    if _pool is None:
        raise RuntimeError("Database pool not initialised — call init_db() first")
    return _PoolConnCtx(_pool)


class _PoolConnCtx:
    def __init__(self, pool: pg_pool.ThreadedConnectionPool):
        self._pool = pool
        self._conn = None

    def __enter__(self):
        self._conn = self._pool.getconn()
        return self._conn

    def __exit__(self, exc_type, exc_val, exc_tb):
        if exc_type:
            self._conn.rollback()
        else:
            self._conn.commit()
        self._pool.putconn(self._conn)
        return False


# ── Helpers ────────────────────────────────────────────────────────────────────

def json_dumps(obj) -> str:
    return json.dumps(obj, default=str)
