"""Passkey registration, sign-in, and the credential list a person manages.

WebAuthn in one paragraph, because the rest of this file assumes it. A passkey
is a key pair whose private half never leaves the authenticator (a laptop's
secure enclave, a phone, a hardware key). Registering one has the authenticator
generate the pair and hand back the public half; signing in has it sign a
server-chosen challenge with the private half. Nothing this deployment stores
can be used to sign in as anybody, which is the property that makes the table
worth having over ``user.hashed_password``.

**Verification is py_webauthn's, not ours.** Checking an attestation object and
an assertion signature means CBOR decoding, COSE key parsing, the flags byte,
the RP-ID hash, the counter and the client-data JSON, and each of those has a
way to be checked that looks right and is not. The library does that; this
module owns the parts that are this deployment's: which relying party it is,
where challenges live, which credentials belong to whom, and what a failure
tells the caller.

**Every ceremony is two calls, and the server owns what joins them.** The
options call issues a challenge and records it; the verify call spends it. The
challenge row is deleted as it is read, so an assertion replayed against a
captured challenge matches nothing. See `models.tenancy.WebAuthnChallenge` for
why that record is a table rather than a cookie or a dictionary.

**Sign-in here is usernameless.** ``begin_authentication`` publishes no
``allowCredentials`` list, so the browser offers whichever passkey it holds for
this relying party and the assertion names the credential that answered. Two
consequences, both deliberate: an unauthenticated caller cannot ask this
deployment which passkeys an address holds (the list would be exactly that
oracle), and a passkey signs a person in without them typing anything, which is
the whole affordance. The cost is that a credential registered on an
authenticator that cannot store discoverable credentials will not be offered;
registration asks for a discoverable one, so that is a property of old hardware
rather than of a normal passkey.

**User verification is required, in every ceremony.** A passkey here can be an
account's only way in (password sign-in can be turned off), so it has to be two
factors on its own: the device it lives on and the PIN or biometric that unlocks
it. Options ask for user verification, and verification refuses an answer whose
UV flag is clear, because a client may ignore what the options asked. A hardware
key with no PIN set registers once its owner sets one.

**A passkey never bootstraps an identity.** Registration is performed from
inside a session, so it only ever adds a credential to somebody who is already
here. There is no passkey signup: a deployment is claimed with the master key
and a password (`user_service`), and a passkey is something an identity adds
afterwards.
"""

import json
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import delete, func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlmodel import col
from webauthn import (
    generate_authentication_options,
    generate_registration_options,
    options_to_json,
    verify_authentication_response,
    verify_registration_response,
)
from webauthn.helpers import base64url_to_bytes, bytes_to_base64url, parse_client_data_json
from webauthn.helpers.exceptions import (
    InvalidAuthenticationResponse,
    InvalidJSONStructure,
    InvalidRegistrationResponse,
)
from webauthn.helpers.structs import (
    AuthenticatorSelectionCriteria,
    PublicKeyCredentialDescriptor,
    ResidentKeyRequirement,
    UserVerificationRequirement,
)

from gateway.core.config import GatewayConfig, RelyingParty
from gateway.exceptions.identity_exceptions import (
    PasskeyAlreadyRegisteredError,
    PasskeyCeremonyError,
    PasskeyLimitReachedError,
    PasskeyNameTakenError,
    PasskeyNotFoundError,
    PasskeyReauthenticationFailedError,
    PasskeySignInFailedError,
    PasskeysNotConfiguredError,
)
from gateway.log_config import logger
from gateway.models.tenancy import (
    WEBAUTHN_CHALLENGE_TTL_SECONDS,
    User,
    WebAuthnChallenge,
    WebAuthnCredential,
    WebAuthnCredentialPublic,
)

# Counted over every row the identity holds, not per relying-party ID, so a changed ID cannot grant
# another twenty.
MAX_PASSKEYS_PER_IDENTITY = 20

# Not derived from the user agent: every passkey registered from the same browser would get the same
# string.
DEFAULT_PASSKEY_NAME = "Passkey"


def require_relying_party(config: GatewayConfig) -> RelyingParty:
    relying_party = config.webauthn_relying_party
    if relying_party is None:
        raise PasskeysNotConfiguredError
    return relying_party


