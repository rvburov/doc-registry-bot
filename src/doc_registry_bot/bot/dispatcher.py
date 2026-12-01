"""Обработка одного входящего сообщения: от защиты от повторов до готовых ответов.

Все изменения и отметка «сообщение обработано» — одна транзакция: повторная доставка или
дочитывание истории не выполнит сообщение второй раз. Ответы уходят после коммита.
"""

import logging
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from datetime import datetime

from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from doc_registry_bot.bot import commands, copies, documents, file_edits, pending, registration
from doc_registry_bot.bot.context import BotConfig, Ctx, Task, now_utc, server_time
from doc_registry_bot.bot.people import Role, person_of, remember, role_of
from doc_registry_bot.bot.registration import refused, refused_headed
from doc_registry_bot.bot.types import Incoming, Messenger, MessengerError, Reply
from doc_registry_bot.db.models import Member, Pending, ProcessedMessage
from doc_registry_bot.registry import markup, message, text
from doc_registry_bot.registry.names import is_full_name

log = logging.getLogger(__name__)

FAILED = "Не удалось обработать сообщение"
WITHOUT_INSTRUCTION = "без инструкции"
# ФИО для первой проверки текста: карточку из мессенджера незачем читать, пока сообщение
# с ошибками. Настоящее ФИО подставляется перед регистрацией.
_ANY_FULL_NAME = "Проверка Полного Имени"


@dataclass(frozen=True)
class Handled:
    """Итог сообщения: ответы и дела после коммита (их запускает служба)."""

    replies: list[Reply] = field(default_factory=list)
    tasks: list[Task] = field(default_factory=list)


class Dispatcher:
    def __init__(
        self,
        sessions: async_sessionmaker[AsyncSession],
        config: BotConfig,
        messenger: Messenger,
        clock: Callable[[], datetime] = now_utc,
    ) -> None:
        self._sessions = sessions
        self._config = config
        self._messenger = messenger
        self.clock = clock

    def _ctx(self, session: AsyncSession, sender_id: int, now: datetime) -> Ctx:
        return Ctx(
            session,
            self._config,
            self._messenger,
            sender_id,
            now,
            sessions=self._sessions,
            clock=self.clock,
        )

    async def handle(self, incoming: Incoming, now: datetime) -> Handled:
        """Обработать сообщение; пустой итог — оно уже было обработано раньше."""
        try:
            async with self._sessions() as session, session.begin():
                fresh = await session.scalar(
                    pg_insert(ProcessedMessage)
                    .values(
                        message_id=incoming.message_id,
                        sender_id=incoming.sender_id,
                        processed_at=now,
                    )
                    .on_conflict_do_nothing()
                    .returning(ProcessedMessage.message_id)
                )
                if fresh is None:
                    return Handled()
                ctx = self._ctx(session, incoming.sender_id, now)
                if incoming.ctime is not None:
                    ctx.sent_at = server_time(incoming.ctime)
                await route(ctx, incoming)
                return Handled(ctx.replies, ctx.tasks)
        except Exception:
            log.exception("Сообщение %s не обработано", incoming.message_id)
            await self._mark_failed(incoming, now)
            return Handled([Reply(incoming.sender_id, FAILED)])

    async def handle_stale(
        self, sender_id: int, message_ids: list[int], now: datetime
    ) -> list[Reply]:
        """Сообщения старше окна дочитывания: не выполняются, человек получает просьбу
        отправить их заново. Отмечаются обработанными, чтобы просьба не повторялась."""
        async with self._sessions() as session, session.begin():
            fresh = 0
            for message_id in message_ids:
                inserted = await session.scalar(
                    pg_insert(ProcessedMessage)
                    .values(message_id=message_id, sender_id=sender_id, processed_at=now)
                    .on_conflict_do_nothing()
                    .returning(ProcessedMessage.message_id)
                )
                fresh += inserted is not None
            if not fresh:
                return []
            ctx = self._ctx(session, sender_id, now)
            role = await role_of(ctx, sender_id)
            if not role.can_register:
                return []
            if fresh == 1:
                note = "Сообщение пришло, пока бот не работал. Отправьте его заново."
            else:
                note = f"Сообщения ({fresh}) пришли, пока бот не работал. Отправьте их заново."
            return [Reply(sender_id, markup.bold(note))]

    async def _mark_failed(self, incoming: Incoming, now: datetime) -> None:
        """Упавшее сообщение тоже помечается обработанным: иначе дочитывание истории повторяло
        бы его при каждом запуске."""
        try:
            async with self._sessions() as session, session.begin():
                await session.execute(
                    pg_insert(ProcessedMessage)
                    .values(
                        message_id=incoming.message_id,
                        sender_id=incoming.sender_id,
                        processed_at=now,
                    )
                    .on_conflict_do_nothing()
                )
        except Exception:
            log.exception("Не удалось отметить сообщение %s", incoming.message_id)


