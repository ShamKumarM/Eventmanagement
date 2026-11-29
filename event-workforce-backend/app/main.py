from fastapi import FastAPI
from fastapi.exceptions import RequestValidationError

from app.core.errors import request_validation_exception_handler
from app.auth.router import router as auth_router
from app.jobs.router import router as jobs_router
from app.profile.router import router as profile_router
from app.applications.router import router as applications_router
from app.employer_verification.router import router as employer_verification_router
from app.admin.router import router as admin_router
from app.recommendations.router import router as recommendations_router
app.include_router(socialism_router)
app.include_router(socialism_legacy_router)
app.include_router(notifications_router)
