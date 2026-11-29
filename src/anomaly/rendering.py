"""Render untrusted notification text with a small HTML allowlist."""

import datetime
import re

import markdown
import nh3
from markupsafe import Markup


def render_description(description):
    html = markdown.markdown(description or '')
    cleaned = nh3.clean(
        html,
        tags={'p', 'br', 'a', 'strong', 'em', 'b', 'i', 'ul', 'ol', 'li',
              'blockquote', 'code', 'pre', 'hr', 'sub', 'sup'},
        attributes={'a': {'href', 'title'}},
        url_schemes={'http', 'https'},
        link_rel='noopener noreferrer',
    )
    # Only sanitized fragments acquire the safe marker; templates autoescape
    # plain strings instead of unconditionally trusting the database field.
    return Markup(cleaned)


def get_datetime_from_description(description: str) -> datetime.datetime | None:
    """
    Parses a description string, extracts the UTC timestamp,
    and converts it to a datetime object.
    """
    if not description:
        return None

    match = re.search(r"UTC.*?([\d]{4}-[\d]{2}-[\d]{2}\s[\d:.]+)", description)
    if not match:
        return None

    utc_str = match.group(1).strip()

    for fmt in ("%Y-%m-%d %H:%M:%S.%f", "%Y-%m-%d %H:%M:%S"):
        try:
            return datetime.datetime.strptime(utc_str, fmt)
        except ValueError:
            continue

    return None


def notification_is_visible(description, now_utc):
    observed_at = get_datetime_from_description(description)
    return observed_at is not None and observed_at >= now_utc - datetime.timedelta(days=7)
