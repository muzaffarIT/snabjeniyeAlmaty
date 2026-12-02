import asyncio
import html
import io
import re
from datetime import datetime

from aiogram import Bot, Dispatcher, F
from aiogram.exceptions import TelegramBadRequest
from aiogram.filters import Command
from aiogram.fsm.context import FSMContext
from aiogram.types import (
    BotCommand,
    BotCommandScopeAllPrivateChats,
    BotCommandScopeChat,
    BufferedInputFile,
    CallbackQuery,
    ForceReply,
    Message,
    ReplyKeyboardRemove,
)

from config import BOT_TOKEN, SUPERADMIN_IDS, DEFAULT_ADMINS, GROUP_ID, BRANCHES, CATEGORIES, URGENCY
from guides import ADMIN_GUIDE, STAFF_GUIDE, SUPERADMIN_GUIDE
from database import (
    add_admin,
    add_done_prompt,
    add_request,
    close_request,
    get_all_requests,
    get_done_prompt,
    get_request,
    get_request_author,
    get_requests_by_branch,
    get_requests_by_category,
    get_requests_by_status,
    get_user_branch,
    list_admins,
    remove_admin,
    seed_admins,
    set_user_branch,
    take_request,
)
from keyboards import (
    admin_menu,
    branches_kb,
    categories_kb,
    confirm_kb,
    filter_branches_kb,
    filter_categories_kb,
    izzat_menu,
    skip_media_kb,
    status_kb,
    urgency_kb,
)
from states import RequestFSM

bot = Bot(BOT_TOKEN)
dp = Dispatcher()

DESCRIPTION_MAX_LEN = 3500
LIST_PREVIEW_LEN = 80


# Админы из базы: {user_id: имя}. Меняются командами /addadmin и /deladmin,
# поэтому проверка прав всегда через is_admin(), а не через список из config.
_admins: dict[int, str] = {}


def reload_admins() -> None:
    _admins.clear()
    _admins.update(dict(list_admins()))


def is_superadmin(user_id: int) -> bool:
    return user_id in SUPERADMIN_IDS


def is_admin(user_id: int) -> bool:
    return is_superadmin(user_id) or user_id in _admins


def main_menu_for(user_id: int):
    return izzat_menu() if is_admin(user_id) else admin_menu()


def status_emoji(status: str) -> str:
    return {
        "Новая": "🟡",
        "В обработке": "🔄",
        "Решено": "🟢",
    }.get(status, "⚪️")


def hashtag(name: str) -> str:
    """'БЦ Республика (КРГ)' → '#БЦ_Республика_КРГ' (скобки и дефисы обрывают хэштег в Telegram)."""
    return "#" + re.sub(r"\W+", "_", name).strip("_")


def actor_name(user) -> str:
    name = user.full_name or "—"
    return f"{name} (@{user.username})" if user.username else name


def card_text(req_id: int, branch_id: int, category_id: int, urgency: str, description: str) -> str:
    """Карточка заявки в группе, без строк статуса."""
    category = CATEGORIES.get(category_id, "—")
    urgency_tag = "#Срочно" if urgency == "urgent" else "#Планово"
    return (
        f"🆕 <b>ЗАЯВКА №{req_id}</b>\n\n"
        f"📍 <b>Филиал:</b> {BRANCHES.get(branch_id, '—')}\n"
        f"📦 <b>Категория:</b> {category}\n"
        f"⏱ <b>Срочность:</b> {URGENCY.get(urgency, '—')}\n\n"
        f"📝 <b>Описание:</b>\n{html.escape(description)}\n\n"
        f"{hashtag(BRANCHES.get(branch_id, ''))} #{category.split()[0]} {urgency_tag}"
    )


def status_lines(status: str, actor: str) -> str:
    return (
        f"\n\n<b>Статус:</b> {status_emoji(status)} {status}\n"
        f"<b>Кто:</b> {html.escape(actor)}"
    )


def message_link(chat_id: int, message_id: int) -> str | None:
    """Ссылка на сообщение в супергруппе (в обычной группе ссылок нет)."""
    s = str(chat_id)
    return f"https://t.me/c/{s[4:]}/{message_id}" if s.startswith("-100") else None


async def edit_card(chat_id: int, message_id: int, has_caption: bool, text: str, markup) -> None:
    try:
        if has_caption:
            await bot.edit_message_caption(chat_id=chat_id, message_id=message_id, caption=text,
                                           parse_mode="HTML", reply_markup=markup)
        else:
            await bot.edit_message_text(text, chat_id=chat_id, message_id=message_id,
                                        parse_mode="HTML", reply_markup=markup)
    except TelegramBadRequest as e:
        # повторное нажатие («message is not modified») или слишком длинная подпись — статус в базе уже сохранён
        print(f"card {message_id}: не обновлена — {e}")


def human_age(created_at: str) -> str:
    """'2 ч назад', 'вчера', '3 дн назад'."""
    try:
        dt = datetime.fromisoformat(created_at)
    except (TypeError, ValueError):
        return ""
    delta = datetime.now() - dt
    seconds = int(delta.total_seconds())
    if seconds < 60:
        return "только что"
    if seconds < 3600:
        return f"{seconds // 60} мин назад"
    if seconds < 86400:
        return f"{seconds // 3600} ч назад"
    days = seconds // 86400
    if days == 1:
        return "вчера"
    return f"{days} дн назад"


