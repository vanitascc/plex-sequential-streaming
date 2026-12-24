"""Configuration, read from environment variables (see config.env.example)."""
import os
import secrets
from dataclasses import dataclass, field


def _bool(v: str | None, default: bool = False) -> bool:
    if v is None:
        return default
    return v.strip().lower() in ("1", "true", "yes", "on")


@dataclass
class Config:
    host: str = "0.0.0.0"
    port: int = 8282
    auth: str = "plex"          # plex = Sign in with Plex (+ optional backup password) | password = password only
    password: str = ""          # backup/alternative password login. Empty = disabled.
    plex_url: str = "http://127.0.0.1:32400"
    plex_allow: str = "shared"  # shared = anyone with access to your Plex server | owner = only you
    secret: str = ""            # HMAC secret for stream-link tokens
    data_dir: str = "/var/lib/plex-sequential-streaming"

    qbit_url: str = "https://localhost:8080"
    qbit_user: str = ""
    qbit_pass: str = ""
    qbit_verify_tls: bool = False

    # container path -> host path, e.g. {"/downloads": "/mnt/storage/torrents"}
    path_map: dict[str, str] = field(default_factory=dict)

    radarr_url: str = ""
    radarr_key: str = ""
    sonarr_url: str = ""
    sonarr_key: str = ""

    hwaccel: str = "auto"       # auto | vaapi | none
    vaapi_device: str = "/dev/dri/renderD128"
    max_sessions: int = 3

    @classmethod
    def from_env(cls) -> "Config":
        e = os.environ.get
        pm = {}
        for pair in (e("PSS_PATH_MAP") or "").split(";"):
            if "=" in pair:
                src, dst = pair.split("=", 1)
                pm[src.rstrip("/")] = dst.rstrip("/")
        return cls(
            host=e("PSS_HOST", "0.0.0.0"),
            port=int(e("PSS_PORT", "8282")),
            auth=e("PSS_AUTH", "plex").strip().lower(),
            password=e("PSS_PASSWORD", ""),
            plex_url=e("PSS_PLEX_URL", "http://127.0.0.1:32400"),
            plex_allow=e("PSS_PLEX_ALLOW", "shared").strip().lower(),
            secret=e("PSS_SECRET") or secrets.token_hex(32),
            data_dir=e("PSS_DATA_DIR", "/var/lib/plex-sequential-streaming"),
            qbit_url=e("QBIT_URL", "https://localhost:8080").rstrip("/"),
            qbit_user=e("QBIT_USER", ""),
            qbit_pass=e("QBIT_PASS", ""),
            qbit_verify_tls=_bool(e("QBIT_VERIFY_TLS"), False),
            path_map=pm,
            radarr_url=(e("RADARR_URL") or "").rstrip("/"),
            radarr_key=e("RADARR_KEY", ""),
            sonarr_url=(e("SONARR_URL") or "").rstrip("/"),
            sonarr_key=e("SONARR_KEY", ""),
            hwaccel=e("PSS_HWACCEL", "auto"),
            vaapi_device=e("PSS_VAAPI_DEVICE", "/dev/dri/renderD128"),
            max_sessions=int(e("PSS_MAX_SESSIONS", "3")),
        )

    def map_path(self, p: str) -> str:
        """Translate a path as qBittorrent sees it (inside its container) to a host path."""
        p = p.rstrip("/") if p != "/" else p
        for src, dst in sorted(self.path_map.items(), key=lambda kv: -len(kv[0])):
            if p == src or p.startswith(src + "/"):
                return dst + p[len(src):]
        return p
