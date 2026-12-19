from io import BytesIO
from uuid import uuid4
import re
import warnings

from PIL import Image, ImageOps


MAX_BYTES = 5 * 1024 * 1024
MAX_PIXELS = 16_000_000

FORMATS = {
    "JPEG": "image/jpeg",
    "PNG": "image/png",
    "WEBP": "image/webp",
}


class VeterinaryMediaError(ValueError):
    pass


def prepare_image(data, content_type, kind):
    if kind not in ("logo", "image"):
        raise VeterinaryMediaError("Tipo de imagen invalido")

    if not isinstance(data, bytes) or not 0 < len(data) <= MAX_BYTES:
        raise VeterinaryMediaError("Tamano invalido")

    try:
        with warnings.catch_warnings():
            warnings.simplefilter("error", Image.DecompressionBombWarning)

            with Image.open(BytesIO(data)) as original:
                if FORMATS.get(original.format) != content_type:
                    raise VeterinaryMediaError("Formato no admitido")

                if original.width * original.height > MAX_PIXELS:
                    raise VeterinaryMediaError("Resolucion excesiva")

                if getattr(original, "is_animated", False):
                    raise VeterinaryMediaError("Imagen animada no admitida")

                original.load()
                corrected = ImageOps.exif_transpose(original)

                rgba = corrected.convert("RGBA")
                size = 1024 if kind == "logo" else 1600
                rgba.thumbnail((size, size), Image.Resampling.LANCZOS)

                output = BytesIO()

                if kind == "logo":
                    clean = Image.new("RGBA", rgba.size)
                    clean.paste(rgba)
                    clean.save(output, format="PNG", optimize=True)
                    extension = "png"
                else:
                    clean = Image.new("RGB", rgba.size, "white")
                    clean.paste(rgba, mask=rgba.getchannel("A"))
                    clean.save(output, format="JPEG", quality=88, optimize=True)
                    extension = "jpg"

                result = output.getvalue()

                if not 0 < len(result) <= MAX_BYTES:
                    raise VeterinaryMediaError("Imagen preparada demasiado grande")

                return result, extension

    except VeterinaryMediaError:
        raise
    except Exception:
        raise VeterinaryMediaError("Imagen invalida o danada") from None


def upload_image(data, content_type, kind, uploader=None):
    prepared, extension = prepare_image(data, content_type, kind)

    if uploader is None:
        from app.services import cloudinary_service
        uploader = cloudinary_service.cloudinary.uploader.upload

    folder = f"woffygo/veterinary-public/{kind}"
    identifier = uuid4().hex
    expected = f"{folder}/{identifier}"

    result = uploader(
        prepared,
        folder=folder,
        public_id=identifier,
        overwrite=False,
        resource_type="image",
        type="upload",
    )

    if not isinstance(result, dict):
        raise RuntimeError("Respuesta de almacenamiento invalida")

    if result.get("public_id") != expected:
        raise RuntimeError("Identificador de almacenamiento inesperado")

    url = result.get("secure_url")
    pattern = (
        r"https://res\.cloudinary\.com/[^/?#]+/image/upload/"
        r"(?:v[0-9]+/)?"
        + re.escape(expected)
        + r"\."
        + extension
    )

    if not isinstance(url, str) or re.fullmatch(pattern, url) is None:
        raise RuntimeError("URL comercial no acreditada")

    return url