# ================== ГРУППА: ТОЛЬКО СТАТУСЫ ЗАЯВОК ==================
# Заявки, меню и команды — только в личном чате с ботом. В группе работают кнопки
# статуса под карточками и фото выполненной работы ответом на сообщение бота
# (done_prompt ниже). На команды и кнопки меню бот отвечает подсказкой и убирает
# застрявшую клавиатуру меню; обычную переписку в группе не трогает.
# Эти обработчики стоят первыми, чтобы групповые сообщения не дошли до остальных.

MENU_TEXTS = {
    button.text
    for keyboard in (admin_menu(), izzat_menu())
    for row in keyboard.keyboard
    for button in row
} | {"ℹ️ Помощь"}  # старая кнопка — у кого-то ещё осталась клавиатура с ней


async def group_message(message: Message) -> bool:
    if message.chat.type == "private":
        return False
    return not await reply_to_done_prompt(message)


@dp.message(group_message)
async def in_group(message: Message):
    text = (message.text or "").strip()
    me = await bot.me()
    if text.startswith("/"):
        command = text.split()[0]
        if "@" in command and command.split("@", 1)[1].lower() != (me.username or "").lower():
            return  # команда другому боту
    elif text not in MENU_TEXTS:
        return
    await message.reply(
        "🤖 В группе команды не работают.\n"
        f"Заявки и меню — только в личном чате с ботом: @{me.username}",
        reply_markup=ReplyKeyboardRemove(),
    )


@dp.callback_query(F.message.chat.type != "private", ~F.data.startswith(("work_", "done_")))
async def in_group_callback(call: CallbackQuery):
    await call.answer("Это действие — только в личном чате с ботом", show_alert=True)


# ================== /START ==================

@dp.message(Command("start"))
async def cmd_start(message: Message, state: FSMContext):
    await state.clear()

    if is_admin(message.from_user.id):
        await message.answer(
            "👋 <b>Добро пожаловать в систему снабжения!</b>\n\n"
            f"Вы вошли как <b>{'суперадмин' if is_superadmin(message.from_user.id) else 'ответственный за снабжение'}</b>.\n"
            "Здесь вы видите все заявки филиалов, можете брать их в работу "
            "и закрывать.\n\n"
            "📖 Как работать с заявками — кнопка «📖 Инструкция».\n"
            "Выберите действие в меню ниже ⬇️",
            reply_markup=izzat_menu(),
            parse_mode="HTML",
        )
        return

    branch_id = get_user_branch(message.from_user.id)

    if branch_id is None:
        await message.answer(
            "👋 <b>Здравствуйте!</b>\n\n"
            "Это бот для подачи заявок снабжения по филиалам Алматы.\n\n"
            "Для начала выберите свой филиал — он сохранится, "
            "и в дальнейшем все ваши заявки будут автоматически "
            "привязываться к нему.\n\n"
            "📖 Как пользоваться ботом — команда /help.",
            reply_markup=branches_kb(),
            parse_mode="HTML",
        )
        return

    await message.answer(
        f"📋 <b>Главное меню</b>\n\n"
        f"📍 Ваш филиал: <b>{BRANCHES[branch_id]}</b>\n\n"
        "Чтобы создать заявку — нажмите «➕ Создать заявку».\n"
        "Чтобы посмотреть свои заявки — «📄 Заявки моего филиала».\n"
        "Как правильно подавать заявки — «📖 Инструкция».",
        reply_markup=admin_menu(),
        parse_mode="HTML",
    )


# ================== /HELP ==================

@dp.message(Command("help"))
@dp.message(F.text.in_({"📖 Инструкция", "ℹ️ Помощь"}))
async def cmd_help(message: Message):
    admin = is_admin(message.from_user.id)
    guide = ADMIN_GUIDE if admin else STAFF_GUIDE
    if is_superadmin(message.from_user.id):
        guide += SUPERADMIN_GUIDE
    await message.answer(
        guide,
        parse_mode="HTML",
        # у кого осталась старая клавиатура с «ℹ️ Помощь» — заменится на новую
        reply_markup=main_menu_for(message.from_user.id)
        if admin or get_user_branch(message.from_user.id) is not None
        else None,
    )


# ================== /FILIAL ==================

@dp.message(Command("filial"))
async def cmd_filial(message: Message, state: FSMContext):
    await state.clear()
    if is_admin(message.from_user.id):
        await message.answer(
            "Ответственный выбирает филиал при создании каждой заявки — "
            "постоянный филиал не нужен.",
            reply_markup=izzat_menu(),
        )
        return
    current = get_user_branch(message.from_user.id)
    now = f"\nСейчас: <b>{BRANCHES.get(current, '—')}</b>" if current is not None else ""
    await message.answer(
        f"📍 <b>Выберите ваш филиал</b>{now}",
        reply_markup=branches_kb(),
        parse_mode="HTML",
    )


# ================== /ID ==================

