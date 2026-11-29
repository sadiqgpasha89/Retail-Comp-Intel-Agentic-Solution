"""FastAPI dependency injection — replaces unsafe global app_state singleton pattern."""

from typing import TYPE_CHECKING

from fastapi import Request

if TYPE_CHECKING:
    from retail_intel.api.main import ApplicationState


def get_app_state(request: Request) -> "ApplicationState":
    """
    Returns the ApplicationState of the caller's tenant. Only ``auth.authenticate`` sets it,
    so a request that was not authenticated cannot reach any tenant data.
    """
    return request.state.app_state
