"""
User settings models.
"""
from __future__ import annotations

from typing import Optional

from pydantic import BaseModel


class UserProfileUpdate(BaseModel):
    first_name: Optional[str] = None
    last_name: Optional[str] = None
    email: Optional[str] = None
    timezone: Optional[str] = None
    organization: Optional[str] = None
    job_title: Optional[str] = None


class UserProfileResponse(BaseModel):
    id: str
    username: str
    email: str
    full_name: Optional[str] = None
    role: str
    is_active: bool
    timezone: Optional[str] = None
    organization: Optional[str] = None
    job_title: Optional[str] = None
    created_at: Optional[str] = None


class PasswordChangeRequest(BaseModel):
    current_password: str
    new_password: str
    confirm_password: str


class UserPreferences(BaseModel):
    theme: str = "dark"
    compact_mode: bool = False
    accent_color: str = "#06B6D4"
    auto_refresh: bool = True
    auto_refresh_interval: int = 30
    default_cluster_id: Optional[str] = None
    default_namespace: str = "default"
    default_time_range: str = "1h"
    critical_alerts: bool = True
    warning_alerts: bool = True
    deployment_updates: bool = True
    email_notifications: bool = False
    slack_notifications: bool = False
    session_timeout: str = "1h"
    two_factor_enabled: bool = False
    language: str = "en"


class UserPreferencesUpdate(BaseModel):
    theme: Optional[str] = None
    compact_mode: Optional[bool] = None
    accent_color: Optional[str] = None
    auto_refresh: Optional[bool] = None
    auto_refresh_interval: Optional[int] = None
    default_cluster_id: Optional[str] = None
    default_namespace: Optional[str] = None
    default_time_range: Optional[str] = None
    critical_alerts: Optional[bool] = None
    warning_alerts: Optional[bool] = None
    deployment_updates: Optional[bool] = None
    email_notifications: Optional[bool] = None
    slack_notifications: Optional[bool] = None
    session_timeout: Optional[str] = None
    two_factor_enabled: Optional[bool] = None
    language: Optional[str] = None


class ApiKeyCreate(BaseModel):
    name: str
    environment: str = "development"


class ApiKeyResponse(BaseModel):
    id: str
    name: str
    key_preview: str
    environment: str
    created_at: str
    last_used_at: Optional[str] = None
    revoked: bool = False


class ApiKeyCreated(BaseModel):
    """Returned only once on creation."""
    id: str
    name: str
    key: str          # full key shown ONCE
    key_preview: str
    environment: str
    created_at: str