@dp.message(Command("id"))
async def cmd_id(message: Message):
    await message.answer(
        f"🆔 Ваш Telegram ID: <code>{message.from_user.id}</code>\n\n"
        "💡 Чтобы вас добавили в ответственные за снабжение, "
        "перешлите этот номер суперадмину.",
        parse_mode="HTML",
    )


# ================== /MENU ==================

@dp.message(Command("menu"))
async def cmd_menu(message: Message, state: FSMContext):
    await state.clear()
    await message.answer(
        "📋 Главное меню",
        reply_markup=main_menu_for(message.from_user.id),
    )


# ================== /CANCEL ==================

@dp.message(Command("cancel"))
async def cmd_cancel(message: Message, state: FSMContext):
    if await state.get_state() is None:
        await message.answer(
            "Сейчас нечего отменять — вы в главном меню.",
            reply_markup=main_menu_for(message.from_user.id),
        )
        return
    await state.clear()
    await message.answer(
        "❌ Создание заявки отменено.\nВозвращаю в главное меню.",
        reply_markup=main_menu_for(message.from_user.id),
    )


@dp.callback_query(F.data == "fsm_cancel")
async def cb_cancel(call: CallbackQuery, state: FSMContext):
    await state.clear()
    await call.message.edit_reply_markup()
    await call.message.answer(
        "❌ Создание заявки отменено.\nВозвращаю в главное меню.",
        reply_markup=main_menu_for(call.from_user.id),
    )
    await call.answer()


# ================== СУПЕРАДМИН: СПИСОК АДМИНОВ ==================

async def display_name(user_id: int) -> str:
    """Имя из Telegram — если человек хоть раз писал боту, иначе пусто."""
    try:
        chat = await bot.get_chat(user_id)
        return chat.full_name or ""
    except Exception:
        return ""


async def in_supply_group(user_id: int) -> bool | None:
    """Есть ли человек в группе снабжения. None — бот не смог проверить."""
    try:
        member = await bot.get_chat_member(GROUP_ID, user_id)
    except Exception:
        return None
    return member.status not in ("left", "kicked")


def group_mark(present: bool | None) -> str:
    return " ⚠️ нет в группе" if present is False else ""


def parse_admin_args(text: str) -> tuple[int | None, str]:
    """'/addadmin 123456789 Гани' → (123456789, 'Гани'). ID может стоять и после имени."""
    parts = (text or "").split(maxsplit=1)
    rest = parts[1] if len(parts) > 1 else ""
    m = re.search(r"(?<!\d)\d{5,15}(?!\d)", rest)
    if not m:
        return None, ""
    name = (rest[:m.start()] + " " + rest[m.end():]).strip(" -—–,:")
    return int(m.group()), " ".join(name.split())


@dp.message(Command("admins"))
async def cmd_admins(message: Message):
    if not is_superadmin(message.from_user.id):
        return
    reload_admins()
    text = "👑 <b>Суперадмины</b>\n"
    for uid in SUPERADMIN_IDS:
        name = await display_name(uid) or "—"
        text += f"• {html.escape(name)} · <code>{uid}</code>{group_mark(await in_supply_group(uid))}\n"
    text += "\n🛠 <b>Админы (ответственные за снабжение)</b>\n"
    if _admins:
        for uid, name in _admins.items():
            text += f"• {html.escape(name)} · <code>{uid}</code>{group_mark(await in_supply_group(uid))}\n"
    else:
        text += "пока никого\n"
    text += (
        "\n➕ Добавить: <code>/addadmin ID Имя</code>\n"
        "➖ Убрать: <code>/deladmin ID</code>\n"
        "ID человек узнаёт командой /id в этом боте."
    )
    await message.answer(text, parse_mode="HTML")


@dp.message(Command("addadmin"))
async def cmd_addadmin(message: Message):
    if not is_superadmin(message.from_user.id):
        return
    user_id, name = parse_admin_args(message.text)
    if user_id is None:
        await message.answer(
            "Напишите так: <code>/addadmin 123456789 Имя</code>\n"
            "ID человек узнаёт командой /id в этом боте.",
            parse_mode="HTML",
        )
        return
    if is_superadmin(user_id):
        await message.answer("Это суперадмин — у него и так все права.")
        return

    name = name or await display_name(user_id) or str(user_id)
    add_admin(user_id, name, message.from_user.id)
    reload_admins()

    lines = [f"✅ <b>{html.escape(name)}</b> (<code>{user_id}</code>) — теперь ответственный за снабжение."]
    try:
        await bot.send_message(
            user_id,
            "👋 Вас добавили в <b>ответственные за снабжение</b>.\n"
            "Теперь вам видны все заявки филиалов, вы можете брать их в работу и закрывать.\n"
            "📖 Как работать — кнопка «📖 Инструкция».",
            reply_markup=izzat_menu(),
            parse_mode="HTML",
        )
        lines.append("📨 Ему пришло сообщение с меню.")
    except Exception:
        lines.append("📨 Написать ему не получилось: пусть откроет бота и нажмёт /start.")

    present = await in_supply_group(user_id)
    if present is False:
        lines.append(
            "⚠️ <b>Его нет в группе снабжения.</b> Добавьте его туда — заявки и кнопки "
            "«Взять в работу» / «Отметить как решённую» есть только в группе."
        )
    elif present is None:
        lines.append("ℹ️ Проверьте, что он есть в группе снабжения — заявки приходят туда.")
    await message.answer("\n".join(lines), parse_mode="HTML")


