# Развёртывание на Ubuntu с автозапуском

Инструкция для Ubuntu 22.04/24.04. Бот работает через long polling, поэтому
открывать входящие порты на сервере не нужно. Нужен только исходящий HTTPS
до `api.telegram.org` и `api.deepseek.com`.

Есть два варианта:

- **Docker Compose** — рекомендуется: ffmpeg уже внутри образа, изоляция,
  авто-перезапуск контейнера.
- **systemd + venv** — без Docker, через системный сервис.

Оба варианта запускают бота автоматически после перезагрузки сервера и
перезапускают его при падении.

---

## 0. Сначала опубликуйте проект на GitHub

1. На GitHub нажмите **New repository**, задайте имя (например,
   `tg-deepseek-bot`), выберите Public/Private и **не отмечайте**
   `Add a README file`, `.gitignore` и `license` — репозиторий должен быть
   пустым.
2. На компьютере, где лежит проект, подключите репозиторий и отправьте код:

   ```bash
   git remote add origin https://github.com/<USER>/<REPO>.git
   git push -u origin main
   ```

Файл `.env` в репозиторий не попадает — его нужно создать на сервере.

Если репозиторий приватный, на сервере для `git clone` используйте SSH-ключ
или personal access token (PAT). Пароль от аккаунта GitHub для HTTPS не подойдёт.

---

## Вариант A. Docker Compose (рекомендуется)

### 1. Установите Docker и git

```bash
sudo apt update
sudo apt install -y ca-certificates curl git
curl -fsSL https://get.docker.com | sudo sh
sudo systemctl enable --now docker
sudo usermod -aG docker "$USER"
```

Чтобы группа `docker` применилась, выйдите из SSH и зайдите снова (или
выполните `newgrp docker`). Проверьте:

```bash
docker --version
docker compose version
```

### 2. Скачайте проект

```bash
sudo mkdir -p /opt/tg-deepseek-bot
sudo chown "$USER":"$USER" /opt/tg-deepseek-bot
git clone https://github.com/<USER>/<REPO>.git /opt/tg-deepseek-bot
cd /opt/tg-deepseek-bot
```

### 3. Настройте `.env`

```bash
cp .env.example .env
nano .env
chmod 600 .env
```

Обязательно заполните:

```dotenv
TELEGRAM_BOT_TOKEN=123456:AA...
DEEPSEEK_API_KEY=sk-...
```

Остальные параметры можно оставить по умолчанию. Полезно проверить:

- `TRIGGER_MODE=all` — бот комментирует каждый пост канала (комментарии
  пользователей он не обрабатывает);
- `OWNER_IDS=898012957` — ID пользователей через запятую, которым можно
  добавлять бота в группы (когда `ALLOWED_CHAT_IDS` пуст). При добавлении
  кем-то другим бот сразу выходит из группы. Старая переменная `OWNER_ID` с
  одним ID тоже поддерживается. При добавлении от анонимного администратора
  (`GroupAnonymousBot`) бот остаётся, только если кто-то из `OWNER_IDS` найден
  в этой группе;
- `ALLOWED_CHAT_IDS=` — ID разрешённых групп через запятую (узнать командой
  `/id` в группе). Если список задан, бот работает и остаётся только в этих
  группах, а из всех остальных выходит (включая отложенные добавления,
  накопившиеся пока бот был выключен). В указанных группах добавление разрешено
  независимо от того, кто добавил бота. Пусто — разрешены все чаты, но остаться
  можно только при добавлении владельцем или анонимным админом при наличии
  владельца в группе.

### 4. Запустите

```bash
docker compose up -d --build
docker compose logs -f --tail=100
```

В логах должно появиться:

- `Системный промпт загружен`;
- `ffmpeg готов`;
- `Бот @... запущен`;
- `Privacy mode отключён: бот видит все сообщения в группах`.