async def _issue_challenge(db: AsyncSession, challenge: bytes, *, ceremony: str, user_id: uuid.UUID | None) -> None:
    """Expired rows are swept here, once per ceremony, so the sweep never runs on a read path. The
    caller commits.
    """
    now = datetime.now(UTC)
    await db.execute(delete(WebAuthnChallenge).where(col(WebAuthnChallenge.expires_at) < now))
    db.add(
        WebAuthnChallenge(
            challenge=bytes_to_base64url(challenge),
            ceremony=ceremony,
            user_id=user_id,
            expires_at=now + timedelta(seconds=WEBAUTHN_CHALLENGE_TTL_SECONDS),
        )
    )


async def _spend_challenge(db: AsyncSession, challenge: bytes, *, ceremony: str) -> uuid.UUID | None:
    """One conditional DELETE, not SELECT then delete, since single use is the security property and
    two requests could replay one assertion.
    """
    encoded = bytes_to_base64url(challenge)
    row = (
        await db.execute(
            delete(WebAuthnChallenge)
            .where(col(WebAuthnChallenge.challenge) == encoded)
            .returning(
                col(WebAuthnChallenge.ceremony),
                col(WebAuthnChallenge.user_id),
                col(WebAuthnChallenge.expires_at),
            )
        )
    ).first()
    if row is None:
        raise PasskeyCeremonyError
    spent_ceremony: str = row[0]
    issued_to: uuid.UUID | None = row[1]
    expires_at: datetime = row[2]
    if spent_ceremony != ceremony:
        raise PasskeyCeremonyError
    # SQLite hands the timestamp back naive.
    if (expires_at if expires_at.tzinfo is not None else expires_at.replace(tzinfo=UTC)) < datetime.now(UTC):
        raise PasskeyCeremonyError
    return issued_to


def _challenge_of(response: dict[str, Any]) -> bytes:
    """Read off clientDataJSON only as the lookup key and passed as ``expected_challenge``;
    authenticity comes from matching a row this server issued and from the signature.
    """
    try:
        client_data = base64url_to_bytes(response["response"]["clientDataJSON"])
    except (KeyError, TypeError, ValueError) as exc:
        raise PasskeyCeremonyError from exc
    try:
        return parse_client_data_json(client_data).challenge
    except (InvalidJSONStructure, ValueError) as exc:
        raise PasskeyCeremonyError from exc


async def _credentials_for(db: AsyncSession, user_id: uuid.UUID, rp_id: str) -> list[WebAuthnCredential]:
    """Filtered by ``rp_id`` because a row under a previous ID cannot be asserted now; not for
    names, use ``_all_credentials_for``.
    """
    result = await db.execute(
        select(WebAuthnCredential)
        .where(col(WebAuthnCredential.user_id) == user_id, col(WebAuthnCredential.rp_id) == rp_id)
        .order_by(col(WebAuthnCredential.created_at))
    )
    return list(result.scalars().all())


async def _all_credentials_for(db: AsyncSession, user_id: uuid.UUID) -> list[WebAuthnCredential]:
    """Names are unique per ``(user_id, name)`` without ``rp_id``, so the rp-filtered list would hit
    an ``IntegrityError`` reported as already registered.
    """
    result = await db.execute(
        select(WebAuthnCredential)
        .where(col(WebAuthnCredential.user_id) == user_id)
        .order_by(col(WebAuthnCredential.created_at))
    )
    return list(result.scalars().all())


async def _refuse_at_the_ceiling(db: AsyncSession, user_id: uuid.UUID) -> None:
    held = (
        await db.execute(
            select(func.count()).select_from(WebAuthnCredential).where(col(WebAuthnCredential.user_id) == user_id)
        )
    ).scalar_one()
    if held >= MAX_PASSKEYS_PER_IDENTITY:
        raise PasskeyLimitReachedError(MAX_PASSKEYS_PER_IDENTITY)


