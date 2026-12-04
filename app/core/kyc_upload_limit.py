"""Bound the owner identity upload before expensive processing."""

from starlette.formparsers import MultiPartException
from starlette.responses import JSONResponse


OWNER_KYC_PATH = "/owner-verifications/upload/identity"
OWNER_KYC_MAX_BODY = 32 * 1024 * 1024


class OwnerKycUploadLimit:
    def __init__(self, app, max_body_size=OWNER_KYC_MAX_BODY):
        self.app = app
        self.max_body_size = max_body_size

    async def __call__(self, scope, receive, send):
        path = scope.get("path", "")
        root_path = scope.get("root_path", "")

        if root_path and path.startswith(root_path + "/"):
            path = path[len(root_path):]

        if (
            scope["type"] != "http"
            or scope.get("method") != "POST"
            or path.rstrip("/") != OWNER_KYC_PATH
        ):
            await self.app(scope, receive, send)
            return

        async def reject(status_code, detail):
            response = JSONResponse(
                {"detail": detail},
                status_code=status_code,
                headers={"Cache-Control": "no-store"},
            )
            await response(scope, receive, send)

        lengths = [
            value.strip()
            for key, value in scope.get("headers", [])
            if key.lower() == b"content-length"
        ]

        if lengths:
            if (
                len(lengths) != 1
                or not lengths[0].isdigit()
                or len(lengths[0]) > 20
            ):
                await reject(400, "Longitud de solicitud invalida.")
                return

            if int(lengths[0]) > self.max_body_size:
                await reject(
                    413,
                    "La documentacion supera el limite total permitido.",
                )
                return

        received = 0
        exceeded = False

        async def limited_receive():
            nonlocal received, exceeded

            if exceeded:
                raise MultiPartException("Request body too large")

            message = await receive()

            if message["type"] == "http.request":
                received += len(message.get("body", b""))

                if received > self.max_body_size:
                    exceeded = True

                    # Permite al parser cerrar sus archivos
                    # temporales antes de devolver el error.
                    raise MultiPartException("Request body too large")

            return message

        async def guarded_send(message):
            # Descartar la respuesta del parser si la causa
            # del error fue superar el limite total.
            if not exceeded:
                await send(message)

        try:
            await self.app(
                scope,
                limited_receive,
                guarded_send,
            )
        except MultiPartException:
            if not exceeded:
                raise

        if exceeded:
            await reject(
                413,
                "La documentacion supera el limite total permitido.",
            )
