"""Email address check for signup (Flask-free).

``check_email(address)`` -> ``(normalized, error or None)``. Syntax follows the RFCs
(library ``email-validator``); with ``EMAIL_CHECK_DNS`` on (the default) the domain must
also be able to receive mail (MX/A record). A DNS timeout is not an error: the syntax
already passed, and a slow resolver must not block a signup. One fixed message for every
failure (format or domain): nothing from the library reaches the client.
"""
import logging
import os

from email_validator import EmailNotValidError, EmailUndeliverableError, validate_email

log = logging.getLogger("pulsenet.email")

INVALID_FORMAT = "Invalid email format"
INVALID_DOMAIN = INVALID_FORMAT  # same words: never say why an address failed
_OFF = {"0", "false", "no", "off"}


def dns_check_enabled(environ=None):
    """``EMAIL_CHECK_DNS``: on unless 0/false/no/off."""
    value = (environ if environ is not None else os.environ).get("EMAIL_CHECK_DNS", "1")
    return value.strip().lower() not in _OFF


def check_email(address, *, check_dns=None):
    """Returns ``(normalized address, None)`` or ``(address, error message)``."""
    if check_dns is None:
        check_dns = dns_check_enabled()
    try:
        result = validate_email(address, check_deliverability=check_dns)
    except EmailUndeliverableError:
        return address, INVALID_DOMAIN
    except EmailNotValidError:
        return address, INVALID_FORMAT
    except Exception as exc:  # resolver trouble: fail open, on the syntax alone
        log.warning("email DNS check failed: %s", type(exc).__name__)
        return check_email(address, check_dns=False)
    return result.normalized, None
