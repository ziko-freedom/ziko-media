"""Child bot handlers that are not about storing files (welcome and guidance)."""
from __future__ import annotations

from typing import Any

from aiogram import F, Router
from aiogram.enums import ChatType, ParseMode
from aiogram.filters import Command, CommandStart, StateFilter
from aiogram.types import Message

from zikomedia.bot import MEDIA

OWNER_HELP = (
    "👋 <b>ربات فایل شما آماده است.</b>\n\n"
    "📤 هر فایلی بفرستید (سند، ویدیو، صدا، عکس، GIF)؛ ذخیره میشود و لینک دانلود میگیرید.\n"
    "🗂 /files — آخرین فایلها، لینک جدید و حذف\n"
    "🖥 /panel — ورود به پنل وب (رمز، انقضا، سقف دانلود، کاربران، آمار)"
)


def create_child_router(*, bot_id: int, owner_id: int, controller: Any) -> Router:
    router = Router(name=f"child-{bot_id}")
    router.message.filter(F.chat.type == ChatType.PRIVATE)

    def service() -> Any:
        return controller.current() if controller is not None else None

    async def everyone_may_upload() -> bool:
        current = service()
        if current is None:
            return False
        settings = await current.for_tenant(bot_id).settings()
        return settings.enabled and settings.upload_policy == "everyone"

    @router.message(CommandStart())
    async def start(message: Message) -> None:
        user_id = message.from_user.id if message.from_user else 0
        if service() is None:
            await message.answer("⏸ سرویس فایل موقتاً خاموش است. کمی بعد دوباره امتحان کنید.")
        elif user_id == owner_id:
            await message.answer(OWNER_HELP, parse_mode=ParseMode.HTML)
        elif await everyone_may_upload():
            await message.answer("📤 فایل خود را بفرستید تا لینک دانلود بگیرید.")
        else:
            await message.answer("این ربات برای اشتراکگذاری فایلهای مالک آن است. "
                                 "لینکهای دانلود را مستقیم باز کنید.")

    @router.message(Command("files", "panel"))
    async def unavailable(message: Message) -> None:
        user_id = message.from_user.id if message.from_user else 0
        if service() is None:
            await message.answer("⏸ سرویس فایل موقتاً خاموش است.")
        elif user_id != owner_id:
            await message.answer("این دستور فقط برای مالک ربات است.")

    @router.message(StateFilter(None), MEDIA)
    async def refused_upload(message: Message) -> None:
        # Reached only when the files router did not take the upload.
        if service() is None:
            await message.answer("⏸ سرویس فایل موقتاً خاموش است؛ فایل ذخیره نشد.")
        else:
            await message.answer("⛔️ در این ربات فقط مالک میتواند فایل آپلود کند.")

    return router
