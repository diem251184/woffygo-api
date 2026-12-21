from contextlib import asynccontextmanager
from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from app.routers import (
    admin,
    app_info,
    auth,
    bookings,
    messages,
    payments,
    pets,
    reviews,
    safety_reports,
    users,
    walker_verifications,
    walkers,
)
from app.routers import profile_reviews_admin, profile_reviews_user


@asynccontextmanager
async def lifespan(app: FastAPI):
    from app.core.access_log_privacy import install_reset_access_log_filter
    install_reset_access_log_filter()

    yield


app = FastAPI(
    title="Woofy Go API",
    version="0.2.0",
    description="Backend de Woffy Go - Modelo unificado Booking",
    lifespan=lifespan,
)

# CORS seguro compatible con clientes móviles Expo y web
from app.core.kyc_upload_limit import OwnerKycUploadLimit

# Limite exclusivo de carga documental del propietario.
app.add_middleware(OwnerKycUploadLimit)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=False,
    allow_methods=["*"],
    allow_headers=["*"],
)

app.include_router(auth.router)
app.include_router(users.router)
app.include_router(pets.router)
from app.routers import pet_health_reminders
app.include_router(pet_health_reminders.router)
app.include_router(walkers.router)
app.include_router(bookings.router)
app.include_router(messages.router)
app.include_router(payments.router)
app.include_router(admin.router)
app.include_router(reviews.router)
app.include_router(safety_reports.router)
app.include_router(app_info.router)
app.include_router(walker_verifications.router)
from app.routers import owner_verifications
app.include_router(owner_verifications.router)
from app.routers import owner_verifications_admin
app.include_router(owner_verifications_admin.router)
app.include_router(profile_reviews_user.router)
app.include_router(profile_reviews_admin.router)

from app.routers import georef
app.include_router(georef.router)
from app.routers import transport_veterinary
app.include_router(transport_veterinary.router)
from app.routers import veterinary_partners
app.include_router(veterinary_partners.router)
from app.routers import veterinary_portal
app.include_router(veterinary_portal.router)
from app.routers import veterinary_accounts
app.include_router(veterinary_accounts.router)


@app.get("/health", tags=["health"])
@app.head("/health", include_in_schema=False)
def health() -> dict:
    return {"status": "ok", "service": "woffygo-api", "version": "0.2.0"}