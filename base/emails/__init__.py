"""Transactional email: repo templates (templates/emails/) rendered by Django, sent by
`base.auth_email.send_message`. docs/email-inventory.md lists every email and its trigger."""

from .render import Money, Phone, render, send, send_after_commit, send_to_user  # noqa: F401
