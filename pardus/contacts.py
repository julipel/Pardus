"""Контакты официального дистрибьютора. Телефоны сознательно не указываем: они меняются, сайта достаточно."""

DISTRIBUTOR_NAME = "ООО «Развитие»"
DISTRIBUTOR_URL = "https://rzvit.ru/"
DISTRIBUTOR_EMAIL = "info@rzvit.ru"

DISTRIBUTOR_LINE = f"Официальный дистрибьютор — {DISTRIBUTOR_NAME}: {DISTRIBUTOR_URL}, {DISTRIBUTOR_EMAIL}"


def privacy_notice(days: int) -> str:
    return (f"Не указывайте данные пациентов. Вопросы хранятся {days} дней для улучшения ответов "
            f"и обрабатываются сервисом OpenAI.")
