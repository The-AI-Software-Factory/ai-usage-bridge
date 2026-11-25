"""Claude (Pro/Max): uso de las ventanas de 5 h y semanal.

Usa el endpoint interno que consulta Claude Code, con el token OAuth que Claude
Code guarda en %USERPROFILE%\\.claude\\.credentials.json. No es una API pública.

Solo lectura: el servicio nunca renueva ni escribe ese token. Lo renueva Claude
Code cuando lo usás (o desde "Renovar Claude" en la bandeja), así no compite con
Claude Code y respeta la política de Anthropic sobre credenciales de suscripción.
"""

from __future__ import annotations

import datetime as dt
import json
import os
import time
from pathlib import Path

from ..util import iso, now_utc, num, parse_time, pct
from .base import (
    COMMON_ENTITIES,
    CredentialsMissing,
    Provider,
    ProviderError,
    TokenExpired,
    check_response,
    pct_entity,
    ts_entity,
)

USAGE_URL = "https://api.anthropic.com/api/oauth/usage"
RENEW_HINT = "abrí Claude Code (o 'Renovar Claude' en la bandeja) para que lo renueve"
RELOGIN_HINT = "ejecutá 'claude' y luego '/login' (o 'Renovar Claude' en la bandeja)"


class ClaudeProvider(Provider):
    key = "claude"
    name = "AI Claude"
    model = "Claude (Pro/Max)"
    default_interval = 300
    windows = [
        ("h5_used", "h5_reset"),
        ("week_used", "week_reset"),
        ("week_opus_used", "week_opus_reset"),
        ("week_sonnet_used", "week_sonnet_reset"),
    ]
    entities = [
        pct_entity("h5_used", "Uso 5h", "mdi:timer-sand"),
        ts_entity("h5_reset", "Reset 5h"),
        pct_entity("week_used", "Uso semanal", "mdi:calendar-week"),
        ts_entity("week_reset", "Reset semanal"),
        pct_entity("week_opus_used", "Uso semanal Opus"),
        ts_entity("week_opus_reset", "Reset semanal Opus"),
        pct_entity("week_sonnet_used", "Uso semanal Sonnet"),
        ts_entity("week_sonnet_reset", "Reset semanal Sonnet"),
        {"key": "extra_used", "name": "Créditos extra usados", "state_class": "measurement", "icon": "mdi:cash-plus"},
        ts_entity("login_expires", "Vence el login", "mdi:account-clock"),
        {"key": "login_days_left", "name": "Días de login", "unit": "d", "state_class": "measurement",
         "icon": "mdi:calendar-alert"},
        *COMMON_ENTITIES,
    ]

    def __init__(self, cfg: dict, http):
        super().__init__(cfg, http)
        self._login_expires: dt.datetime | None = None

    @property
    def path(self) -> Path:
        return Path(os.path.expandvars(self.cfg.get("credentials_path", "")))

    def _read_oauth(self) -> dict:
        """Lee el login de Claude Code (nunca lo modifica)."""
        if not self.path.is_file():
            self._login_expires = None
            raise CredentialsMissing(f"No existe {self.path}. ¿Claude Code está instalado y logueado?")
        data = json.loads(self.path.read_text(encoding="utf-8"))
        oauth = data.get("claudeAiOauth") or {}
        # Vencimiento del login completo (Claude Code avisa 3 días antes).
        self._login_expires = parse_time(oauth.get("refreshTokenExpiresAt"))
        return oauth

    def overlay(self) -> dict:
        """Datos que se publican aunque la lectura de uso falle."""
        if self._login_expires is None:
            return {"login_expires": None, "login_days_left": None}
        days = (self._login_expires - now_utc()).total_seconds() / 86400
        return {"login_expires": iso(self._login_expires), "login_days_left": round(max(days, 0.0), 1)}

    def fetch_raw(self) -> dict:
        oauth = self._read_oauth()
        now = time.time()
        if self._login_expires is not None and self._login_expires.timestamp() <= now:
            raise TokenExpired(
                f"El login de Claude Code venció el {self._login_expires.astimezone():%d/%m %H:%M}: {RELOGIN_HINT}"
            )
        token = oauth.get("accessToken")
        if not token:
            raise TokenExpired(f"Claude Code no tiene una sesión iniciada: {RELOGIN_HINT}")
        expires = parse_time(oauth.get("expiresAt"))
        if expires is not None and expires.timestamp() < now + 60:
            raise TokenExpired(f"El token de Claude Code venció ({expires.astimezone():%d/%m %H:%M}): {RENEW_HINT}")
        resp = self.http.get(
            USAGE_URL,
            headers={
                "Authorization": f"Bearer {token}",
                "anthropic-beta": "oauth-2025-04-20",
                "Accept": "application/json",
                "User-Agent": self.cfg.get("user_agent", "ai-usage-bridge/1.0"),
            },
            timeout=self.timeout,
        )
        if resp.status_code == 401:
            raise TokenExpired(f"Claude rechazó el token de Claude Code: {RENEW_HINT}")
        usage = check_response(resp, "Claude")
        return {
            "usage": usage,
            "subscriptionType": oauth.get("subscriptionType"),
            "rateLimitTier": oauth.get("rateLimitTier"),
        }

    def parse(self, raw: dict) -> dict:
        usage = raw.get("usage") or {}
        if not isinstance(usage, dict):
            raise ProviderError("Claude: formato de uso inesperado")
        state = self.empty_state()

        def window(name: str) -> tuple[float | None, str | None]:
            w = usage.get(name)
            if not isinstance(w, dict):
                return None, None
            return pct(w.get("utilization")), iso(parse_time(w.get("resets_at")))

        state["h5_used"], state["h5_reset"] = window("five_hour")
        state["week_used"], state["week_reset"] = window("seven_day")
        state["week_opus_used"], state["week_opus_reset"] = window("seven_day_opus")
        state["week_sonnet_used"], state["week_sonnet_reset"] = window("seven_day_sonnet")

        extra = usage.get("extra_usage") or {}
        if isinstance(extra, dict) and extra.get("is_enabled"):
            state["extra_used"] = num(extra.get("used_credits"))

        # Ventanas semanales por modelo que no tengan entidad propia (p. ej. modelos nuevos).
        per_model = {}
        for k, v in usage.items():
            if k.startswith("seven_day_") and isinstance(v, dict):
                per_model[k.removeprefix("seven_day_")] = {
                    "uso": pct(v.get("utilization")),
                    "reset": iso(parse_time(v.get("resets_at"))),
                }
        tier = raw.get("rateLimitTier") or ""
        plan = raw.get("subscriptionType") or "desconocido"
        if "20x" in tier:
            plan += " 20x"
        elif "5x" in tier:
            plan += " 5x"
        state["plan"] = plan
        state["attributes"] = {
            "semanal_por_modelo": per_model,
            "creditos_extra": extra if isinstance(extra, dict) else None,
            "leido": iso(now_utc()),
        }
        return state
