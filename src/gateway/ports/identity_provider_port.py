"""Authenticating is not behind the port; the port decides only which account an unlinked identity
signs in as.
"""

from dataclasses import dataclass
from typing import Protocol

from gateway.models.identity import ProviderIdentity
from gateway.models.tenancy import User


@dataclass(frozen=True, slots=True)
class IdentityResolution:
    """The identity an OAuth sign-in resolved to.

    ``new_account`` is true when this sign-in created the account, or is the
    first way in to one nobody had claimed. The caller reports it as a signup,
    and holds it to the terms the deployment publishes, so an adapter need not.
    ``password_removed`` is true when this sign-in removed a password the account
    held, and ``passkeys_removed`` when it removed a passkey, so the caller can
    tell the person.
    """

    identity: User
    new_account: bool
    password_removed: bool = False
    passkeys_removed: bool = False


class IdentityProviderPort(Protocol):
    async def resolve(self, external: ProviderIdentity) -> IdentityResolution:
        """Return an account only if this identity may sign in as it from then on, never pick one by
        an email claim a tenant can set.
        """
        ...


__all__ = ["IdentityProviderPort", "IdentityResolution"]
