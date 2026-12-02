from ipaddress import IPv6Address
from pathlib import Path

from pydantic import AliasChoices, Field, SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    bot_token: SecretStr
    admin_ids: list[int]
    bot_public_url: str | None = None
    support_public_url: str = "https://t.me/AegisVPNsupportBot"
    premium_bot_url: str = "https://t.me/PremiumBot"
    subscription_public_base_url: str | None = None
    subscription_notice: str = ""
    # Optional XHTTP subscription addresses keyed by server ID. Server.host
    # stays the operational address for probes and non-XHTTP protocols.
    xhttp_subscription_ipv6: dict[int, IPv6Address] = Field(default_factory=dict)
    # Temporary direct XHTTP replacements: published location ID -> hidden node ID.
    # The original location retains its label, CDN resources and preferences.
    xhttp_subscription_nodes: dict[int, int] = Field(default_factory=dict)

    bot_domain: str | None = None
    public_base_url: str | None = None
    # Where the public website lives — the apex domain only (the Telegram Login
    # Widget works on the ONE domain registered via BotFather). Used as the
    # return/failure URL a payment provider sends the payer back to.
    site_public_url: str = "https://aegisvpn.org"
    telegram_mode: str = "webhook"

    database_url: str | None = None
    db_host: str = "db"
    db_port: int = 5432
    db_user: str = "postgres"
    db_pass: SecretStr | None = None
    db_name: str = "aegis"
    db_echo: bool = False
    auto_init_db: bool = False
    sqlite_path: str = "/data/aegis.db"

    webhook_path: str = "/webhook"
    webapp_host: str = "127.0.0.1"  # Caddy proxies to it; never expose directly
    webapp_port: int = 8080

    # Platega (СБП / RUB acquiring). Credentials come from the merchant dashboard
    # (Настройки проекта). Both must be set for the СБП button to go live; until
    # then the button stays "Скоро". The secret NEVER lives in the repo — it is
    # provided via the PLATEGA_SECRET env var on the server only.
    platega_merchant_id: str | None = None
    platega_secret: SecretStr | None = None
    platega_base_url: str = "https://app.platega.io"
    platega_callback_path: str = "/payment/platega/callback"

    site_title: str = "Aegis VPN"
    site_description: str = "Simple VPN landing page and subscription endpoint"
    subscription_title: str = "AegisVPN"
    subscription_update_interval_hours: int = 1
    # "Автовыбор" health checks go to a per-node load probe (lb_probe_host is
    # answered by each node's own Xray, never resolved in DNS) instead of a
    # public URL. Enable only once every node in the fleet serves the probe:
    # a node without it fails the check and drops out of auto-select.
    autoselect_load_probe: bool = False
    lb_probe_host: str = "lb.aegisvpn.org"

    bootstrap_plans_json: str = ""
    # Server bootstrapping reads a co-located Agent's persistent env and writes a
    # Server row. Control-only hosts can retain a stale /vpn-data volume after a
    # topology migration, so this destructive discovery must be explicitly on.
    bootstrap_server_enabled: bool = False
    bootstrap_server_name: str = "Main"
    bootstrap_server_flag: str = "VPN"
    bootstrap_server_agent_env: str = "/vpn-data/agent.env"
    bootstrap_server_agent_url: str = "http://127.0.0.1:8444"
    bootstrap_server_wait_seconds: int = 30
    bootstrap_server_subscription_group: str = "safe"

    log_level: str = "INFO"

    # Outbound node control plane. Caddy validates mTLS and injects a second
    # shared secret on its loopback request so public clients cannot spoof the
    # validated certificate fingerprint header.
    node_control_proxy_secret: SecretStr | None = None
    node_control_proxy_secret_file: str = "/control/proxy-secret"
    node_control_long_poll_seconds: float = 25.0
    node_control_poll_interval_seconds: float = 1.0
    node_control_heartbeat_seconds: float = 30.0
    node_control_health_max_age_seconds: float = 120.0
    node_control_page_size: int = 500
    node_control_max_telemetry_bytes: int = 1_048_576
    # Root-owned Caddy certificate export. The API can only read it and only
    # returns it to a fully authenticated, Hy2-enabled node.
    node_hy2_certificate_dir: str = "/control/hy2-cert"
    # Same export, for each node's CDN origin hostname: node-<id>/{cert.pem,
    # key.pem,hostname}. A wildcard for the origin domain may be shared.
    node_cdn_certificate_dir: str = "/control/cdn-cert"
    # Reachability check of every CDN resource (origin answering through it).
    cdn_check_interval_minutes: int = 10
    # Telegram ids that see preview locations: nodes marked preview_only (in
    # their subscription and the bot, never on the site) and preview-only CDN
    # resources as "<location> | WL" entries reachable only through the CDN,
    # so a new location or path can be tried before everyone gets it.
    # CDN_WL_PREVIEW_TG_IDS is the older name, still read.
    preview_tg_ids: list[int] = Field(
        default_factory=list,
        validation_alias=AliasChoices("PREVIEW_TG_IDS", "CDN_WL_PREVIEW_TG_IDS"),
    )
    # What a CDN charges per GB it delivers (Beget: 0.6 RUB of outgoing
    # traffic, i.e. what subscribers download), for the admin cost estimate.
    cdn_price_rub_per_gb: float = 0.6

    # Default simultaneous source/session limit per user, mirroring the node default
    # (agent CONN_LIMIT). Shown in the admin card when a user has no override.
    default_conn_limit: int = 5

    # Disaster-recovery backup. Production stores only the offline recovery
    # public key; the private key must never be copied to the VPS.
    backup_enabled: bool = True
    backup_hour: int = 4  # UTC hour for the daily backup
    backup_keep: int = 7  # local rotated copies kept under /data/backups
    backup_dir: str = "/data/backups"
    backup_public_key_file: str = "/control/backup-public-key.pem"

    # Offline GeoIP (DB-IP City Lite) for the "added from" location on devices.
    # Downloaded into the persistent /data volume on first boot, refreshed monthly.
    geoip_enabled: bool = True
    geoip_db_path: str = "/data/geoip/dbip-city-lite.mmdb"

    @property
    def platega_enabled(self) -> bool:
        return bool(self.platega_merchant_id and self.platega_secret)

    @property
    def effective_node_control_proxy_secret(self) -> SecretStr | None:
        if self.node_control_proxy_secret is not None:
            return self.node_control_proxy_secret
        try:
            value = Path(self.node_control_proxy_secret_file).read_text().strip()
        except OSError:
            return None
        return SecretStr(value) if value else None

    @property
    def db_url(self) -> str:
        if self.database_url:
            return self.database_url

        if self.db_pass is None:
            return f"sqlite+aiosqlite:///{self.sqlite_path}"

        return f"postgresql+asyncpg://{self.db_user}:{self.db_pass.get_secret_value()}@{self.db_host}:{self.db_port}/{self.db_name}"

    @property
    def base_url(self) -> str:
        if self.public_base_url:
            return self.public_base_url.rstrip("/")

        if self.bot_domain:
            domain = self.bot_domain.rstrip("/")
            if domain.startswith(("http://", "https://")):
                return domain
            return f"https://{domain}"

        return f"http://127.0.0.1:{self.webapp_port}"

    @property
    def subscription_base_url(self) -> str:
        if self.subscription_public_base_url:
            return self.subscription_public_base_url.rstrip("/")
        return self.base_url

    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")


settings = Settings()  # type: ignore