@dp.message(Command("deladmin"))
async def cmd_deladmin(message: Message):
    if not is_superadmin(message.from_user.id):
        return
    user_id, _ = parse_admin_args(message.text)
    if user_id is None:
        await message.answer(
            "Напишите так: <code>/deladmin 123456789</code>\nСписок — /admins.",
            parse_mode="HTML",
        )
        return
    if is_superadmin(user_id):
        await message.answer(
            "Суперадмина командой не убрать — его ID записан в настройках бота "
            "(переменная ADMIN_IDS на Railway или config.py)."
        )
        return

    name = remove_admin(user_id)
    reload_admins()
    if name is None:
        await message.answer(f"Админа с ID {user_id} нет. Список — /admins.")
        return
    try:
        await bot.send_message(
            user_id,
            "Вы больше не ответственный за снабжение. Подавать заявки филиала можно как раньше.",
            reply_markup=admin_menu(),
        )
    except Exception:
        pass
    await message.answer(
        f"➖ <b>{html.escape(name)}</b> (<code>{user_id}</code>) больше не админ.\n"
        "Если нужно — удалите его и из группы снабжения.",
        parse_mode="HTML",
    )


# ================== ВЫБОР ФИЛИАЛА (КУРАТОР, ВНЕ FSM) ==================

@dp.callback_query(F.data.startswith("branch_"), lambda call: not is_admin(call.from_user.id))
async def curator_choose_branch(call: CallbackQuery, state: FSMContext):
    if await state.get_state() is not None:
        return
    branch_id = int(call.data.split("_")[1])
    set_user_branch(call.from_user.id, branch_id)
    await call.message.edit_reply_markup()
    await call.message.answer(
        f"✅ Ваш филиал сохранён: <b>{BRANCHES[branch_id]}</b>\n\n"
        "Теперь вы можете создавать заявки и отслеживать их статус.",
        reply_markup=admin_menu(),
        parse_mode="HTML",
    )
    await call.answer()


# ================== ВЫБОР ФИЛИАЛА (АДМИН, ВНУТРИ FSM) ==================

@dp.callback_query(RequestFSM.branch, F.data.startswith("branch_"))
async def izzat_choose_branch(call: CallbackQuery, state: FSMContext):
    branch_id = int(call.data.split("_")[1])
    await call.message.edit_reply_markup()
    await state.update_data(branch_id=branch_id)
    await call.message.answer(
        f"📍 Филиал: <b>{BRANCHES[branch_id]}</b>\n\n"
        "📦 <b>Шаг 1 из 4 — Категория</b>\n"
        "К чему относится заявка?",
        reply_markup=categories_kb(),
        parse_mode="HTML",
    )
    await state.set_state(RequestFSM.category)
    await call.answer()


# ================== СОЗДАНИЕ ЗАЯВКИ ==================

@dp.message(F.text == "➕ Создать заявку")
async def new_request(message: Message, state: FSMContext):
    await state.clear()

    if is_admin(message.from_user.id):
        await message.answer(
            "📍 <b>Шаг 0 из 4 — Филиал</b>\n"
            "Для какого филиала создаём заявку?",
            reply_markup=branches_kb(with_cancel=True),
            parse_mode="HTML",
        )
        await state.set_state(RequestFSM.branch)
        return

    branch_id = get_user_branch(message.from_user.id)

    if branch_id is None:
        await message.answer(
            "Сначала выберите ваш филиал ⬇️",
            reply_markup=branches_kb(),
        )
        return

    await message.answer(
        f"📍 Филиал: <b>{BRANCHES[branch_id]}</b>\n\n"
        "📦 <b>Шаг 1 из 4 — Категория</b>\n"
        "К чему относится заявка?",
        reply_markup=categories_kb(),
        parse_mode="HTML",
    )
    await state.set_state(RequestFSM.category)


# ================== КАТЕГОРИЯ ==================

@dp.callback_query(RequestFSM.category, F.data.startswith("cat_"))
async def choose_category(call: CallbackQuery, state: FSMContext):
    await call.message.edit_reply_markup()
    await state.update_data(category_id=int(call.data.split("_")[1]))
    await call.message.answer(
        "📝 <b>Шаг 2 из 4 — Описание</b>\n\n"
        "Опишите проблему или что нужно закупить.\n"
        "Чем подробнее — тем быстрее решим 🙌\n\n"
        "<i>Чтобы отменить — /cancel</i>",
        parse_mode="HTML",
    )
    await state.set_state(RequestFSM.description)
    await call.answer()


# ================== ОПИСАНИЕ ==================

