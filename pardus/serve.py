"""
Запуск API для systemd:

    python -m pardus.serve

Проверяет конфигурацию до старта (ошибка → код 78, systemd не перезапускает в цикле),
включает маскировку секретов в логах, не отдаёт заголовок Server и доверяет X-Forwarded-For
только от nginx на 127.0.0.1.
"""

from __future__ import annotations

import logging
import os
import sys

from .config import ConfigError, get_settings
from .logsafe import setup_logging

EXIT_CONFIG = 78    # EX_CONFIG; в юните RestartPreventExitStatus=78

log = logging.getLogger("pardus.serve")


def main() -> int:
    setup_logging()
    settings = get_settings()
    try:
        settings.validate_for_service()
    except ConfigError as e:
        log.error("Ошибка конфигурации: %s", e)
        return EXIT_CONFIG

    import uvicorn

    uvicorn.run(
        "pardus.api:app",
        host=os.getenv("API_HOST", "127.0.0.1"),
        port=int(os.getenv("API_PORT", "8000")),
        workers=1,
        proxy_headers=True,
        forwarded_allow_ips="127.0.0.1",
        server_header=False,
        date_header=False,
        timeout_keep_alive=5,
        limit_concurrency=64,
        log_config=None,          # логирование уже настроено setup_logging (с маскировкой секретов)
        access_log=False,         # IP клиентов не пишем: они в анонимизированном логе nginx
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