async def begin_registration(db: AsyncSession, config: GatewayConfig, identity: User) -> dict[str, Any]:
    """Issue registration options for a signed-in identity to hand to its browser.

    ``exclude_credentials`` names what this identity already holds, so an
    authenticator that is already registered declines up front with "you already
    have a passkey here" rather than minting a second credential for the same
    device. It is safe to publish: the caller is signed in and it is their own
    list.

    A discoverable (resident) credential is *required*, not preferred, because
    sign-in here is usernameless and a non-discoverable credential would
    register successfully and then never be offered at sign-in, which is the
    worst of the two outcomes. User verification is required too; see the
    module docstring.

    No attestation is asked for and no authenticator is singled out: a password
    manager or a phone answers with no attestation, and refusing those would
    leave only the hardware a person happens to own.

    The caller commits.
    """
    relying_party = require_relying_party(config)
    existing = await _credentials_for(db, identity.id, relying_party.rp_id)
    # Refused here as well as after verification; the later check holds, but refusing after the
    # person touched their key is worse.
    await _refuse_at_the_ceiling(db, identity.id)
    options = generate_registration_options(
        rp_id=relying_party.rp_id,
        rp_name=relying_party.name,
        # The identity's UUID, not its email: an opaque handle the authenticator files the
        # credential under, which would go stale if the address changed.
        user_id=identity.id.bytes,
        user_name=identity.email or "operator",
        user_display_name=identity.full_name or identity.email or "otari operator",
        exclude_credentials=[
            PublicKeyCredentialDescriptor(id=base64url_to_bytes(credential.credential_id)) for credential in existing
        ],
        authenticator_selection=AuthenticatorSelectionCriteria(
            resident_key=ResidentKeyRequirement.REQUIRED,
            user_verification=UserVerificationRequirement.REQUIRED,
        ),
    )
    await _issue_challenge(db, options.challenge, ceremony="registration", user_id=identity.id)
    parsed: dict[str, Any] = json.loads(options_to_json(options))
    return parsed


async def finish_registration(
    db: AsyncSession,
    config: GatewayConfig,
    identity: User,
    response: dict[str, Any],
    name: str | None,
) -> WebAuthnCredential:
    """The challenge must be one this identity was issued; the caller's commit retires it, so every
    refusal leaves it spendable for a retry.
    """
    relying_party = require_relying_party(config)
    challenge = _challenge_of(response)
    issued_to = await _spend_challenge(db, challenge, ceremony="registration")
    if issued_to != identity.id:
        raise PasskeyCeremonyError

    try:
        verified = verify_registration_response(
            credential=response,
            expected_challenge=challenge,
            expected_rp_id=relying_party.rp_id,
            expected_origin=list(relying_party.origins),
            require_user_verification=True,
        )
    except (InvalidRegistrationResponse, InvalidJSONStructure, ValueError) as exc:
        # The library's reason helps debug a failed registration and names no secret; the caller
        # still gets one sentence.
        logger.info("Passkey registration did not verify for identity %s: %s", identity.id, exc)
        raise PasskeyCeremonyError from None

    # Every credential, not just the current relying-party ID's: the unique constraint is
    # ``(user_id, name)`` with no rp_id. ``exclude_credentials`` stays relying-party scoped.
    existing = await _all_credentials_for(db, identity.id)
    await _refuse_at_the_ceiling(db, identity.id)

    credential = WebAuthnCredential(
        user_id=identity.id,
        credential_id=bytes_to_base64url(verified.credential_id),
        public_key=bytes_to_base64url(verified.credential_public_key),
        rp_id=relying_party.rp_id,
        sign_count=verified.sign_count,
        transports=_transports_of(response),
        backed_up=verified.credential_backed_up,
        aaguid=verified.aaguid,
        name=_unique_name(name, existing),
    )
    db.add(credential)
    try:
        await db.flush()
    except IntegrityError as exc:
        await db.rollback()
        # The unique index decides, since concurrent ceremonies would both pass a SELECT.
        logger.info("Passkey registration collided with an existing credential: %s", exc)
        raise PasskeyAlreadyRegisteredError from None
    return credential


def _transports_of(response: dict[str, Any]) -> list[str]:
    """Advisory hints for the next ceremony, so an authenticator reporting nothing or something
    unexpected costs a hint, not a registration.
    """
    raw = response.get("response", {}).get("transports") if isinstance(response.get("response"), dict) else None
    if not isinstance(raw, list):
        return []
    # Bounded because this is the one field stored as the client sent it; a longer invented name
    # loses a hint, not a registration.
    return [item for item in raw if isinstance(item, str) and len(item) <= 32][:8]


def _unique_name(requested: str | None, existing: list[WebAuthnCredential]) -> str:
    """A requested name that collides is refused; a defaulted one is numbered, or the ``(user_id,
    name)`` constraint would reject registering several unnamed passkeys.
    """
    taken = {credential.name for credential in existing}
    if requested is not None:
        cleaned = requested.strip()
        if cleaned:
            if cleaned in taken:
                raise PasskeyNameTakenError(cleaned)
            return cleaned
    if DEFAULT_PASSKEY_NAME not in taken:
        return DEFAULT_PASSKEY_NAME
    for suffix in range(2, MAX_PASSKEYS_PER_IDENTITY + 2):
        candidate = f"{DEFAULT_PASSKEY_NAME} {suffix}"
        if candidate not in taken:
            return candidate
    raise PasskeyNameTakenError(DEFAULT_PASSKEY_NAME)