Если появилось предупреждение `Privacy mode включён`, отключите Group Privacy
в BotFather (`/mybots` → бот → Bot Settings → Group Privacy → Turn off) или
сделайте бота администратором группы. После смены privacy mode при
необходимости удалите и заново добавьте бота в группу.

### 5. Автозапуск

Docker уже включён в автозагрузку (`systemctl enable --now docker`), а у
контейнера стоит `restart: unless-stopped`. Проверить после перезагрузки:

```bash
sudo reboot
# после повторного входа:
cd /opt/tg-deepseek-bot
docker compose ps
```

Контейнер должен быть в состоянии `Up`.

### Управление

```bash
cd /opt/tg-deepseek-bot

docker compose logs -f --tail=100   # логи
docker compose restart              # перезапуск
docker compose down                 # остановить и убрать контейнер
docker compose up -d                # запустить снова
```

Обновление кода:

```bash
cd /opt/tg-deepseek-bot
git pull
docker compose up -d --build
```

После изменения `.env` выполните `docker compose up -d` (именно `up`, чтобы
контейнер пересоздался с новыми переменными; `restart` окружение не обновляет).

Системный промпт лежит в `system_prompt.txt` и смонтирован в контейнер. Бот
перечитывает его при изменении. Если редактор сохраняет файл через замену
inode и контейнер не увидел изменение — выполните `docker compose restart`.

---

## Вариант B. systemd + venv (без Docker)

### 1. Установите пакеты

```bash
sudo apt update
sudo apt install -y python3 python3-venv python3-pip ffmpeg git
```

### 2. Создайте системного пользователя и скачайте проект

```bash
sudo useradd --system --user-group --home-dir /opt/tg-deepseek-bot \
  --shell /usr/sbin/nologin tgbot
sudo mkdir -p /opt/tg-deepseek-bot
sudo chown tgbot:tgbot /opt/tg-deepseek-bot
sudo -u tgbot git clone https://github.com/<USER>/<REPO>.git /opt/tg-deepseek-bot
```

Если пользователь `tgbot` уже существует, шаг с `useradd` пропустите.

### 3. Настройте `.env`

```bash
cd /opt/tg-deepseek-bot
sudo cp .env.example .env
sudo nano .env
sudo chown tgbot:tgbot .env
sudo chmod 600 .env
```

Заполните `TELEGRAM_BOT_TOKEN` и `DEEPSEEK_API_KEY`. Остальное — по желанию.

### 4. Создайте виртуальное окружение и установите зависимости

```bash
sudo -u tgbot python3 -m venv /opt/tg-deepseek-bot/.venv
sudo -u tgbot /opt/tg-deepseek-bot/.venv/bin/pip install --upgrade pip
sudo -u tgbot /opt/tg-deepseek-bot/.venv/bin/pip install -r /opt/tg-deepseek-bot/requirements.txt
```

### 5. Установите systemd-сервис и включите автозапуск

```bash
sudo cp /opt/tg-deepseek-bot/deploy/tg-deepseek-bot.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now tg-deepseek-bot
sudo systemctl status tg-deepseek-bot --no-pager
journalctl -u tg-deepseek-bot -f
```

`enable --now` одновременно включает автозапуск при загрузке и запускает
сервис сейчас. В юните заданы `Restart=always` и `RestartSec=5` — при падении
бот поднимется сам.

Проверка автозапуска:

```bash
systemctl is-enabled tg-deepseek-bot
```

Должно вывести `enabled`. Можно проверить перезагрузкой:

```bash
sudo reboot
# после входа:
systemctl status tg-deepseek-bot --no-pager
```

### Управление

```bash
sudo systemctl restart tg-deepseek-bot          # перезапуск
sudo systemctl stop tg-deepseek-bot             # остановить
sudo systemctl start tg-deepseek-bot            # запустить
sudo systemctl disable --now tg-deepseek-bot    # выключить автозапуск и остановить
journalctl -u tg-deepseek-bot -f                # логи
journalctl -u tg-deepseek-bot -n 100 --no-pager # последние 100 строк
```

