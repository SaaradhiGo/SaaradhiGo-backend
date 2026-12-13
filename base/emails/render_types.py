"""Typed facts a template formats for the recipient's market (see render.fmt)."""

from dataclasses import dataclass


@dataclass(frozen=True)
class Money:
    amount: object
    currency: str


@dataclass(frozen=True)
class Phone:
    """Always shown masked to its last four digits."""
    number: str
