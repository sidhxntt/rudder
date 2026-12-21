"""Which GitHub App installations a signed-in Rudder user may use.

Rudder is self-hosted and not multi-tenant: one operator (the seeded password
admin) and, optionally, people who sign in with GitHub OAuth. The GitHub App
itself can be installed on many accounts, and its credentials can read every
installation, so the control plane must decide per user which ones to expose.

The rule is deliberately narrow, because the OAuth flow stores no GitHub user
token and Rudder therefore cannot ask GitHub which organizations a user
belongs to:

* The **admin** — the account whose email is ``RUDDER_ADMIN_EMAIL`` — may use
  every installation of the App. The admin is the operator who installed it.
* A **GitHub OAuth user** may use an installation on their own personal
  account only: the installation's account type is ``User`` and its immutable
  numeric account ID equals the user's ``github_id``. Logins are mutable and
  are never compared.
* **Organization installations** are admin-only.
* Anyone else (no linked GitHub identity) may use none.

The same check guards every route that accepts an ``installation_id``.
"""

from __future__ import annotations

from rudder_cp.config import Settings
from rudder_cp.models import User
from rudder_cp.services.github_app import GitHubInstallation

INSTALLATION_NOT_FOUND = "GitHub installation not found."


def is_admin(user: User, settings: Settings) -> bool:
    """The seeded operator account, identified by ``RUDDER_ADMIN_EMAIL``."""
    configured = (settings.admin_email or "").strip().lower()
    return bool(configured) and user.email.strip().lower() == configured


def can_use_installation(
    user: User, installation: GitHubInstallation, settings: Settings
) -> bool:
    if is_admin(user, settings):
        return True
    if user.github_id is None:
        return False
    return (
        installation.account_type == "User"
        and installation.account_id is not None
        and installation.account_id == user.github_id
    )
