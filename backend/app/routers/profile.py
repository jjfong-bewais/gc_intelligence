"""Perfil de intereses del usuario de la sesión. Ningún endpoint recibe un id de usuario."""
from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel

from ..config import settings
from ..db import get_conn
from ..permissions import Perm, require
from ..security import current_user
from ..services import interests as svc


def _enabled(user=Depends(current_user)) -> None:  # primero la sesión (401), después el interruptor (404)
    if not settings.interest_profile_enabled:
        raise HTTPException(404, "Función no disponible")


router = APIRouter(prefix="/profile/interests", tags=["profile"], dependencies=[Depends(_enabled)])
user_dep = require(Perm.SEARCH)


class Term(BaseModel):
    term: str


def _out(conn, user) -> dict:
    return {"items": svc.list_terms(conn, user["id"])}


@router.get("")
def get_terms(user=Depends(user_dep), conn=Depends(get_conn)):
    return _out(conn, user)


@router.post("")
def add_term(body: Term, user=Depends(user_dep), conn=Depends(get_conn)):
    try:
        svc.add_manual(conn, user["id"], body.term)
    except ValueError as e:
        raise HTTPException(400, str(e))
    return _out(conn, user)


def _change(conn, user, ok: bool) -> dict:
    if not ok:
        raise HTTPException(404, "Ese término no está en tu perfil")
    return _out(conn, user)


@router.post("/exclude")
def exclude_term(body: Term, user=Depends(user_dep), conn=Depends(get_conn)):
    return _change(conn, user, svc.set_status(conn, user["id"], body.term, "excluded"))


@router.post("/restore")
def restore_term(body: Term, user=Depends(user_dep), conn=Depends(get_conn)):
    return _change(conn, user, svc.set_status(conn, user["id"], body.term, "active"))


@router.post("/delete")
def delete_term(body: Term, user=Depends(user_dep), conn=Depends(get_conn)):
    """Solo borra términos propios; los automáticos se excluyen (si se borraran, volverían)."""
    return _change(conn, user, svc.delete_manual(conn, user["id"], body.term))
