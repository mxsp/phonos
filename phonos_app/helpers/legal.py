"""Identify the local notice linked by the registration form, not external contracts."""
from flask import request

# Change on substantive notice edits. Archive each revision with the release.
NOTICE_REVISION = "2.0.005"


def deployment_scope():
    host = request.host.lower().split(':')[0].rstrip('.')
    return {
        'preview.fyreflysystems.de': 'internal',
        'app.fyreflysystems.de': 'hosted',
    }.get(host, 'independent')


def notice_id(lang):
    return f"{NOTICE_REVISION}/{deployment_scope()}/{lang}"


def valid_notice(value):
    # Older clients can send affirmative acceptance without a revision.
    # Leave their revision unknown rather than attributing today's text to them.
    return value is None or value in (notice_id('de'), notice_id('en'))


def operator_notice_url(page):
    """Only independent deployments supply their own legal document links."""
    import os
    from urllib.parse import urlsplit

    if deployment_scope() != "independent":
        return None
    key = {"terms": "PHONOS_TERMS_URL", "privacy": "PHONOS_PRIVACY_URL",
           "impressum": "PHONOS_IMPRINT_URL"}[page]
    url = os.environ.get(key, "").strip()
    try:
        parts = urlsplit(url)
        if (parts.scheme == "https" and parts.hostname and parts.username is None
                and not any(c.isspace() or c == "\\" for c in url)):
            return url
    except ValueError:
        pass
    return None
