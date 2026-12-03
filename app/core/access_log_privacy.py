"""Proteccion de credenciales en logs de acceso."""

import logging
from urllib.parse import unquote


class ResetAccessPrivacyFilter(logging.Filter):
    def filter(self, record):
        try:
            rendered = unquote(record.getMessage()).lower()

            if "/auth/reset-redirect" not in rendered:
                return True

            if record.name == "uvicorn.access":
                args = record.args

                if (
                    not isinstance(args, tuple)
                    or len(args) != 5
                    or record.msg != '%s - "%s %s HTTP/%s" %d'
                ):
                    return False

                client, method, path, version, status = args

                if "/auth/reset-redirect" not in unquote(
                    str(path)
                ).lower():
                    return False

                record.args = (
                    client,
                    method,
                    "/auth/reset-redirect?[REDACTED]",
                    version,
                    status,
                )

                return True

            # Gunicorn utiliza formatos configurables.
            # No conservar la URL ni los parametros originales.
            record.msg = (
                "Acceso a recuperacion: parametros omitidos"
            )
            record.args = ()

            return True

        except Exception:
            # Ante un registro no interpretable, no exponerlo.
            return False


def install_reset_access_log_filter():
    for name in ("uvicorn.access", "gunicorn.access"):
        logger = logging.getLogger(name)

        if not any(
            isinstance(item, ResetAccessPrivacyFilter)
            for item in logger.filters
        ):
            logger.addFilter(ResetAccessPrivacyFilter())
