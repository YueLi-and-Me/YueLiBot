"""仅接收明确的群管理意图，拒绝任意协议参数及外部文件地址。"""

from pydantic import BaseModel, ConfigDict, Field
from typing import Annotated, Literal, Union

Identifier = Annotated[str, Field(pattern='^[1-9][0-9]{0,15}$')]
Revision = Annotated[str, Field(pattern='^[a-f0-9]{64}$')]
Picture = Annotated[str, Field(min_length=4, max_length=699052)]


class Operation(BaseModel):
    model_config = ConfigDict(strict=True, extra='forbid')
    version: str = Field(pattern='^[a-f0-9]{32}$')


class Inspect(Operation):
    section: Literal['messages', 'essence', 'notices', 'settings', 'permissions']
    user: Identifier | None = None
    anchor: int = Field(default=0, ge=-2147483648, le=2147483647)


class Name(Operation):
    op: Literal['name', 'remark']
    value: str = Field(max_length=100)


class Portrait(Operation):
    op: Literal['portrait']
    image: Picture


class MemberText(Operation):
    op: Literal['card', 'title']
    user: Identifier
    value: str = Field(max_length=60)


class Admin(Operation):
    op: Literal['promote', 'demote']
    user: Identifier
    confirm: Identifier


class Permissions(Operation):
    op: Literal['permissions']
    user: Identifier
    revision: Revision
    confirm: Identifier
    recall: bool | None = None
    kick: bool | None = None
    daily: int | None = None


class Receive(Operation):
    op: Literal['receive']
    user: Identifier
    revision: Revision
    enable: bool
    confirm: Identifier


class Settings(Operation):
    revision: Revision
    confirm: Identifier


class Join(Settings):
    op: Literal['join']
    mode: int = Field(ge=1, le=5)
    question: str = Field(default='', max_length=120)
    answer: str = Field(default='', max_length=120)


class Invitation(Settings):
    op: Literal['invite']
    policy: Literal['disabled', 'require_approval', 'no_approval', 'no_approval_under_100']


class Switch(Settings):
    op: Literal['history', 'album', 'temporary', 'create', 'keyword', 'code', 'robot', 'examine']
    enable: bool


class Publish(Operation):
    op: Literal['publish']
    content: str = Field(min_length=1, max_length=3000)
    image: Picture | None = None
    pinned: bool
    popup: bool
    newcomers: bool
    confirm_read: bool
    edit_card: bool


class RemoveNotice(Operation):
    op: Literal['remove_notice']
    notice_id: str = Field(min_length=1, max_length=256)
    revision: Revision
    confirm: Identifier


class Message(Operation):
    op: Literal['feature', 'unfeature', 'recall']
    message_id: int = Field(ge=-2147483648, le=2147483647)
    revision: Revision


GroupEdit = Union[Name, Portrait, MemberText, Admin, Permissions, Receive, Join, Invitation,
                  Switch, Publish, RemoveNotice, Message]
