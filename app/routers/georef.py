"""Sugerencia de domicilio solicitada por el usuario."""

import hashlib
import json
import re
import unicodedata
import urllib.parse
import urllib.request
import urllib.error

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy.exc import SQLAlchemyError

from app.core.auth_rate_limit import (
    consume_attempt,
    request_origin,
    origin_digest,
)
from app.core.config import settings
from app.core.database import engine


router = APIRouter(
    prefix="/georef",
    tags=["georef"],
)

SOURCE = "Georef Argentina"
GEOREF_URL = (
    "https://apis.datos.gob.ar/georef/api/v2.0/ubicacion"
)


class LocationRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    latitude: float = Field(
        ge=-90, le=90, allow_inf_nan=False, strict=True
    )
    longitude: float = Field(
        ge=-180, le=180, allow_inf_nan=False, strict=True
    )


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(
        self, req, fp, code, msg, headers, newurl
    ):
        return None


def reserve_georef(request: Request):
    # Solo contadores de uso, nunca coordenadas.
    try:
        origin = request_origin(request)

        key = origin_digest(
            settings.SECRET_KEY,
            "georef:" + origin,
        )

        global_key = hashlib.sha256(
            b"woffygo:global-georef:v1"
        ).hexdigest()

        policies = (
            ("georef_origin", key, 8, 900),
            ("georef_min", global_key, 15, 60),
            ("georef_day", global_key, 1000, 86400),
        )

        for scope, client_key, maximum, window in policies:
            if not consume_attempt(
                engine, scope, client_key,
                maximum, window
            ):
                raise HTTPException(
                    429,
                    "Limite temporal de consultas de domicilio.",
                    headers={"Retry-After": str(window)},
                )

    except (SQLAlchemyError, ValueError, TypeError):
        raise HTTPException(
            503, "Consulta geografica no disponible."
        ) from None


def mapping(value):
    return value if isinstance(value, dict) else {}


def safe_text(value, limit):
    if not isinstance(value, str):
        return ""

    value = value.strip()

    if (
        not value or len(value) > limit
        or "," in value
        or any(
            unicodedata.category(c).startswith("C")
            for c in value
        )
    ):
        return ""

    return value


def named(value, limit):
    return safe_text(mapping(value).get("nombre"), limit)


def parse_georef(payload):
    location = mapping(
        mapping(payload).get("ubicacion")
    )

    province = named(location.get("provincia"), 40)

    if not province:
        return {}

    locality = (
        named(location.get("localidad"), 60)
        or named(location.get("localidad_censal"), 60)
    )

    direction = mapping(location.get("direccion"))

    street = (
        named(location.get("calle"), 80)
        or named(direction.get("calle"), 80)
    )

    height = mapping(
        location.get("altura") or direction.get("altura")
    )

    number = ""
    raw = height.get("valor")

    unit = height.get("unidad")

    if (
        street
        and unit in (None, "", "nro", "numero", "número")
        and isinstance(raw, (str, int))
        and not isinstance(raw, bool)
    ):
        value = str(raw).strip()

        if re.fullmatch(r"[1-9][0-9]{0,7}", value):
            number = value

    # Municipio y departamento no se usan como
    # localidad, barrio ni codigo postal.

    fields = {
        "address_province": province,
        "address_locality": locality,
        "address_street": street,
        "address_number": number,
    }

    return {
        key: value
        for key, value in fields.items()
        if value
    }


def fetch_georef(latitude, longitude):
    # URL fija, TLS verificado, sin redirecciones.
    # No se registran las coordenadas ni la respuesta.
    query = urllib.parse.urlencode({
        "lat": latitude,
        "lon": longitude,
        "campos": "completo",
    })

    request = urllib.request.Request(
        GEOREF_URL + "?" + query,
        headers={
            "Accept": "application/json",
            "User-Agent": "WoffyGo-Georef/1.0",
        },
    )

    opener = urllib.request.build_opener(NoRedirect())

    with opener.open(request, timeout=8) as response:
        if response.status != 200:
            raise ValueError("GEOREF_STATUS")

        raw = response.read(262145)

        if len(raw) > 262144:
            raise ValueError("GEOREF_SIZE")

        return json.loads(raw)


@router.post(
    "/reverse",
    dependencies=[Depends(reserve_georef)],
)
def reverse_address(payload: LocationRequest):
    try:
        data = fetch_georef(
            payload.latitude,
            payload.longitude,
        )

        fields = parse_georef(data)

        if not fields:
            raise HTTPException(
                404, "Sin domicilio geografico disponible."
            )

        return JSONResponse(
            {
                "source": SOURCE,
                "fields": fields,
                "approximate": True,
            },
            headers={
                "Cache-Control": "no-store",
            },
        )

    except (
        urllib.error.URLError,
        TimeoutError,
        ValueError,
        OSError,
    ):
        raise HTTPException(
            503, "Georef temporalmente no disponible."
        ) from None
