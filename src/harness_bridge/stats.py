from harness_bridge.i18n import fragment
from collections import Counter
import json
from harness_bridge.catalog import visible
from harness_bridge.output import time_msk
from harness_bridge.archive import Archive


def summary(s, query=""):
    filters = dict(x.split("=", 1) for x in query.split() if "=" in x)
    start = max(0, s.now() - 86400 * int(filters.get("days", 3650)))
    total = 0
    counts = Counter()
    sums = Counter()
    samples = Counter()
    sections = {k: Counter() for k in ("h", "project", "model", "source", "mode", "way")}
    sessions = set()
    allowed = {}
    quotas = {}
    for e in s.sql(
        """select e.*,r.path,r.h,r.model from events e left join sessions r using(sid)
                      where at>=? order by at""",
        start,
    ):
        sid = e["sid"]
        if sid and sid not in allowed:
            allowed[sid] = bool(e["path"] and visible(s, sid, e["path"]))
        if sid and not allowed[sid]:
            continue
        m = json.loads(e["metrics"])
        dim = dict(
            h=e["h"],
            project=e["path"],
            model=m.get("model") or e["model"],
            source=e["source"],
            mode=m.get("mode"),
            way=m.get("way"),
        )
        if any(
            v.lower() not in str(dim.get(k) or "").lower()
            for k, v in filters.items()
            if k != "days"
        ):
            continue
        if sid:
            sessions.add(sid)
        k = e["kind"]
        total += 1
        counts[k] += 1
        if k == "end" and e["source"] == "telegram":
            status = m.get("status", "completed")
            if status in ("completed", "succeeded"):
                counts["telegram_end"] += 1
            elif status in ("interrupted", "cancelled", "aborted"):
                counts["stopped"] += 1
            elif status != "unknown":
                counts["failed"] += 1
        if k == "tool":
            counts["tool_error"] += int(m.get("failed", False))
            if m.get("name") == "contextCompaction":
                counts["compaction"] += 1
        for key, v in dim.items():
            if v:
                sections[key][v] += 1
        for key in ("ttft", "duration", "seconds"):
            if isinstance(m.get(key), (int, float)):
                sums[key] += m[key]
                samples[key] += 1
        tok = m.get("tokens") or (m.get("usage") or {}).get("last") or {}
        for key, alias in (
            ("input", "inputTokens"),
            ("output", "outputTokens"),
            ("reasoning", "reasoningOutputTokens"),
            ("cached", "cachedInputTokens"),
        ):
            n = tok.get(key, tok.get(alias))
            if key == "cached" and "cache" in tok:
                n = tok["cache"].get("read")
            if n is not None:
                sums[key] += n
        for name in ("primary", "secondary"):
            w = (m.get("limits") or {}).get(name)
            if w:
                quotas[name] = (
                    f"{w.get('windowDurationMins', '—')}{fragment(s, ' мин ')}{100 - w['usedPercent']}%"
                    + (
                        fragment(s, " до ") + time_msk(w["resetsAt"]) + fragment(s, " МСК")
                        if w.get("resetsAt")
                        else ""
                    )
                )
    lines = [
        f"{fragment(s, 'С ')}{time_msk(start)}{fragment(s, ' МСК · ')}{len(sessions)}{fragment(s, ' сессий · ')}{total}{fragment(s, ' событий')}",
        f"{fragment(s, 'Запросы ')}{counts['user'] + counts['route']}{fragment(s, ' · ответы ')}{counts['assistant'] + counts['telegram_end']}*",
        fragment(s, "Токены по доступным замерам · ")
        + " · ".join(
            f"{key} {sums.get(key, '—')}" for key in ("input", "output", "reasoning", "cached")
        ),
    ]
    for key, label in (
        ("ttft", "Первый токен"),
        ("duration", "Длительность"),
        ("seconds", "Синтез"),
    ):
        lines.append(
            fragment(s, label)
            + " · "
            + (
                f"{sums[key] / samples[key]:.2f}{fragment(s, ' с (')}{samples[key]})"
                if samples[key]
                else "—"
            )
        )
    lines.append(fragment(s, "Квоты · ") + (" · ".join(quotas.values()) or "—"))
    for key, values in sections.items():
        lines.append(
            key + " · " + (" · ".join(f"{v} ×{n}" for v, n in values.most_common(5)) or "—")
        )
    lines.append(
        " · ".join(
            f"{k} {counts.get(k, '—')}"
            for k in (
                "start",
                "tool",
                "tool_error",
                "permission",
                "auto_permission",
                "compaction",
                "voice",
                "voice_failed",
                "note",
                "note_state",
                "disconnect",
                "reconnected",
                "disconnected",
                "stopped",
                "failed",
                "restart",
                "delivery_error",
            )
        )
    )
    lines.append(
        "* Локально по сообщениям, Telegram по ходам. Полный режим отражает выбор, необходимость неизвестна. Пропуски — нет данных."
    )
    lines.append("/stats days=7 h=codex project=AI model=gpt source=local")
    return "\n".join(lines)


from harness_bridge.interface import Interface


class App(Interface, Archive):
    def command(self, cmd, rest, mid):
        if cmd == "/stats":
            return self.say(summary(self.s, rest), mid=mid)
        return super().command(cmd, rest, mid)
