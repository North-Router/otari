"""Modeling no transport as ``None`` lets a surface ask whether mail exists before offering an
affordance that depends on it.
"""

import json
import smtplib
import ssl
from email.charset import Charset
from email.errors import MessageError
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from email.utils import formataddr, formatdate, make_msgid, parseaddr
from typing import Any, Protocol

from gateway.core.addresses import normalized_address
from gateway.core.config import GatewayConfig
from gateway.services.mail.message import MailDeliveryError, MailEnvelope

# Every SMTP step is bounded by this, so a black-holed host costs one worker thread this long and
# not indefinitely.
SMTP_TIMEOUT_SECONDS = 10


def sanitize_header_value(value: str) -> str:
    """Strip CR/LF so a value cannot inject or malform an email header; shared with ``render_email``
    since the risk is the same for any header.
    """
    return value.replace("\r", " ").replace("\n", " ")


def _is_sent_as_given(address: str) -> bool:
    return normalized_address(address) == address.lower() and parseaddr(address) == ("", address)


def redact_email(email: str) -> str:
    if not _is_sent_as_given(email):
        return "***"
    local, _, domain = email.partition("@")
    return f"{local[:1]}***@{domain}"


def _from_header(name: str, address: str) -> str:
    """formataddr quotes a name holding "@" or "." but leaves an ASCII name holding "=?" as is,
    which a client would decode as an encoded word.
    """
    if "=?" in name:
        # Raises for a non-ASCII address, as formataddr does; the SMTP transport reports that
        # UnicodeError as a delivery failure.
        address.encode("ascii")
        return f"{Charset('utf-8').header_encode(name)} <{address}>"
    return formataddr((name, address))


def _event_part(event: dict[str, Any]) -> MIMEText:
    """One event payload as a named JSON attachment, keyed stably for a consumer to parse.

    Constructed as UTF-8 because that is what makes ``MIMEText`` base64-wrap the
    payload: ``json.dumps`` puts a whole event on one line, and a large one
    would run past RFC 5322's 998-octet line limit unwrapped. The charset is
    then dropped from the header, since RFC 8259 defines none for
    ``application/json`` and ``json.dumps`` escapes everything outside ASCII,
    which is UTF-8 as it stands.
    """
    part = MIMEText(json.dumps(event, sort_keys=True), "plain", "utf-8")
    part.replace_header("Content-Type", "application/json")
    part.set_param("name", "otari-event.json", header="Content-Type")
    part.add_header("Content-Disposition", "attachment", filename="otari-event.json")
    return part


def build_mime(envelope: MailEnvelope) -> MIMEMultipart:
    """Assemble the message a transport puts on the wire.

    Without ``envelope.message.event`` this is the ``multipart/alternative`` of
    plain text and HTML every message has always been. With one, the
    alternative becomes the first part of a ``multipart/mixed`` whose second
    part is the event as a JSON attachment. The headers sit on the top-level
    message either way.

    Shared rather than per-transport: what a message *is* does not depend on how
    it travels.
    """
    event = envelope.message.event
    message = MIMEMultipart("mixed" if event is not None else "alternative")
    # With an event the two body parts sit in an inner alternative beside it; without one,
    # this stays the plain multipart/alternative it has always been.
    body = MIMEMultipart("alternative") if event is not None else message
    subject = sanitize_header_value(envelope.message.subject)
    # A subject that holds "=?" is encoded, because a mail client would decode it as an encoded word.
    message["Subject"] = Charset("utf-8").header_encode(subject) if "=?" in subject else subject
    # A stray CR/LF in ``sender_name`` would raise HeaderParseError on every send, with one warning
    # that never points at the From name.
    message["From"] = _from_header(
        sanitize_header_value(envelope.sender_name), sanitize_header_value(envelope.sender_email)
    )
    message["To"] = sanitize_header_value(envelope.to)
    if envelope.reply_to:
        message["Reply-To"] = sanitize_header_value(envelope.reply_to)
    # Receivers score their absence as spam and smtplib adds neither. The
    # Message-ID domain follows the sender so the id stays a real domain-literal
    # where the host's own hostname is meaningless (containers).
    message["Date"] = formatdate(usegmt=True)
    sender_domain = sanitize_header_value(envelope.sender_email).rpartition("@")[2].strip()
    message["Message-ID"] = make_msgid(domain=sender_domain or None)
    # Plain text first, then HTML: per RFC 2046, a mail client renders the last
    # alternative it understands, so this is the order that prefers HTML.
    body.attach(MIMEText(envelope.message.text, "plain"))
    body.attach(MIMEText(envelope.message.html, "html"))
    if event is not None:
        message.attach(body)
        message.attach(_event_part(event))
    return message


