"""Manage logical groups within the existing default WB runtime."""
from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field

from .. import security
from ..services import wb_groups

router = APIRouter(prefix='/api/wb', tags=['wb-groups'])


class GroupIn(BaseModel):
    name: str = Field(min_length=1, max_length=64)


class AssignGroupIn(BaseModel):
    account_uids: list[str] = Field(min_length=1, max_length=200)
    group_id: int | None = Field(default=None, ge=1, strict=True)


@router.get('/groups')
def list_groups(user: dict = Depends(security.current_user)) -> dict:
    return {'groups': wb_groups.list_groups()}


@router.post('/groups')
def create_group(body: GroupIn, user: dict = Depends(security.require_session_admin)) -> dict:
    try:
        result = wb_groups.save_group(body.name)
    except ValueError as exc:
        raise HTTPException(400, detail=str(exc)) from exc
    security.audit(user, 'wb_group_create', str(result['id']), result['name'])
    return result


@router.patch('/groups/{group_id}')
def rename_group(group_id: int, body: GroupIn,
                 user: dict = Depends(security.require_session_admin)) -> dict:
    try:
        result = wb_groups.save_group(body.name, group_id)
    except ValueError as exc:
        raise HTTPException(400, detail=str(exc)) from exc
    security.audit(user, 'wb_group_update', str(group_id), result['name'])
    return result


@router.delete('/groups/{group_id}')
def delete_group(group_id: int, user: dict = Depends(security.require_session_admin)) -> dict:
    try:
        wb_groups.delete_group(group_id)
    except ValueError as exc:
        raise HTTPException(409, detail=str(exc)) from exc
    security.audit(user, 'wb_group_delete', str(group_id))
    return {'ok': True}


@router.put('/accounts/group')
def assign_group(body: AssignGroupIn,
                 user: dict = Depends(security.require_session_admin)) -> dict:
    try:
        wb_groups.assign(body.account_uids, body.group_id)
    except wb_groups.WBGroupError as exc:
        raise HTTPException(exc.status, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(400, detail=str(exc)) from exc
    security.audit(user, 'wb_group_assign', str(body.group_id or 'ungrouped'),
                   '账号数=' + str(len(set(body.account_uids))))
    return {'ok': True}