async def route(ctx: Ctx, incoming: Incoming) -> None:
    role = await role_of(ctx, ctx.sender_id)
    member = await ctx.session.get(Member, ctx.sender_id)
    # ФИО для журнала действий; для регистрации его все равно уточняет карточка мессенджера.
    ctx.sender_fio = member.fio if member else ""
    if not role.can_register:
        ctx.reply(markup.problems(commands.DENIED))
        return
    plain = text.plain(incoming.text).strip()
    answer = text.confirmation(incoming.text)
    command = commands.parse(plain)
    values = text.lines(incoming.text)
    action = text.value(values, message.ACTION_KEY)
    known = documents.known_action(action)

    found = await pending.current(ctx)
    if isinstance(found, Pending):
        other = command is not None or bool(incoming.file_ids)
        if await _answer_pending(ctx, role, found, plain, answer, other=other):
            return
        # Пока ждем ответа, доступны только справка и просмотр.
        if command is not None and command.word in commands.ALWAYS:
            await commands.run(ctx, command, role, incoming.file_ids, incoming.message_id)
        elif command is None and known == documents.VIEW and not incoming.file_ids:
            await documents.run(ctx, known, values)
        else:
            commands.pending_refusal(ctx, found.kind, found.payload)
        return
    # «Да» или «Нет» без ожидания: может быть ответом владельца на еженедельное напоминание.
    if (
        answer is not None
        and role.owner
        and (found is None or found == pending.EXPIRED)
        and await copies.answer_reminder(ctx, answer)
    ):
        return
    if answer is not None:
        if found == pending.EXPIRED:
            refused(ctx, "Подтверждение: срок истек. Отправьте запрос заново")
        else:
            refused(ctx, "Подтверждение: нет операции, ожидающей ответа. Отправьте запрос заново")
        return
    if command is not None:
        await commands.run(ctx, command, role, incoming.file_ids, incoming.message_id)
        return
    if incoming.file_ids:
        await _file(ctx, incoming, role, action, plain)
        return
    if action and not text.same_name(action, message.REGISTER_WORD) and known is None:
        refused(ctx, f"Действие: неизвестное действие (Можно: {documents.CHOICES})")
        return
    if known is not None:
        # ФИО в запросе относится к записи. Исполнитель для истории — из своей карточки.
        if (
            known == documents.EDIT
            and role.is_admin
            and any(
                text.same_name(field, key) for field, _ in values for key in documents.ADMIN_FIELDS
            )
            and await _sender_fio(ctx) is None
        ):
            return
        await documents.run(ctx, known, values, allow_fio=role.is_admin)
        return
    await _register_text(ctx, incoming.text, role)


async def _answer_pending(
    ctx: Ctx, role: Role, found: Pending, plain: str, answer: bool | None, *, other: bool
) -> bool:
    """Ответ на ожидание. False — сообщение ответом не является."""
    kind, payload = found.kind, dict(found.payload)
    if kind in (copies.BACKUP_KIND, copies.REPLACE_KIND) and not role.owner:
        if answer is None:
            return False
        await pending.take(ctx, found)
        refused(ctx, commands.NO_RIGHTS)
        return True
    if kind == copies.BACKUP_KIND:
        return await copies.answer_backup(ctx, found, plain, answer, other=other)
    if kind == copies.REPLACE_KIND:
        if answer is None:
            return False
        await copies.answer_replace(ctx, found, answer)
        return True
    if kind in commands.PEOPLE_COMMANDS:
        without = kind == commands.GRANT and text.fold(plain) == WITHOUT_INSTRUCTION
        if answer is None and not without:
            return False
        await pending.take(ctx, found)
        if answer is not False and not commands.allowed(kind, role):
            refused(ctx, commands.NO_RIGHTS)
            return True
        reply = "нет" if answer is False else "без инструкции" if without else "да"
        await commands.confirm(ctx, kind, payload, reply)
        return True
    if kind == file_edits.KIND:
        if answer is None or other:
            return False
        await pending.take(ctx, found)
        if answer is False:
            ctx.reply(markup.bold("Операция отменена"))
            return True
        if not role.is_admin:
            refused(ctx, commands.NO_RIGHTS)
            return True
        if await _sender_fio(ctx, file_operation="Изменено") is not None:
            await file_edits.confirm(ctx, payload)
        return True
    if answer is None:
        return False
    await pending.take(ctx, found)
    if answer is False:
        ctx.reply(markup.bold("Операция отменена"))
        return True
    if kind in ("register", "batch", "file"):
        if kind == "file" and payload.get("requires_admin"):
            refused(
                ctx,
                "Правила регистрации из книги изменились. ФИО и подразделение теперь берутся "
                "из карточки отправителя. Отправьте файл заново",
            )
            return True
        if payload.get("requires_admin") and not role.is_admin:
            refused(
                ctx,
                "Нет прав: регистрация за другого человека доступна только администратору. "
                "Отправьте запрос заново",
            )
            return True
        await registration.confirm(ctx, kind, payload)
    elif kind in ("delete", "edit", "delete_many"):
        if (
            kind == "edit"
            and any(key in payload.get("changes", {}) for key in documents.ADMIN_FIELDS)
            and not role.is_admin
        ):
            refused(
                ctx,
                "Нет прав: менять ФИО, подразделение и актуальность может только администратор. "
                "Отправьте запрос заново",
            )
            return True
        await documents.confirm(ctx, kind, payload)
    return True


