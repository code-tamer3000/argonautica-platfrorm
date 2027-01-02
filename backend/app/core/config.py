"""Настройки приложения из окружения (pydantic-settings).

Единственный источник конфигурации. Значения берутся из переменных окружения
(см. `.env.example`). Секреты — только в `.env` (в .gitignore), никогда в git.
"""
from functools import lru_cache

from pydantic import model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        # Ищем .env и в корне репо, и в backend/ (порядок: позже -> приоритетнее).
        # Реальные переменные окружения всё равно перекрывают файл.
        env_file=("../.env", ".env"),
        env_file_encoding="utf-8",
        extra="ignore",
        case_sensitive=False,
    )

    # --- Postgres ---
    # asyncpg-драйвер: postgresql+asyncpg://user:pass@host:5432/db
    database_url: str

    # --- Redis ---
    redis_url: str

    # --- MinIO (S3-совместимо) ---
    # minio_endpoint — внутренний адрес (docker-сеть), для server-side вызовов.
    minio_endpoint: str
    # minio_public_endpoint — адрес для браузера (presigned URL); пусто -> = minio_endpoint.
    minio_public_endpoint: str = ""
    minio_root_user: str
    minio_root_password: str
    minio_bucket_media: str = "chat-media"
    minio_bucket_kb: str = "kb-media"
    # Максимальный размер загружаемого файла (байты). Проверяется до выдачи
    # presigned-PUT и перепроверяется по факту (HEAD объекта) при подтверждении.
    # Высокий потолок под видео в БЗ; остаётся как страховка от заливки, забивающей
    # диск. При необходимости переопределяется через .env (MEDIA_MAX_UPLOAD_BYTES).
    media_max_upload_bytes: int = 5_368_709_120  # 5 ГБ
    # Общий потолок для kind='audio': и голосовые сообщения чата, и аудио-материалы
    # в БЗ (лекции, записи в m4a/mp3) — держим отдельно от видео-лимита.
    media_max_audio_bytes: int = 209_715_200  # 200 МБ

    # Scoped tariff UI is enabled on staging and during the coordinated cutover.
    expedition_plan_admin_enabled: bool = False
    expedition_enrollment_enabled: bool = False
    expedition_communications_enabled: bool = False

    # --- Intake-бот: ссылка «Забыли пароль?» на экране логина (ARG-167) ---
    # Username бота без @ (например, argonautica_intake_bot). Пусто -> ссылка на логине
    # не показывается: бот другого контура (стенд/локалка) не должен вести в прод-бота.
    telegram_intake_bot_username: str = ""

    # --- Серверный транскод видео (docs/FILES.md «Транскод видео») ---
    # Гардрейлы против «залили гигабайтный/часовой ролик → ffmpeg висит и жрёт ядра».
    # Источник длиннее/тяжелее лимита или превысивший хардовый таймаут ffmpeg → джоба
    # считается упавшей (после ретраев — status='failed', оригинал остаётся скачиваемым).
    # Потолки исходника. Меняя длительность, ОБЯЗАТЕЛЬНО пересчитывай таймауты ниже:
    # иначе длинное видео пройдёт гардрейл и упрётся в таймаут ffmpeg — та же ошибка
    # для пользователя, только позже и дороже.
    transcode_max_source_bytes: int = 4_294_967_296  # 4 ГБ (3 ч видео не влезали в 2 ГБ)
    transcode_max_duration_seconds: int = 10800  # 3 часа (лекции длиннее часа — норма)
    # Замер на этом сервере (4 vCPU): libx264 veryfast 720p ≈ 11.7x реалтайма на
    # синтетике, на реальном материале закладываем ~3x → 3 ч видео ≈ 60 мин работы.
    # 90 мин даёт двукратный запас к худшему случаю.
    transcode_ffmpeg_timeout_seconds: int = 5400  # 90 мин на один прогон ffmpeg
    transcode_max_attempts: int = 3  # 1 попытка + 2 ретрая (спека: «2 retries»)
    # Reclaim-on-timeout: если воркер забрал джобу и не закрыл её за столько секунд
    # (упал/завис), другой воркер её переберёт. ОБЯЗАН быть заметно больше
    # transcode_ffmpeg_timeout_seconds + скачивание/заливка, иначе джобу перехватят
    # у ЖИВОГО воркера в разгар кодирования и работа продублируется.
    transcode_claim_timeout_seconds: int = 7200  # 2 ч (ffmpeg 90 мин + запас на I/O)

    # --- JWT ---
    jwt_secret: str
    jwt_algorithm: str = "HS256"
    jwt_access_ttl_minutes: int = 15
    jwt_refresh_ttl_days: int = 30

    # --- Задачи ---
    # «Горит» дедлайн, если до него осталось не больше стольких дней (считается на
    # чтение). Переопределяется через TASK_DEADLINE_SOON_DAYS в .env.
    task_deadline_soon_days: int = 2

    # --- Rate limiting (§6.6) ---
    # Эфемерные счётчики в Redis. Выключатель — для тестов/инцидентов.
    rate_limit_enabled: bool = True
    rate_limit_login_per_minute: int = 10  # на IP — анти-брутфорс/DoS на /login
    rate_limit_send_per_minute: int = 60  # на юзера — отправка сообщений
    rate_limit_upload_per_minute: int = 30  # на юзера — запросы presigned-загрузки

    # --- Web Push (VAPID) ---
    # Нативные push-уведомления (браузер/установленная PWA) через стандарт Web Push.
    # Пара ключей VAPID — из окружения (сгенерировать один раз, см. docs/NOTIFICATIONS.md).
    # Публичный ключ отдаём фронту (GET /api/push/vapid-key); приватный — секрет в .env.
    # Пусто → push-слой выключен (endpoint'ы отвечают 503, генерация push молча пропускается),
    # чтобы dev/тесты работали без ключей.
    vapid_public_key: str = ""
    vapid_private_key: str = ""
    # `sub` в JWT для push-сервисов: mailto:/https:-контакт админа платформы.
    vapid_subject: str = "mailto:admin@argonautica.app"

    @property
    def push_enabled(self) -> bool:
        return bool(self.vapid_public_key and self.vapid_private_key)

    # --- Метрики производительности медиа (docs/FILES.md «Сбор метрик») ---
    # Измерительный слой: клиент шлёт тайминги шагов upload/download на
    # POST /api/metrics/media, бэкенд пишет их JSON-строкой в лог и копит агрегаты
    # (перцентили) в Redis. Выключатель — на случай, когда сбор больше не нужен:
    # при False приём метрик отвечает 204 и ничего не пишет. Инструментация
    # confirm_upload (head_object/thumbnail) на флаг не смотрит — она дешёвая.
    media_metrics_enabled: bool = True
    # TTL агрегатов метрик в Redis (сутки): скользящее окно наблюдения.
    media_metrics_ttl_seconds: int = 86_400

    # --- Метрики HTTP (docs/API_CONVENTIONS.md «Наблюдаемость») ---
    # Время ответа и статусы по шаблонам роутов + структурный лог со сквозным
    # request_id. Собирает ObservabilityMiddleware; при False middleware остаётся
    # в цепочке (request_id продолжает выдаваться), но в Redis ничего не пишется.
    http_metrics_enabled: bool = True
    http_metrics_ttl_seconds: int = 86_400

    # --- Снимок инфраструктуры (GET /api/metrics/system) ---
    # Путь, по которому меряем свободное место. Том MinIO (minio_data) в бэкенд-контейнер
    # не смонтирован, но лежит на той же файловой системе docker-хоста — свободное место
    # общее, поэтому дефолт `/` даёт верную картину «сколько осталось всем». Если медиа
    # когда-нибудь уедет на отдельный диск, путь переопределяется METRICS_DISK_PATH.
    metrics_disk_path: str = "/"

    # --- Клиентские метрики RUM (docs/FRONTEND.md «Клиентский RUM») ---
    # Браузер шлёт на POST /api/metrics/client трейс загрузки приложения
    # (Navigation Timing + LCP), трейс открытия комнаты, сумму скачанных байт по
    # типам медиа и упавшие экраны. При False приём отвечает 204 и ничего не пишет.
    client_metrics_enabled: bool = True
    client_metrics_ttl_seconds: int = 86_400
    # Сколько последних клиентских ошибок держать в Redis для свода (кольцевой буфер).
    client_errors_keep: int = 50

    @model_validator(mode="after")
    def _default_public_endpoint(self) -> "Settings":
        # Браузеру нужен публичный адрес MinIO (напр. localhost:9000), а не
        # внутреннее docker-имя (minio:9000). Если не задан — берём внутренний.
        if not self.minio_public_endpoint:
            self.minio_public_endpoint = self.minio_endpoint
        return self


@lru_cache
def get_settings() -> Settings:
    # Значения обязательных полей приходят из окружения / .env.
    return Settings()


settings = get_settings()
