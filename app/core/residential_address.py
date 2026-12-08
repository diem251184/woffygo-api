"""Validated residential address components."""
import re
import unicodedata
from datetime import date

ADDRESS_LIMITS = {'address_street': 80, 'address_number': 20, 'address_floor': 12, 'address_unit': 12, 'address_neighborhood': 40, 'address_locality': 60, 'address_province': 40, 'address_postal_code': 8, 'address_country': 2}
ADDRESS_REQUIRED = frozenset(['address_country', 'address_locality', 'address_neighborhood', 'address_number', 'address_postal_code', 'address_province', 'address_street'])
ADDRESS_LABELS = {'address_street': 'Calle', 'address_number': 'Numero', 'address_floor': 'Piso', 'address_unit': 'Departamento', 'address_neighborhood': 'Barrio', 'address_locality': 'Localidad', 'address_province': 'Provincia', 'address_postal_code': 'CP', 'address_country': 'Pais'}
ADDRESS_FIELDS = frozenset(ADDRESS_LIMITS)


def plausible_birth_date(value, today=None):
    if type(value) is not date:
        return False

    today = today or date.today()

    age = today.year - value.year - (
        (today.month, today.day) < (value.month, value.day)
    )

    return value <= today and 0 <= age <= 120


def normalize_address(values):
    result = {}

    for field, maximum in ADDRESS_LIMITS.items():
        value = values.get(field)

        if value is None:
            value = ""
        elif not isinstance(value, str):
            raise ValueError("Componente de domicilio invalido.")

        if any(
            unicodedata.category(char).startswith("C")
            for char in value
        ):
            raise ValueError("Caracter de domicilio no permitido.")

        value = value.strip()

        if field in (
            "address_postal_code",
            "address_country",
        ):
            value = value.upper()

        if field == "address_number" and value.upper() == "S/N":
            value = "S/N"

        if "," in value or len(value) > maximum:
            raise ValueError("Componente de domicilio invalido.")

        if field in ADDRESS_REQUIRED and not value:
            raise ValueError("Completa los campos obligatorios del domicilio.")

        result[field] = value or None

    number = result["address_number"]

    if not re.fullmatch(
        r"(?:S/N|[0-9][0-9A-Za-z /-]{0,19})",
        number,
    ):
        raise ValueError("Numero invalido. Usa S/N si corresponde.")

    if not re.fullmatch(
        r"(?:[0-9]{4}|[A-Z][0-9]{4}[A-Z]{3})",
        result["address_postal_code"],
    ):
        raise ValueError("Codigo postal argentino invalido.")

    if result["address_country"] != "AR":
        raise ValueError("El domicilio debe corresponder a Argentina.")

    parts = []

    for field, label in ADDRESS_LABELS.items():
        value = result[field]

        if value is not None:
            if field == "address_country":
                value = "Argentina"

            parts.append(f"{label}: {value}")

    formatted = ", ".join(parts)

    if len(formatted) > 255:
        raise ValueError("El domicilio completo supera 255 caracteres.")

    return result, formatted


def apply_address_model(model, required=False):
    supplied = ADDRESS_FIELDS.intersection(model.model_fields_set)

    if not supplied and not required:
        return model

    if not ADDRESS_REQUIRED.issubset(supplied):
        raise ValueError("Completa el domicilio estructurado.")

    fields, formatted = normalize_address({
        name: getattr(model, name)
        for name in ADDRESS_FIELDS
    })

    # The server derives the compatibility field.
    # Do not trust a client-supplied formatted address.
    for name, value in fields.items():
        setattr(model, name, value)

    model.address = formatted
    return model
