"""共同群历史仅随发起查询的私聊入站传递，不写入正文、转述事件或新的人物事实。"""

from typing import Literal, Tuple

from pydantic import BaseModel, ConfigDict, Field


class GroupLine(BaseModel):
    """一条群内公开消息，发言身份由协议端账号判断，不能从昵称推断。"""

    model_config = ConfigDict(extra='forbid', frozen=True)

    at: int = Field(gt=0)
    speaker: Literal['bot', 'reader', 'member']
    name: str = Field(max_length=48)
    text: str = Field(min_length=1, max_length=300)


class SharedGroupHistory(BaseModel):
    """仅包含一个核验过的群的短摘录。空摘录表示本次查询无法确定可用记录。"""

    model_config = ConfigDict(extra='forbid', frozen=True)

    reader: str = Field(pattern=r'^[0-9]+$')
    group: str = Field(default='', pattern=r'^[0-9]*$')
    name: str = Field(default='', max_length=60)
    joined_at: int = Field(default=0, ge=0)
    lines: Tuple[GroupLine, ...] = Field(default=(), max_length=10)
