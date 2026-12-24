"""Contacts (``config/contacts.yaml``): the names the owner uses for people, so "email Sam" and "text Mom" reach the
right person. Only a listed name or alias, or a literal address or number, ever matches: a message never goes to a
guess, and two people sharing a name is an error, not a coin toss."""

from __future__ import annotations

import re
from pathlib import Path

import yaml
from pydantic import BaseModel, ConfigDict, ValidationError

from .settings import ConfigError, describe

EMAIL = re.compile(r"[^@\s]+@[^@\s]+\.[A-Za-z]{2,}")
PHONE = re.compile(r"\+?[\d\s().-]{7,}")


class Contact(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str
    email: str = ""
    phone: str = ""
    aliases: list[str] = []


class ContactsError(LookupError):
    """The spoken name doesn't pick out exactly one contact; the message says what to do."""


class Contacts:
    def __init__(self, path: Path) -> None:
        self.path = path

    def all(self) -> list[Contact]:
        if not self.path.exists():
            return []
        try:
            data = yaml.safe_load(self.path.read_text(encoding="utf-8")) or {}
            return [Contact.model_validate(item) for item in data.get("contacts") or []]
        except yaml.YAMLError:
            raise ConfigError(f"{self.path} isn't valid YAML. Fix it and try again.") from None
        except ValidationError as exc:
            raise ConfigError(describe(self.path, exc)) from None

    def find(self, spoken: str) -> Contact:
        said = " ".join(spoken.strip().strip(".,!?").split())
        if EMAIL.fullmatch(said):
            return Contact(name=said, email=said)
        if PHONE.fullmatch(said) and sum(c.isdigit() for c in said) >= 7:
            return Contact(name=said, phone=said)
        key = re.sub(r"^(?:my|to)\s+", "", said.casefold())
        matches = [c for c in self.all() if key in {n.casefold() for n in (c.name, *c.aliases)}]
        if len(matches) > 1:
            raise ContactsError(f"More than one contact is called {said}; give one of them an alias in "
                                f"{self.path.name}.")
        if not matches:
            raise ContactsError(f"I don't have {said} in your contacts; add them to {self.path}, or say the "
                                "address or number.")
        return matches[0]

    def knows(self, contact: Contact) -> bool:
        """Whether this address or number belongs to a stored contact: matched exactly (Q-SAFE1a)."""
        email = contact.email.casefold().strip()
        digits = re.sub(r"\D", "", contact.phone)[-10:]
        return any((email and stored.email.casefold() == email)
                   or (digits and stored.phone and re.sub(r"\D", "", stored.phone)[-10:] == digits)
                   for stored in self.all())

    def name_for(self, address: str) -> str:
        """A known contact's name for an email address or phone number, else the address itself."""
        wanted = address.casefold().strip()
        digits = re.sub(r"\D", "", address)[-10:]
        for contact in self.all():
            if contact.email and contact.email.casefold() == wanted:
                return contact.name
            if digits and contact.phone and re.sub(r"\D", "", contact.phone)[-10:] == digits:
                return contact.name
        return address


CONTACTS_YAML = """\
# The people you talk about by name. "email Sam" or "text Mom" goes only to a name or alias listed here, or to an
# address or number you say out loud.
contacts: []
#  - name: Sam Lee
#    email: sam@example.com
#    phone: "+1 555 010 2233"
#    aliases: [Sam]
"""