@dp.message(RequestFSM.description)
async def get_description(message: Message, state: FSMContext):
    text = (message.text or "").strip()
    if not text:
        await message.answer(
            "❗ Пожалуйста, отправьте <b>текстовое</b> описание заявки.\n"
            "Фото и видео можно будет прикрепить на следующем шаге.",
            parse_mode="HTML",
        )
        return
    if len(text) > DESCRIPTION_MAX_LEN:
        await message.answer(
            f"❗ Описание слишком длинное ({len(text)} символов).\n"
            f"Сократите до {DESCRIPTION_MAX_LEN} символов и пришлите снова."
        )
        return

    await state.update_data(description=text)
    await message.answer(
        "📸 <b>Шаг 3 из 4 — Фото / видео</b>\n\n"
        "Прикрепите фото или короткое видео, если это поможет понять задачу.\n"
        "Если файлов нет — нажмите «⏭ Без фото / видео».",
        reply_markup=skip_media_kb(),
        parse_mode="HTML",
    )
    await state.set_state(RequestFSM.media)


# ================== МЕДИА ==================

@dp.message(RequestFSM.media, F.content_type.in_({"photo", "video"}))
async def get_media(message: Message, state: FSMContext):
    if message.photo:
        media = {"type": "photo", "file_id": message.photo[-1].file_id}
    else:
        media = {"type": "video", "file_id": message.video.file_id}

    await state.update_data(media=media)
    await message.answer(
        "⏱ <b>Шаг 4 из 4 — Срочность</b>\n\n"
        "🔴 <b>СРОЧНО</b> — нужно решить как можно скорее\n"
        "🔵 <b>ПЛАНОВО</b> — можно решить в обычном порядке",
        reply_markup=urgency_kb(),
        parse_mode="HTML",
    )
    await state.set_state(RequestFSM.urgency)


@dp.message(RequestFSM.media)
async def media_wrong_type(message: Message):
    await message.answer(
        "❗ Здесь нужно прикрепить <b>фото</b> или <b>видео</b>.\n"
        "Если ничего не нужно — нажмите «⏭ Без фото / видео».",
        reply_markup=skip_media_kb(),
        parse_mode="HTML",
    )


@dp.callback_query(RequestFSM.media, F.data == "skip_media")
async def skip_media(call: CallbackQuery, state: FSMContext):
    await call.message.edit_reply_markup()
    await state.update_data(media=None)
    await call.message.answer(
        "⏱ <b>Шаг 4 из 4 — Срочность</b>\n\n"
        "🔴 <b>СРОЧНО</b> — нужно решить как можно скорее\n"
        "🔵 <b>ПЛАНОВО</b> — можно решить в обычном порядке",
        reply_markup=urgency_kb(),
        parse_mode="HTML",
    )
    await state.set_state(RequestFSM.urgency)
    await call.answer()


# ================== СРОЧНОСТЬ + ПРОВЕРКА ==================

@dp.callback_query(RequestFSM.urgency, F.data.startswith("urgency_"))
async def choose_urgency(call: CallbackQuery, state: FSMContext):
    await call.message.edit_reply_markup()
    urgency = call.data.split("_")[1]
    await state.update_data(urgency=urgency)

    data = await state.get_data()
    branch_id = data.get("branch_id") or get_user_branch(call.from_user.id)

    preview = (
        "📋 <b>ПРОВЕРКА ЗАЯВКИ</b>\n\n"
        f"📍 <b>Филиал:</b> {BRANCHES[branch_id]}\n"
        f"📦 <b>Категория:</b> {CATEGORIES[data['category_id']]}\n"
        f"⏱ <b>Срочность:</b> {URGENCY[urgency]}\n\n"
        f"📝 <b>Описание:</b>\n{html.escape(data['description'])}\n\n"
        "Всё верно? Нажмите «✅ Отправить».\n"
        "Если что-то не так — «❌ Отменить» и создайте заново."
    )

    media = data.get("media")
    if media:
        if media["type"] == "photo":
            await call.message.answer_photo(
                media["file_id"],
                caption=preview,
                reply_markup=confirm_kb(),
                parse_mode="HTML",
            )
        else:
            await call.message.answer_video(
                media["file_id"],
                caption=preview,
                reply_markup=confirm_kb(),
                parse_mode="HTML",
            )
    else:
        await call.message.answer(preview, reply_markup=confirm_kb(), parse_mode="HTML")

    await state.set_state(RequestFSM.confirm)
    await call.answer()


# ================== ПОДТВЕРЖДЕНИЕ ==================