async def begin_authentication(db: AsyncSession, config: GatewayConfig) -> dict[str, Any]:
    """The empty ``allowCredentials`` is deliberate: a list would let anyone ask which passkeys this
    deployment holds.
    """
    relying_party = require_relying_party(config)
    options = generate_authentication_options(
        rp_id=relying_party.rp_id,
        user_verification=UserVerificationRequirement.REQUIRED,
    )
    await _issue_challenge(db, options.challenge, ceremony="authentication", user_id=None)
    parsed: dict[str, Any] = json.loads(options_to_json(options))
    return parsed


async def finish_authentication(db: AsyncSession, config: GatewayConfig, response: dict[str, Any]) -> User:
    """Order matters: challenge, credential under the current relying-party ID, signature, then
    identity still active.
    """
    relying_party = require_relying_party(config)
    # Every challenge failure is re-raised as the sign-in failure, since a different status would
    # reveal which half was wrong on this unauthenticated path.
    try:
        challenge = _challenge_of(response)
        await _spend_challenge(db, challenge, ceremony="authentication")
    except PasskeyCeremonyError:
        raise PasskeySignInFailedError from None

    raw_id = response.get("rawId") or response.get("id")
    if not isinstance(raw_id, str):
        raise PasskeySignInFailedError
    row = (
        await db.execute(
            select(WebAuthnCredential, User)
            .join(User, col(User.id) == WebAuthnCredential.user_id)
            .where(
                col(WebAuthnCredential.credential_id) == raw_id,
                col(WebAuthnCredential.rp_id) == relying_party.rp_id,
            )
        )
    ).first()
    if row is None:
        raise PasskeySignInFailedError
    # Annotated rather than tuple-unpacked: a two-entity ``Row`` types as ``Any`` under mypy strict.
    credential: WebAuthnCredential = row[0]
    identity: User = row[1]
    if not identity.is_active:
        raise PasskeySignInFailedError

    _verify_assertion(db, relying_party, response, challenge, credential)
    return identity


def _verify_assertion(
    db: AsyncSession,
    relying_party: RelyingParty,
    response: dict[str, Any],
    challenge: bytes,
    credential: WebAuthnCredential,
) -> None:
    """Check an assertion's signature against ``credential`` and record the use.

    User verification is required, whatever the options asked for; see the
    module docstring.
    """
    try:
        verified = verify_authentication_response(
            credential=response,
            expected_challenge=challenge,
            expected_rp_id=relying_party.rp_id,
            expected_origin=list(relying_party.origins),
            credential_public_key=base64url_to_bytes(credential.public_key),
            credential_current_sign_count=credential.sign_count,
            require_user_verification=True,
        )
    except (InvalidAuthenticationResponse, InvalidJSONStructure, ValueError) as exc:
        logger.info("Passkey assertion did not verify for credential %s: %s", credential.id, exc)
        raise PasskeySignInFailedError from None

    # The library refuses a counter that went backwards (the clone signal), so storing the new one
    # keeps the check meaningful; a constant 0 is normal.
    credential.sign_count = verified.new_sign_count
    credential.backed_up = verified.credential_backed_up
    credential.last_used_at = datetime.now(UTC)
    db.add(credential)


async def begin_reauthentication(db: AsyncSession, config: GatewayConfig, identity: User) -> dict[str, Any]:
    """Issue options for a signed-in identity to prove it is still them, with a passkey.

    Unlike a sign-in, these name the identity's own usable passkeys in
    ``allowCredentials``. The caller is signed in and the list is theirs, so it
    publishes nothing, and it is what keeps a browser on a shared machine from
    offering somebody else's passkey for this account. The challenge names the
    identity, so it cannot be answered for another one.

    The caller commits.

    Raises:
        PasskeyCeremonyError: The identity holds no passkey this deployment can
            verify, so there is nothing to ask for.
    """
    relying_party = require_relying_party(config)
    held = await _credentials_for(db, identity.id, relying_party.rp_id)
    if not held:
        raise PasskeyCeremonyError
    options = generate_authentication_options(
        rp_id=relying_party.rp_id,
        allow_credentials=[
            PublicKeyCredentialDescriptor(id=base64url_to_bytes(credential.credential_id)) for credential in held
        ],
        user_verification=UserVerificationRequirement.REQUIRED,
    )
    await _issue_challenge(db, options.challenge, ceremony="reauthentication", user_id=identity.id)
    parsed: dict[str, Any] = json.loads(options_to_json(options))
    return parsed


