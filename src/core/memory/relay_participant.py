"""原发言者在自己的私聊中只能核对获准转述的单句和送达状态。"""

from datetime import datetime
import re
import sqlite3

from .relay_identity import CONFIRMED, RECOGNIZED, REGISTERED
from .tokenize import bigrams

from src.core.platform_io.types import ConversationContext

# 询问送达时不一定复述原话，例如「我托他带的话，你收到了吗」。
_DELIVERY = re.compile(
    r'传话|带话|转告|转述|捎话|传下去|传(?:给|到|了|过|没传)|'
    r'[带捎](?:到|给你|的?[那这]?[句个]?(?:话|口信))|'
    r'(?:有没有|是否|帮我|托.{1,12}|让.{1,12})[传捎]|(?:话|消息|口信).{0,8}收到'
)


def recall_own_relays(
    db: sqlite3.Connection, context: ConversationContext, query: str, now: int, watermark: int,
) -> str:
    """在原发言者的 QQ 私聊按事件核权，返回最相关的一条转述或空串。

    只认当前私聊对端和已登记人物。事件、授权及身份依据都必须在本轮水位内，
    双方仍在授权指向的共同群。删除确认后，沿用旧称呼的事件也要重新核验。
    本函数只读，不把原会话、私下备注或回复正文带入当前会话。
    """
    identity = context.identity
    if (context.stream.platform != 'qq' or context.stream.kind != 'direct'
            or identity is None or identity.platform != 'qq'
            or identity.external_id != context.stream.external_id):
        return ''

    # 姓名只用于已有确认的溯源，不能用来选择查询者。先限定事件主体，
    # 再按主键核对原文和授权，避免为每次私聊扫描所有人的消息。
    rows = db.execute(
        """SELECT m.created_at, owner.display_name, e.relay_line, reply.id IS NOT NULL
           FROM relay_events e
           CROSS JOIN messages m ON m.id=e.message_id AND m.stream_id=e.source_stream
                AND m.sender_person_id=e.relayer_id AND m.role='user'
           JOIN messages grant_msg ON grant_msg.id=e.approval_id AND grant_msg.role='user'
                AND grant_msg.stream_id=e.source_stream AND grant_msg.sender_person_id=e.relayer_id
           JOIN streams source ON source.id=e.source_stream AND source.kind='direct' AND source.platform='qq'
           JOIN identities owner ON owner.platform='qq' AND owner.external_id=source.external_id
                AND owner.person_id=e.relayer_id
           JOIN persons p ON p.id=e.relayer_id AND p.kind='owner'
           JOIN streams target ON target.id=e.target_group AND target.platform='qq' AND target.kind='group'
           JOIN group_memberships a ON a.stream_id=e.target_group AND a.person_id=e.subject_id
           JOIN group_memberships b ON b.stream_id=e.target_group AND b.person_id=e.relayer_id
           LEFT JOIN messages reply ON reply.id=e.reply_id AND reply.stream_id=e.source_stream
                AND reply.role='assistant' AND reply.id<=:bound AND reply.created_at<=:now
           WHERE e.subject_id=:person AND e.relay_line<>'' AND m.created_at<=:now
             AND e.message_id<=:bound AND e.approval_id<=:bound AND grant_msg.created_at<=:now
             AND EXISTS (
                 SELECT 1 FROM streams dm JOIN identities i
                   ON i.platform=dm.platform AND i.external_id=dm.external_id
                 WHERE dm.id=:stream AND dm.kind='direct' AND dm.platform='qq'
                   AND dm.external_id=:account AND i.person_id=:person)
             AND (e.evidence=:registered OR EXISTS (
                 SELECT 1 FROM relay_confirmations c
                 JOIN relay_events proof USING(message_id,subject_id)
                 JOIN messages h ON h.id=c.confirmation_id AND h.stream_id=e.source_stream
                      AND h.role='user' AND h.sender_person_id=e.relayer_id
                 WHERE c.subject_id=e.subject_id AND c.group_stream=e.target_group
                   AND proof.source_stream=e.source_stream AND proof.relayer_id=e.relayer_id
                   AND c.confirmation_id<=:bound AND h.created_at<=:now
                   AND ((e.evidence=:confirmed AND c.message_id=e.message_id)
                        OR (e.evidence=:recognized AND c.confirmation_id<e.message_id
                            AND (proof.source_name=e.source_name OR
                                 (length(e.source_name)>=2 AND
                                  substr(proof.source_name,1,length(e.source_name))=e.source_name))))))
           ORDER BY e.message_id DESC LIMIT 48""",
        dict(person=context.person.id, stream=context.stream.id, account=identity.external_id,
             now=now, bound=watermark, registered=REGISTERED, confirmed=CONFIRMED, recognized=RECOGNIZED),
    )
    question = query[:512]
    delivery = _DELIVERY.search(question)
    terms = set(bigrams(question))
    words = set(re.findall(r'[a-z0-9]{3,}', question.casefold()))
    best_score = -1
    result = ''
    for at, relayer, line, replied in rows:
        # 只提到转述人、寒暄或自报姓名都不足以调出事件。多次传话同分时取最近一条。
        overlap = len(terms.intersection(bigrams(line)))
        overlap += len(words.intersection(re.findall(r'[a-z0-9]{3,}', line.casefold())))
        if not delivery and not overlap:
            continue
        score = overlap + 2 * int(bool(relayer) and relayer in question)
        if score <= best_score:
            continue
        best_score = score
        date = datetime.fromtimestamp(at / 1000).strftime('%Y-%m-%d')
        sender = relayer if relayer and not relayer.isdecimal() else '转述人'
        status = '你已回应过这次传话。' if replied else ''
        result = (
            f'当前私聊对象是这次传话的原发言者。{date} {sender}已把对方托带的话传给你，'
            f'你已收到。{status}获准转达的原话：「{line}」'
        )
    return result
