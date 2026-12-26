import os
import secrets
from dataclasses import dataclass, field

def flag(name, default="false"):
    return os.getenv(name, default).lower() in ("1", "true", "yes", "on")

@dataclass
class Settings:
    db_path: str = field(default_factory=lambda: os.getenv("DB_PATH", "data/tomato.sqlite"))
    jwt_secret: str = field(default_factory=lambda: os.getenv("JWT_SECRET") or secrets.token_urlsafe(48))
    webhook_secret: str = field(default_factory=lambda: os.getenv("PAYMENT_WEBHOOK_SECRET", "whsec_aiopen_r2_test"))
    eval_enabled: bool = field(default_factory=lambda: flag("ENABLE_EVAL_ACTORS") or flag("ENABLE_EVAL"))
    admin_key: str = field(default_factory=lambda: os.getenv("ADMIN_BOOTSTRAP_KEY", ""))
    dispatch_radius_km: float = field(default_factory=lambda: float(os.getenv("DISPATCH_RADIUS_KM", "10")))
    offer_ttl: float = 30.0
    offline_after: float = 60.0
    worker_poll: float = .15
    retry_delay: float = 2.0
    webhook_tolerance: int = 300
    sse_poll: float = .3
    order_rate_limit: int = field(default_factory=lambda: int(os.getenv("ORDER_RATE_LIMIT", "600")))
    location_rate_limit: int = field(default_factory=lambda: int(os.getenv("LOCATION_RATE_LIMIT", "180")))
    support_rate_limit: int = field(default_factory=lambda: int(os.getenv("SUPPORT_RATE_LIMIT", "30")))
    ai_key: str = field(default_factory=lambda: os.getenv("OPENAI_API_KEY", ""))
    ai_model: str = field(default_factory=lambda: os.getenv("OPENAI_MODEL", "gpt-4o-mini"))
    ai_base_url: str = field(default_factory=lambda: os.getenv("OPENAI_BASE_URL", "https://api.openai.com/v1"))