Обновление кода:

```bash
sudo -u tgbot git -C /opt/tg-deepseek-bot pull
sudo -u tgbot /opt/tg-deepseek-bot/.venv/bin/pip install -r /opt/tg-deepseek-bot/requirements.txt
sudo systemctl restart tg-deepseek-bot
```

После изменения `/opt/tg-deepseek-bot/.env` перезапустите сервис:

```bash
sudo systemctl restart tg-deepseek-bot
```

---

## Проверка работы бота

1. Убедитесь, что бот добавлен именно в **группу обсуждений** канала. Если
   задан `ALLOWED_CHAT_IDS`, ID этой группы должен быть в списке; если список
   пуст — бота должен добавить владелец из `OWNER_IDS` (или анонимный админ при
   наличии владельца в группе), иначе бот выйдет из группы.
2. Опубликуйте новый пост в канале. В логах должны появиться строки
   `Входящее от канала/анонимно...` и `Пост канала принят...`, затем ответ
   DeepSeek. Бот оставит комментарий под постом.
3. Комментарий пользователя под постом бот обрабатывать **не должен** — в
   логах будет `Пропуск комментария: бот отвечает только на посты канала`.
4. Если добавить бота в другую группу:
   - при заданном `ALLOWED_CHAT_IDS` и отсутствии этой группы в списке бот
     должен выйти из неё (в логах — `не входит в ALLOWED_CHAT_IDS`, `Бот вышел
     из группы`);
   - при пустом `ALLOWED_CHAT_IDS` и добавлении с аккаунта не из `OWNER_IDS`
     бот выходит; при добавлении владельцем остаётся; при добавлении анонимным
     администратором остаётся, только если владелец найден в группе.
5. Проверьте выход после простоя: остановите бота, добавьте его в неразрешённую
   группу, запустите снова. Накопившееся обновление `my_chat_member` должно
   обработаться при старте, и бот выйдет из этой группы.

Если бот молчит:

- проверьте доступность Telegram с сервера:

  ```bash
  curl -sS -o /dev/null -w '%{http_code}\n' --max-time 15 https://api.telegram.org
  ```

  Должен вернуться HTTP-код (например, `302` или `404`), а не ошибка таймаута.
  Если таймаут — нужен VPN/прокси на сервере;
- проверьте, что в логах есть `Privacy mode отключён` или бот является
  администратором группы;
- проверьте `TRIGGER_MODE`, `OWNER_IDS` и `ALLOWED_CHAT_IDS` в `.env`;
- убедитесь, что не запущено два экземпляра бота одновременно (ошибка
  `TelegramConflictError` / `terminated by other getUpdates request` означает
  второй запущенный экземпляр).

## Если Telegram доступен только через VPN на сервере

Бот должен иметь сетевой доступ к `api.telegram.org`. Если VPN/AmneziaWG
поднимается на самом сервере, включите его автозапуск и убедитесь, что он
стартует раньше бота:

- для systemd добавьте VPN-сервис в `After=` юнита
  `/etc/systemd/system/tg-deepseek-bot.service`, например:

  ```ini
  [Unit]
  After=network-online.target wg-quick@wg0.service
  Wants=network-online.target wg-quick@wg0.service
  ```

  (имя VPN-сервиса замените на своё), затем
  `sudo systemctl daemon-reload && sudo systemctl restart tg-deepseek-bot`;

- для Docker проще поднимать VPN на уровне хоста/роутера с автозапуском.
  Если VPN работает как systemd-сервис, добавьте его в зависимости
  `docker.service` через `sudo systemctl edit docker`:

  ```ini
  [Unit]
  After=wg-quick@wg0.service
  Wants=wg-quick@wg0.service
  ```

  После изменения: `sudo systemctl daemon-reload && sudo systemctl restart docker`.

Сам бот при старте повторяет попытки подключиться к Telegram каждые несколько
секунд, поэтому короткая задержка готовности сети ему не страшна.