@dp.callback_query(RequestFSM.confirm, F.data == "confirm_send")
async def confirm_send(call: CallbackQuery, state: FSMContext):
    data = await state.get_data()
    branch_id = data.get("branch_id") or get_user_branch(call.from_user.id)
    created = datetime.now().isoformat()

    req_id = add_request((
        call.from_user.id,
        branch_id,
        data["category_id"],
        data["urgency"],
        data["description"],
        "Новая",
        created,
        None,
    ))

    text = card_text(req_id, branch_id, data["category_id"], data["urgency"], data["description"])

    media = data.get("media")
    try:
        if media:
            if media["type"] == "photo":
                await bot.send_photo(
                    chat_id=GROUP_ID,
                    photo=media["file_id"],
                    caption=text,
                    parse_mode="HTML",
                    reply_markup=status_kb(req_id, "Новая"),
                )
            else:
                await bot.send_video(
                    chat_id=GROUP_ID,
                    video=media["file_id"],
                    caption=text,
                    parse_mode="HTML",
                    reply_markup=status_kb(req_id, "Новая"),
                )
        else:
            await bot.send_message(
                chat_id=GROUP_ID,
                text=text,
                parse_mode="HTML",
                reply_markup=status_kb(req_id, "Новая"),
            )
    except Exception as e:
        await call.message.answer(
            f"⚠️ Заявка №{req_id} сохранена, но не удалось отправить её в группу:\n"
            f"<code>{e}</code>\n\n"
            "Проверьте, что бот добавлен в группу как админ.",
            parse_mode="HTML",
        )

    await call.message.answer(
        f"✅ <b>Заявка №{req_id} отправлена!</b>\n\n"
        "Она уже у ответственного за снабжение.\n"
        "Как только статус изменится — придёт уведомление 🔔",
        reply_markup=main_menu_for(call.from_user.id),
        parse_mode="HTML",
    )
    await state.clear()
    await call.answer()


@dp.callback_query(RequestFSM.confirm, F.data == "confirm_cancel")
async def confirm_cancel(call: CallbackQuery, state: FSMContext):
    await state.clear()
    await call.message.edit_reply_markup()
    await call.message.answer(
        "❌ Создание заявки отменено.\nВы можете начать заново в любой момент.",
        reply_markup=main_menu_for(call.from_user.id),
        parse_mode="HTML",
    )
    await call.answer()


# ================== ПРОСМОТР: КУРАТОР ==================

@dp.message(F.text == "📄 Заявки моего филиала")
async def my_branch_requests(message: Message):
    branch_id = get_user_branch(message.from_user.id)

    if branch_id is None:
        await message.answer(
            "Сначала выберите ваш филиал ⬇️",
            reply_markup=branches_kb(),
        )
        return

    rows = get_requests_by_branch(branch_id)
    if not rows:
        await message.answer(
            "📭 <b>Пока заявок нет</b>\n\n"
            "Создайте первую через «➕ Создать заявку».",
            parse_mode="HTML",
        )
        return

    text = (
        f"📄 <b>Заявки филиала «{BRANCHES[branch_id]}»</b>\n"
        f"Всего: <b>{len(rows)}</b>\n\n"
    )
    for r in rows:
        req_id, description, status, created_at = r
        text += (
            f"🧾 <b>№{req_id}</b> · {status_emoji(status)} {status} · {human_age(created_at)}\n"
            f"📝 {description[:LIST_PREVIEW_LEN]}{'…' if len(description) > LIST_PREVIEW_LEN else ''}\n"
            f"────────────\n"
        )
    await message.answer(text, parse_mode="HTML")


# ================== ПРОСМОТР: АДМИН ПО СТАТУСУ ==================

async def _list_by_status(message: Message, status: str, header: str, empty: str):
    if not is_admin(message.from_user.id):
        return
    rows = get_requests_by_status(status)
    if not rows:
        await message.answer(empty, parse_mode="HTML")
        return

    text = f"{header}\nВсего: <b>{len(rows)}</b>\n\n"
    for r in rows:
        req_id, description, branch_id, created_at = r
        text += (
            f"🧾 <b>№{req_id}</b> · 📍 {BRANCHES.get(branch_id, '—')} · {human_age(created_at)}\n"
            f"📝 {description[:LIST_PREVIEW_LEN]}{'…' if len(description) > LIST_PREVIEW_LEN else ''}\n"
            f"────────────\n"
        )
    await message.answer(text, parse_mode="HTML")


@dp.message(F.text == "🆕 Новые")
async def izzat_new(message: Message):
    await _list_by_status(
        message,
        "Новая",
        "🆕 <b>Новые заявки</b>",
        "🆕 <b>Новых заявок нет</b>\nВсё под контролем 👌",
    )


@dp.message(F.text == "🔄 В обработке")
async def izzat_work(message: Message):
    await _list_by_status(
        message,
        "В обработке",
        "🔄 <b>Заявки в работе</b>",
        "🔄 <b>В работе ничего нет</b>",
    )


@dp.message(F.text == "✅ Решённые")
async def izzat_done(message: Message):
    await _list_by_status(
        message,
        "Решено",
        "✅ <b>Решённые заявки</b>",
        "✅ <b>Решённых заявок пока нет</b>",
    )


# ================== ПРОСМОТР: ФИЛЬТРЫ ==================

@dp.message(F.text == "📦 По категории")
async def search_by_category(message: Message):
    if not is_admin(message.from_user.id):
        return
    await message.answer(
        "📦 <b>Выберите категорию для просмотра:</b>",
        reply_markup=filter_categories_kb(),
        parse_mode="HTML",
    )