_REFUSED_STEPS: tuple[tuple[type[smtplib.SMTPResponseException], str], ...] = (
    (smtplib.SMTPAuthenticationError, "the sign-in"),
    (smtplib.SMTPConnectError, "the connection"),
    (smtplib.SMTPDataError, "the message"),
    (smtplib.SMTPHeloError, "the greeting"),
    (smtplib.SMTPSenderRefused, "the sender"),
)


def _failure_reason(exc: Exception) -> str:
    if isinstance(exc, smtplib.SMTPRecipientsRefused):
        codes = sorted({code for code, _reply in exc.recipients.values()})
        return f"The email server refused the recipient ({', '.join(map(str, codes))})."
    if isinstance(exc, smtplib.SMTPResponseException):
        step = next((step for kind, step in _REFUSED_STEPS if isinstance(exc, kind)), "the request")
        return f"The email server refused {step} ({exc.smtp_code})."
    if isinstance(exc, smtplib.SMTPNotSupportedError):
        return f"The email server lacks a feature this send needs: {exc}"
    if isinstance(exc, smtplib.SMTPServerDisconnected):
        return "The email server closed the connection."
    if isinstance(exc, smtplib.SMTPException):
        return "The email server could not complete the send."
    if isinstance(exc, OSError):
        detail = str(exc)
        return f"The connection to the email server failed: {detail}" if detail else "The email server did not answer."
    return "The message could not be prepared for sending."


class MailTransport(Protocol):
    """``deliver`` is synchronous and may block; the mailer off-loads it to a thread, and it raises
    ``MailDeliveryError`` rather than returning a status.
    """

    name: str

    def deliver(self, envelope: MailEnvelope) -> None: ...


class SmtpTransport:
    name = "smtp"

    def __init__(self, *, host: str, port: int, use_tls: bool, user: str | None, password: str | None) -> None:
        self._host = host
        self._port = port
        self._use_tls = use_tls
        self._user = user
        self._password = password

    def deliver(self, envelope: MailEnvelope) -> None:
        if not _is_sent_as_given(envelope.to):
            raise MailDeliveryError("The recipient is not a plain email address.")
        if envelope.reply_to and not _is_sent_as_given(envelope.reply_to):
            raise MailDeliveryError("The reply address is not a plain email address.")
        try:
            with smtplib.SMTP(self._host, self._port, timeout=SMTP_TIMEOUT_SECONDS) as client:
                if self._use_tls:
                    # ``smtplib.starttls()`` with no context skips certificate and hostname
                    # verification, so STARTTLS needs ``ssl.create_default_context()``.
                    client.starttls(context=ssl.create_default_context())
                if self._user and self._password:
                    client.login(self._user, self._password)
                # ``as_string()`` is where a malformed header raises, and the sender is sanitized
                # because smtplib raises ValueError for a newline in MAIL FROM.
                client.sendmail(
                    sanitize_header_value(envelope.sender_email),
                    [envelope.to],
                    build_mime(envelope).as_string(),
                )
        # ValueError is how smtplib refuses a newline in an address; this method raises
        # MailDeliveryError or nothing.
        except (OSError, smtplib.SMTPException, MessageError, UnicodeError, ValueError) as exc:
            raise MailDeliveryError(_failure_reason(exc)) from exc


def select_transport(config: GatewayConfig) -> MailTransport | None:
    """``config.mail_transport`` is validated at load, so an explicit ``smtp`` cannot reach here
    without the settings it needs.
    """
    if config.effective_mail_transport == "smtp" and config.smtp_host and config.mail_from_email:
        return SmtpTransport(
            host=config.smtp_host,
            port=config.smtp_port,
            use_tls=config.smtp_tls,
            user=config.smtp_user,
            password=config.smtp_password,
        )
    return None


__all__ = [
    "SMTP_TIMEOUT_SECONDS",
    "MailTransport",
    "SmtpTransport",
    "build_mime",
    "normalized_address",
    "redact_email",
    "sanitize_header_value",
    "select_transport",
]
