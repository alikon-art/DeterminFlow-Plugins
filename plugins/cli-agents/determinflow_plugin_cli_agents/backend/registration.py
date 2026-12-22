"""Optional runtime fields shared by the CLI registrations."""
from dataclasses import fields


def supported_fields(contract: type, **options):
    names = {field.name for field in fields(contract)}
    return {name: value for name, value in options.items() if name in names}
