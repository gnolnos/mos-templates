# gnolnos/mos-templates

Personal MOS Hub template repository (public). Docker JSON templates in `docker/`, icons in `images/`.

## Templates

22 docker templates.

**Own apps:** 3DS_QR_Server, Gnolnos_Portfolio, Honcho_Aio, Optimisarr, Optimisarr_Sidecar, Piper FastAPI Wrapper, RackPeek, RomM, Unarr, Wyoming Vietnamese ASR

**Community/3rd-party running apps:** AdGuard Home (202/203), Caddy Modular, Cloudflared Tunnel, Code-server, Go2RTC, Grott, MariaDB, Uptime Kuma, Zigbee2MQTT

## Template bridge

[`bridge/`](bridge/) converts Docker templates between unRAID (XML) and MOS (JSON), in both directions.

> Secrets are scrubbed out (variables are `null` + `masked`); no internal IPs. Set real values at install. Icons served from this repo (`images/`).