@dp.callback_query(F.data.startswith("filter_cat_"))
async def filter_category(call: CallbackQuery):
    cat_id = int(call.data.split("_")[2])
    rows = get_requests_by_category(cat_id)
    if not rows:
        await call.message.answer(
            f"📦 <b>Категория «{CATEGORIES[cat_id]}»</b>\nЗаявок нет.",
            parse_mode="HTML",
        )
        await call.answer()
        return

    text = (
        f"📦 <b>Категория: {CATEGORIES[cat_id]}</b>\n"
        f"Всего: <b>{len(rows)}</b>\n\n"
    )
    for r in rows:
        req_id, description, status, created_at = r
        text += (
            f"🧾 <b>№{req_id}</b> · {status_emoji(status)} {status} · {human_age(created_at)}\n"
            f"📝 {description[:LIST_PREVIEW_LEN]}{'…' if len(description) > LIST_PREVIEW_LEN else ''}\n\n"
        )
    await call.message.answer(text, parse_mode="HTML")
    await call.answer()


@dp.message(F.text == "📍 По филиалу")
async def search_by_branch(message: Message):
    if not is_admin(message.from_user.id):
        return
    await message.answer(
        "📍 <b>Выберите филиал для просмотра:</b>",
        reply_markup=filter_branches_kb(),
        parse_mode="HTML",
    )


@dp.callback_query(F.data.startswith("filter_branch_"))
async def filter_branch(call: CallbackQuery):
    branch_id = int(call.data.split("_")[2])
    rows = get_requests_by_branch(branch_id)
    if not rows:
        await call.message.answer(
            f"📍 <b>Филиал «{BRANCHES[branch_id]}»</b>\nЗаявок нет.",
            parse_mode="HTML",
        )
        await call.answer()
        return

    text = (
        f"📍 <b>Филиал: {BRANCHES[branch_id]}</b>\n"
        f"Всего: <b>{len(rows)}</b>\n\n"
    )
    for r in rows:
        req_id, description, status, created_at = r
        text += (
            f"🧾 <b>№{req_id}</b> · {status_emoji(status)} {status} · {human_age(created_at)}\n"
            f"📝 {description[:LIST_PREVIEW_LEN]}{'…' if len(description) > LIST_PREVIEW_LEN else ''}\n"
            f"────────────\n"
        )
    await call.message.answer(text, parse_mode="HTML")
    await call.answer()


# ================== ЭКСПОРТ ==================

@dp.message(F.text == "📊 Экспорт в Excel")
async def export_excel(message: Message):
    if not is_admin(message.from_user.id):
        return

    from openpyxl import Workbook

    wb = Workbook()
    ws = wb.active
    ws.title = "Заявки"
    ws.append(["ID", "Филиал", "Категория", "Срочность", "Описание", "Статус", "Создано"])

    for r in get_all_requests():
        ws.append([
            r[0],
            BRANCHES.get(r[2], "—"),
            CATEGORIES.get(r[3], "—"),
            URGENCY.get(r[4], "—"),
            r[5],
            r[6],
            r[7],
        ])

    # в памяти, а не в общий файл: два админа могут выгружать одновременно
    buf = io.BytesIO()
    wb.save(buf)
    await message.answer_document(
        BufferedInputFile(buf.getvalue(), filename=f"zayavki_{datetime.now():%Y-%m-%d}.xlsx"),
        caption="📊 Экспорт всех заявок",
    )


# ================== СМЕНА СТАТУСА В ГРУППЕ ==================

@dp.callback_query(F.data.startswith(("work_", "done_")))
async def change_status(call: CallbackQuery):
    if not is_admin(call.from_user.id):
        await call.answer("Только для ответственных за снабжение", show_alert=True)
        return

    action, req_id = call.data.split("_")
    req_id = int(req_id)
    req = get_request(req_id)
    if req is None:
        await call.answer("Заявка не найдена", show_alert=True)
        return
    branch_id, category_id, urgency, description, current = req
    if current == "Решено":
        await call.answer("Заявка уже решена")
        return

    if action == "done":
        await ask_done_photo(call, req_id)
        return

    status = "В обработке"
    if not take_request(req_id):
        # другой ответственный успел нажать раньше — карточку он уже обновил
        await call.answer("Эту заявку уже взял в работу другой ответственный", show_alert=True)
        return
    actor = actor_name(call.from_user)
    await edit_card(
        call.message.chat.id,
        call.message.message_id,
        call.message.caption is not None,
        card_text(req_id, branch_id, category_id, urgency, description) + status_lines(status, actor),
        status_kb(req_id, status),
    )

    # Уведомление автору
    author = get_request_author(req_id)
    if author and author[0] != call.from_user.id:
        try:
            await bot.send_message(
                author[0],
                f"🔄 <b>Ваша заявка №{req_id} взята в работу</b>\n"
                f"Ответственный: {html.escape(actor)}\n"
                "Сообщим, как только будет решение.",
                parse_mode="HTML",
            )
        except Exception:
            pass  # пользователь мог не запускать бота в личке

    await call.answer(f"Статус: {status}")


# ================== ЗАКРЫТИЕ ЗАЯВКИ ТОЛЬКО С ФОТО РЕЗУЛЬТАТА ==================