async def finish_reauthentication(
    db: AsyncSession, config: GatewayConfig, identity: User, response: dict[str, Any]
) -> None:
    """Verify that ``identity`` itself just answered with one of its own passkeys.

    The challenge must be one issued to this identity for this ceremony, and the
    credential must be this identity's: an assertion from somebody else's passkey
    proves somebody else is at the keyboard, which is the opposite of the point.
    The caller commits, which retires the challenge.

    Raises:
        PasskeyReauthenticationFailedError: Any part of it does not hold.
    """
    relying_party = require_relying_party(config)
    try:
        challenge = _challenge_of(response)
        issued_to = await _spend_challenge(db, challenge, ceremony="reauthentication")
    except PasskeyCeremonyError:
        raise PasskeyReauthenticationFailedError from None
    if issued_to != identity.id:
        raise PasskeyReauthenticationFailedError
    raw_id = response.get("rawId") or response.get("id")
    if not isinstance(raw_id, str):
        raise PasskeyReauthenticationFailedError
    credential = (
        await db.execute(
            select(WebAuthnCredential).where(
                col(WebAuthnCredential.credential_id) == raw_id,
                col(WebAuthnCredential.user_id) == identity.id,
                col(WebAuthnCredential.rp_id) == relying_party.rp_id,
            )
        )
    ).scalar_one_or_none()
    if credential is None:
        raise PasskeyReauthenticationFailedError
    try:
        _verify_assertion(db, relying_party, response, challenge, credential)
    except PasskeySignInFailedError:
        raise PasskeyReauthenticationFailedError from None


async def list_credentials(db: AsyncSession, user_id: uuid.UUID) -> list[WebAuthnCredential]:
    """Not filtered by relying-party ID, or a moved ID would hide orphaned rows people need to
    delete.
    """
    result = await db.execute(
        select(WebAuthnCredential)
        .where(col(WebAuthnCredential.user_id) == user_id)
        .order_by(col(WebAuthnCredential.created_at))
    )
    return list(result.scalars().all())


async def rename_credential(
    db: AsyncSession, user_id: uuid.UUID, credential_id: uuid.UUID, name: str
) -> WebAuthnCredential:
    """Scoped to ``user_id`` in the same statement that finds the row, so another identity's passkey
    is indistinguishable from one that does not exist.
    """
    credential = await _owned_credential(db, user_id, credential_id)
    cleaned = name.strip()
    if not cleaned:
        raise PasskeyNameTakenError(name)
    if cleaned == credential.name:
        return credential
    clash = (
        await db.execute(
            select(func.count())
            .select_from(WebAuthnCredential)
            .where(
                col(WebAuthnCredential.user_id) == user_id,
                col(WebAuthnCredential.name) == cleaned,
                col(WebAuthnCredential.id) != credential_id,
            )
        )
    ).scalar_one()
    if clash:
        raise PasskeyNameTakenError(cleaned)
    credential.name = cleaned
    db.add(credential)
    return credential


async def _owned_credential(db: AsyncSession, user_id: uuid.UUID, credential_id: uuid.UUID) -> WebAuthnCredential:
    credential = (
        await db.execute(
            select(WebAuthnCredential).where(
                col(WebAuthnCredential.id) == credential_id,
                col(WebAuthnCredential.user_id) == user_id,
            )
        )
    ).scalar_one_or_none()
    if credential is None:
        raise PasskeyNotFoundError(credential_id)
    return credential


async def has_any_credential(db: AsyncSession, config: GatewayConfig) -> bool:
    """Scoped to the current relying-party ID because rows under a previous one cannot answer; read
    by ``GET /v1/bootstrap``.
    """
    relying_party = config.webauthn_relying_party
    if relying_party is None:
        return False
    found = (
        await db.execute(
            select(col(WebAuthnCredential.id)).where(col(WebAuthnCredential.rp_id) == relying_party.rp_id).limit(1)
        )
    ).first()
    return found is not None


def to_public(credential: WebAuthnCredential, *, relying_party_id: str | None) -> WebAuthnCredentialPublic:
    """Carries no key material. ``relying_party_id`` is passed in so this stays a pure projection,
    and it decides ``is_usable``.
    """
    return WebAuthnCredentialPublic(
        id=credential.id,
        name=credential.name,
        credential_id=credential.credential_id,
        rp_id=credential.rp_id,
        is_usable=relying_party_id is not None and credential.rp_id == relying_party_id,
        transports=list(credential.transports),
        backed_up=credential.backed_up,
        created_at=credential.created_at,
        last_used_at=credential.last_used_at,
    )
