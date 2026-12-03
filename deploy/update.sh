#!/usr/bin/env bash
# Обновление на сервере с бэкапом журнала и откатом.
#
#   sudo /opt/pardus/deploy/update.sh <git-ref>      # тег, ветка или коммит, например review-fixes
#   sudo /opt/pardus/deploy/update.sh --rollback     # вернуть предыдущий коммит
#
# Что делает: бэкап data/pardus.db → git checkout → установка requirements.lock с хешами →
# сборка индекса эмбеддингов → тесты → рестарт → проверка /health. Если тесты или /health
# не прошли — автоматический откат на предыдущий коммит.
set -euo pipefail

APP=/opt/pardus
DATA=$APP/data
BACKUP=/var/backups/pardus
ENV_FILE=/etc/pardus/pardus.env
STATE=$DATA/.previous_commit

# команда от имени pardus с переменными из /etc/pardus/pardus.env (root:pardus 0640)
as_pardus() { sudo -u pardus bash -c 'set -a; . "$0"; set +a; cd /opt/pardus; exec "$@"' "$ENV_FILE" "$@"; }

install_and_build() {
    "$APP/.venv/bin/pip" install --quiet --require-hashes -r "$APP/requirements.lock"
    # индекс собирается атомарно; запущенные сервисы продолжают работать со старым до рестарта
    as_pardus "$APP/.venv/bin/python" -m scripts.build_index
}

health() {
    for _ in $(seq 1 30); do
        curl -fsS http://127.0.0.1:8000/health | grep -q '"ok"' && return 0
        sleep 1
    done
    return 1
}

restart() { systemctl restart pardus-api pardus-bot; }

rollback() {
    local prev
    prev=$(cat "$STATE")
    echo "→ откат на $prev"
    git -C "$APP" checkout --quiet "$prev"
    install_and_build
    restart
    health && echo "✓ откат выполнен" || { echo "✗ после отката сервис не поднялся — смотрите journalctl -u pardus-api"; exit 1; }
}

cd "$APP"
if [[ "${1:-}" == "--rollback" ]]; then rollback; exit 0; fi
REF=${1:?укажите тег/ветку/коммит}

install -d -m 0700 -o root -g root "$BACKUP"
STAMP=$(date +%Y%m%d-%H%M%S)
if [[ -f $DATA/pardus.db ]]; then
    sudo -u pardus sqlite3 "$DATA/pardus.db" ".backup '$DATA/.backup-$STAMP.db'"
    mv "$DATA/.backup-$STAMP.db" "$BACKUP/pardus-$STAMP.db" && chmod 0600 "$BACKUP/pardus-$STAMP.db"
    # журнал содержит вопросы пользователей: храним не дольше срока хранения логов
    find "$BACKUP" -name 'pardus-*.db' -mtime +14 -delete
fi

git rev-parse HEAD > "$STATE"
git fetch --quiet --tags origin
git checkout --quiet "$REF"
git pull --quiet --ff-only 2>/dev/null || true          # если REF — ветка
echo "→ $(git log -1 --oneline)"

install_and_build
"$APP/.venv/bin/pip" install --quiet -r "$APP/requirements-dev.txt"
if ! as_pardus "$APP/.venv/bin/python" -m pytest -q -p no:cacheprovider "$APP/tests"; then
    echo "✗ тесты не прошли"; rollback; exit 1
fi

restart
if health; then
    echo "✓ обновлено до $(git rev-parse --short HEAD); откат: sudo $APP/deploy/update.sh --rollback"
else
    echo "✗ /health не отвечает"; rollback; exit 1
fi