async def ask_done_photo(call: CallbackQuery, req_id: int):
    """«Отметить как решённую» не закрывает сразу: бот просит фото выполненной работы ответом на своё сообщение."""
    user = call.from_user
    mention = f'<a href="tg://user?id={user.id}">{html.escape(user.full_name or "ответственный")}</a>'
    prompt = await call.message.reply(
        f"📸 {mention}, пришлите <b>фото выполненной работы</b> по заявке №{req_id} "
        "ответом на это сообщение.\n"
        "Заявка закроется как решённая, когда придёт фото.",
        parse_mode="HTML",
        reply_markup=ForceReply(selective=True, input_field_placeholder=f"Фото по заявке №{req_id}"),
    )
    add_done_prompt(prompt.message_id, req_id, call.message.message_id, call.message.caption is not None)
    await call.answer("Пришлите фото выполненной работы ответом на сообщение бота 📸")


async def reply_to_done_prompt(message: Message):
    """Фильтр: ответ на сообщение бота «пришлите фото» → данные заявки для обработчика."""
    r = message.reply_to_message
    if r is None or r.from_user is None or r.from_user.id != bot.id:
        return False
    prompt = get_done_prompt(r.message_id)
    if prompt is None:
        return False
    req_id, card_id, card_has_caption = prompt
    return {"req_id": req_id, "card_id": card_id, "card_has_caption": card_has_caption}


@dp.message(reply_to_done_prompt)
async def done_photo(message: Message, req_id: int, card_id: int, card_has_caption: bool):
    if not is_admin(message.from_user.id):
        await message.reply("Фото выполненной работы присылает ответственный за снабжение.")
        return
    if not message.photo:
        await message.reply(
            "❗ Нужно именно <b>фото</b> выполненной работы.\n"
            "Пришлите его ответом на сообщение бота — тогда заявка закроется.",
            parse_mode="HTML",
        )
        return

    photo_id = message.photo[-1].file_id
    req = get_request(req_id)
    if req is None:
        return
    if not close_request(req_id, photo_id):
        if message.media_group_id is None:  # остальные фото альбома — молча
            await message.reply(f"Заявка №{req_id} уже закрыта.")
        return
    branch_id, category_id, urgency, description, _ = req
    actor = actor_name(message.from_user)

    link = message_link(message.chat.id, message.message_id)
    photo_line = (f'\n📸 <a href="{link}">Фото выполненной работы</a>' if link
                  else "\n📸 Фото выполненной работы — в ответах к заявке")
    await edit_card(
        message.chat.id,
        card_id,
        card_has_caption,
        card_text(req_id, branch_id, category_id, urgency, description) + status_lines("Решено", actor) + photo_line,
        None,
    )
    try:
        await bot.edit_message_text(
            f"✅ Заявка №{req_id} решена — фото выполненной работы ниже ⬇️",
            chat_id=message.chat.id,
            message_id=message.reply_to_message.message_id,
        )
    except TelegramBadRequest:
        pass
    await message.reply(f"✅ Заявка №{req_id} закрыта как решённая. Спасибо!")

    # Уведомление автору — с фото результата
    author = get_request_author(req_id)
    if author and author[0] != message.from_user.id:
        try:
            await bot.send_photo(
                author[0],
                photo_id,
                caption=f"✅ <b>Ваша заявка №{req_id} решена!</b>\n"
                        f"Закрыл: {html.escape(actor)}\n"
                        "На фото — выполненная работа.\n"
                        "Спасибо за обращение 🙌",
                parse_mode="HTML",
            )
        except Exception:
            pass  # пользователь мог не запускать бота в личке


# ================== FALLBACK ==================

@dp.message()
async def fallback(message: Message, state: FSMContext):
    if await state.get_state() is not None:
        return
    await message.answer(
        "Не понял команду. Откройте меню кнопкой ниже или нажмите «📖 Инструкция».",
        reply_markup=main_menu_for(message.from_user.id),
    )


# ================== RUN ==================

async def setup_commands():
    """Меню команд «/» — только в личном чате: в группе команды не работают."""
    common = [
        BotCommand(command="start", description="Главное меню"),
        BotCommand(command="help", description="📖 Инструкция"),
        BotCommand(command="filial", description="Сменить филиал"),
        BotCommand(command="cancel", description="Отменить заявку, которую заполняю"),
        BotCommand(command="id", description="Мой Telegram ID"),
    ]
    await bot.set_my_commands(common, scope=BotCommandScopeAllPrivateChats())
    superadmin = common + [
        BotCommand(command="admins", description="👑 Список админов"),
        BotCommand(command="addadmin", description="👑 Добавить админа: ID Имя"),
        BotCommand(command="deladmin", description="👑 Убрать админа: ID"),
    ]
    for uid in SUPERADMIN_IDS:
        try:
            await bot.set_my_commands(superadmin, scope=BotCommandScopeChat(chat_id=uid))
        except Exception as e:
            print(f"Меню суперадмина {uid} не обновлено (ещё не писал боту?): {e}")


async def main():
    print("Bot starting…")
    seed_admins(DEFAULT_ADMINS)
    reload_admins()
    print(f"Суперадмины: {SUPERADMIN_IDS}")
    print(f"Админы: {_admins}")
    me = await bot.get_me()
    print(f"Logged in as @{me.username} (id={me.id})")
    try:
        await setup_commands()
    except Exception as e:
        print("Меню команд не обновлено:", e)
    await dp.start_polling(bot)


if __name__ == "__main__":
    asyncio.run(main())
