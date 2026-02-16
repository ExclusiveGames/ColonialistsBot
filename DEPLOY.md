# Инструкция по деплою бота на Railway через GitHub

## Быстрый старт

### 1. Подготовка GitHub репозитория

1. Создайте новый репозиторий на GitHub
2. Инициализируйте git в локальной папке проекта:
```bash
cd c:\Users\UpGrade\AndroidStudioProjects\TG_bot
git init
git add .
git commit -m "Initial commit"
git branch -M main
git remote add origin https://github.com/ваш-username/ваш-репозиторий.git
git push -u origin main
```

⚠️ **Важно**: Убедитесь, что файл `Token.txt` НЕ попал в репозиторий (он должен быть в `.gitignore`)

### 2. Настройка Railway

1. Зайдите на [railway.app](https://railway.app)
2. Войдите через GitHub аккаунт
3. Нажмите **"New Project"**
4. Выберите **"Deploy from GitHub repo"**
5. Выберите ваш репозиторий
6. Railway автоматически определит Python проект и начнет деплой

### 3. Настройка переменных окружения

1. В проекте Railway откройте вкладку **"Variables"**
2. Нажмите **"New Variable"**
3. Добавьте:
   - **Name**: `BOT_TOKEN`
   - **Value**: ваш токен бота от @BotFather
4. Нажмите **"Add"**

### 4. Проверка деплоя

1. Railway автоматически запустит деплой
2. Дождитесь завершения деплоя (статус станет "Active")
3. Проверьте логи в Railway (вкладка "Deployments" → выберите деплой → "View Logs")
4. Бот должен запуститься и начать отвечать на команды

## Автоматический деплой через GitHub Actions (опционально)

Если вы хотите автоматически обновлять бота при каждом push в main:

### Шаг 1: Получите Railway Token

1. В Railway зайдите в **Account Settings** → **Tokens**
2. Нажмите **"New Token"**
3. Скопируйте токен (он показывается только один раз!)

### Шаг 2: Получите Service ID

1. В проекте Railway откройте **Settings**
2. Найдите **Service ID** и скопируйте его

### Шаг 3: Добавьте секреты в GitHub

1. Зайдите в ваш репозиторий на GitHub
2. Откройте **Settings** → **Secrets and variables** → **Actions**
3. Нажмите **"New repository secret"**
4. Добавьте два секрета:
   - **Name**: `RAILWAY_TOKEN`, **Value**: ваш Railway токен
   - **Name**: `RAILWAY_SERVICE_ID`, **Value**: ваш Service ID

### Шаг 4: Проверка

Теперь при каждом push в ветку `main` или `master` бот автоматически обновится на Railway!

## Альтернативные платформы

### Render.com

1. Зайдите на [render.com](https://render.com)
2. Создайте новый **Web Service**
3. Подключите GitHub репозиторий
4. Настройки:
   - **Build Command**: `pip install -r requirements.txt`
   - **Start Command**: `python bot.py`
   - **Environment Variables**: `BOT_TOKEN` = ваш токен

### VPS (Ubuntu/Debian)

1. Подключитесь к серверу по SSH
2. Установите Python и зависимости:
```bash
sudo apt update
sudo apt install python3 python3-pip git
git clone https://github.com/ваш-username/ваш-репозиторий.git
cd ваш-репозиторий
pip3 install -r requirements.txt
```

3. Создайте systemd сервис `/etc/systemd/system/telegram-bot.service`:
```ini
[Unit]
Description=Telegram Bot
After=network.target

[Service]
Type=simple
User=ваш-пользователь
WorkingDirectory=/path/to/ваш-репозиторий
Environment="BOT_TOKEN=ваш_токен"
ExecStart=/usr/bin/python3 bot.py
Restart=always

[Install]
WantedBy=multi-user.target
```

4. Запустите сервис:
```bash
sudo systemctl daemon-reload
sudo systemctl enable telegram-bot
sudo systemctl start telegram-bot
```

## Мониторинг и логи

### Railway
- Логи доступны в разделе **Deployments** → выберите деплой → **View Logs**
- Можно настроить уведомления в **Settings** → **Notifications**

### Проверка работы бота
- Отправьте команду `/start` боту в Telegram
- Если бот отвечает - всё работает!

## Решение проблем

### Бот не отвечает
1. Проверьте логи в Railway
2. Убедитесь, что переменная `BOT_TOKEN` установлена правильно
3. Проверьте, что токен действителен

### Ошибки при деплое
1. Проверьте, что все файлы закоммичены
2. Убедитесь, что `requirements.txt` содержит все зависимости
3. Проверьте логи деплоя в Railway

### База данных не сохраняется
- Railway может перезапускать контейнер, что приведет к потере данных
- Рассмотрите использование внешней БД (PostgreSQL) или периодическое резервное копирование

## Обновление бота

### Через Railway (автоматически)
- Просто сделайте `git push` в main ветку
- Railway автоматически обновит бота

### Вручную
1. В Railway откройте проект
2. Нажмите **"Redeploy"** в последнем деплое

## Резервное копирование

Рекомендуется периодически делать резервные копии базы данных:
1. Скачайте файл `ratings.db` через Railway CLI или веб-интерфейс
2. Сохраните в безопасном месте
