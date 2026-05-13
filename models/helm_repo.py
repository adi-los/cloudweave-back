from __future__ import annotations

from typing import Optional

from pydantic import BaseModel


class HelmRepoRequest(BaseModel):
    name: str
    url: str
    username: Optional[str] = None
    password: Optional[str] = None

class HelmRepoResponse(BaseModel):
    id: str
    name: str
    url: str
    username: Optional[str] = None
    has_password: bool = False
    created_at: str
