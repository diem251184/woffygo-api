"""Veterinary POI lookup exclusively for transport booking."""

import hashlib
import json
import math
import os
import unicodedata

from urllib.parse import urlencode
from urllib.request import (
    Request,
    build_opener,
    HTTPRedirectHandler,
)
from urllib.error import HTTPError


CATEGORY = "pet.veterinary"
PROVIDER_URL = "https://api.geoapify.com/v2/places"
MAX_RESULTS = 12
RADIUS_METERS = 60000


class VeterinarySearchUnavailable(Exception):
    pass


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def _normalize(value):
    text = unicodedata.normalize("NFKD", str(value or ""))
    return " ".join(
        "".join(c for c in text if not unicodedata.combining(c))
        .casefold()
        .split()
    )


def _coordinates(latitude, longitude):
    if isinstance(latitude, bool) or isinstance(longitude, bool):
        raise ValueError("Invalid coordinates")

    lat = float(latitude)
    lon = float(longitude)

    if not math.isfinite(lat) or not math.isfinite(lon):
        raise ValueError("Invalid coordinates")

    if not (-90 <= lat <= 90 and -180 <= lon <= 180):
        raise ValueError("Invalid coordinates")

    if lat == 0 and lon == 0:
        raise ValueError("Invalid coordinates")

    return lat, lon


def _distance_km(lat1, lon1, lat2, lon2):
    dlat = math.radians(lat2 - lat1)
    dlon = math.radians(lon2 - lon1)

    a = (
        math.sin(dlat / 2) ** 2
        + math.cos(math.radians(lat1))
        * math.cos(math.radians(lat2))
        * math.sin(dlon / 2) ** 2
    )

    return 6371 * 2 * math.asin(min(1.0, math.sqrt(a)))


def build_params(query, latitude, longitude):
    lat, lon = _coordinates(latitude, longitude)

    query = str(query or "").strip()

    if len(query) > 100:
        raise ValueError("Invalid search length")

    center = f"{lon:.2f},{lat:.2f}"

    params = {
        "categories": CATEGORY,
        "filter": f"circle:{center},{RADIUS_METERS}",
        "bias": f"proximity:{center}",
        "limit": MAX_RESULTS,
        "lang": "es",
    }

    generic = {
        "",
        "veterinaria",
        "veterinarias",
        "veterinario",
        "veterinarios",
        "clinica veterinaria",
        "hospital veterinario",
    }

    if _normalize(query) not in generic:
        params["name"] = query

    return params


def parse_results(data, latitude, longitude):
    results = []
    seen_ids = set()

    if not isinstance(data, dict):
        return results

    for feature in data.get("features", []) or []:
        if not isinstance(feature, dict):
            continue

        p = feature.get("properties") or {}
        if not isinstance(p, dict):
            continue

        categories = p.get("categories") or []

        if not isinstance(categories, list):
            continue

        if CATEGORY not in categories:
            continue

        if str(p.get("country_code", "")).lower() != "ar":
            continue

        try:
            lat, lon = _coordinates(p.get("lat"), p.get("lon"))
        except (TypeError, ValueError):
            continue

        distance = _distance_km(latitude, longitude, lat, lon)

        if distance > 61:
            continue

        name = str(p.get("name") or "").strip()
        address = str(p.get("formatted") or "").strip()

        if not address:
            continue

        label = name or "Veterinaria sin nombre"

        display = (
            address
            if name and _normalize(address).startswith(_normalize(name))
            else f"{label} - {address}"
        )

        place_id = p.get("place_id") or hashlib.sha256(
            f"{label}|{address}|{lat:.6f}|{lon:.6f}".encode()
        ).hexdigest()

        place_id = "geoapify:" + str(place_id)

        if place_id in seen_ids:
            continue

        duplicate = any(
            _normalize(old["name"]) == _normalize(name)
            and _distance_km(
                old["latitude"],
                old["longitude"],
                lat,
                lon,
            ) <= 0.015
            for old in results
        )

        if duplicate:
            continue

        seen_ids.add(place_id)

        results.append({
            "id": place_id,
            "name": name,
            "displayName": display,
            "shortAddress": address,
            "latitude": lat,
            "longitude": lon,
            "city": p.get("city") or p.get("town") or "",
            "exactNumber": bool(p.get("housenumber")),
            "approximateStreetOnly": False,
            "distanceKm": round(distance, 1),
            "source": "geoapify",
            "category": CATEGORY,
        })

    return sorted(
        results,
        key=lambda item: item["distanceKm"],
    )[:MAX_RESULTS]


def search_veterinaries(query, latitude, longitude):
    params = build_params(query, latitude, longitude)

    key = os.getenv("GEOAPIFY_API_KEY", "").strip()

    if not key:
        raise VeterinarySearchUnavailable(
            "Veterinary search is not configured"
        )

    params["apiKey"] = key

    request = Request(
        PROVIDER_URL + "?" + urlencode(params),
        headers={"Accept": "application/json"},
        method="GET",
    )

    try:
        opener = build_opener(_NoRedirect())

        with opener.open(request, timeout=8) as response:
            raw = response.read(262145)

        if len(raw) > 262144:
            raise VeterinarySearchUnavailable(
                "Invalid provider response"
            )

        data = json.loads(raw)

        return parse_results(
            data,
            float(latitude),
            float(longitude),
        )

    except HTTPError as error:
        if error.code == 429:
            raise VeterinarySearchUnavailable(
                "Veterinary search temporarily limited"
            ) from None

        raise VeterinarySearchUnavailable(
            "Veterinary search unavailable"
        ) from None

    except Exception:
        raise VeterinarySearchUnavailable(
            "Veterinary search unavailable"
        ) from None