async def _sender_fio(ctx: Ctx, *, file_operation: str = "") -> str | None:
    """ФИО отправителя из карточки мессенджера; None — ответ уже дан."""
    try:
        card = await ctx.messenger.user_card(ctx.sender_id)
    except MessengerError:
        heading = f"Файл отклонен. {file_operation}: 0.\n" if file_operation else ""
        refused(
            ctx, heading + "Мессенджер: не удалось получить вашу карточку. Повторите запрос позже"
        )
        return None
    fio = text.collapse(card.fio) if card else ""
    if card is None or not is_full_name(fio):
        refused(
            ctx,
            (f"Файл отклонен. {file_operation}: 0.\n" if file_operation else "")
            + "ФИО: в вашей карточке мессенджера нет полного ФИО. Заполните фамилию, имя и "
            "отчество и отправьте запрос заново",
        )
        return None
    await remember(ctx, person_of(card))
    ctx.sender_fio = fio
    ctx.sender_division = text.collapse(card.division)
    return fio


async def _register_text(ctx: Ctx, body: str, role: Role) -> None:
    values = text.lines(body)
    # ФИО записи может отличаться от отправителя только у администратора. Сам отправитель
    # остается в ctx: его карточка и ID нужны для журнала действий и registrant_id.
    provided_fio = text.value(values, message.FIO_KEY) if role.is_admin else ""
    if "," in text.value(values, message.NUMBER_KEY):
        fio = await _sender_fio(ctx)
        if fio is None:
            return
        batch = message.read_batch(body, ctx.orgs, provided_fio or fio)
        division = await registration.division_of(ctx, provided_fio or fio, values, role.is_admin)
        if division is None:
            return
        batch = replace(
            batch,
            items=[
                replace(
                    item, request=replace(item.request, division=division) if item.request else None
                )
                for item in batch.items
            ],
        )
        await registration.register_batch(ctx, batch)
        return
    request, problems = message.read(body, ctx.orgs, sender_fio=provided_fio or _ANY_FULL_NAME)
    if request is None:
        refused(ctx, "\n".join(problems))
        return
    fio = await _sender_fio(ctx)
    if fio is None:
        return
    request, problems = message.read(body, ctx.orgs, provided_fio or fio)
    if request is None:
        refused(ctx, "\n".join(problems))
        return
    division = await registration.division_of(ctx, request.fio, values, role.is_admin)
    if division is None:
        return
    await registration.register(ctx, replace(request, division=division))


async def _file(ctx: Ctx, incoming: Incoming, role: Role, action: str, plain: str) -> None:
    changing = text.same_name(action, documents.EDIT)
    if changing and not role.is_admin:
        refused(ctx, commands.NO_RIGHTS)
        return
    if (action and not changing and not text.same_name(action, message.REGISTER_WORD)) or (
        not action and plain
    ):
        refused(
            ctx,
            "Файл: укажите Действие: Регистрация или Действие: Изменение. "
            "Книга без подписи используется для регистрации",
        )
        return
    if len(incoming.file_ids) > 1:
        refused(ctx, "Файл: отправьте одну книгу в сообщении")
        return
    fio = await _sender_fio(ctx, file_operation="Изменено" if changing else "Зарегистрировано")
    if fio is None:
        return
    try:
        attachment = await ctx.messenger.download(incoming.message_id, incoming.file_ids[0])
    except MessengerError:
        refused_headed(ctx, "Файл не получен. Отправьте книгу заново")
        return
    handler = file_edits.request if changing else registration.register_file
    await handler(ctx, attachment.data, attachment.name or "Вложение.xlsx")
