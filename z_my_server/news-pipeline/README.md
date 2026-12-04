# News Pipeline

> **Service status (2026-12-04): Auto-collection Disabled.**
> `dyyjs-news.timer` and `dyyjs-news.service` are intentionally stopped and disabled, runtime/published data under `/opt/dyyjs-news/{out,state,logs,venv}` and `/var/www/dyyjs/news` is purged, and the shared DashScope API key `/etc/dyyjs-news/env` is removed.
>
> All pipeline source code, templates, and systemd unit files remain preserved in this directory. To re-enable automatic collection in the future, recreate `/etc/dyyjs-news/env` (mode `600`), recreate `/opt/dyyjs-news/venv` from `requirements.txt`, update the `news` branch in `deploy/server/deploy-my-server`, and re-enable `dyyjs-news.timer`.
