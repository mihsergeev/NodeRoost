"""Срок и заметка правила доступа.

Правило хранится словарем {src, dst, ports} и, если заданы, expires_at (UTC,
ISO 8601), note и created_at. Пустые поля не пишем: у правил, выданных до
появления срока, запись остается прежней, и ревизия набора от обновления панели
не меняется.

Правило с прошедшим сроком не попадает в политику при ЛЮБОЙ ее сборке
(policy_apply), а из списка его снимает access_expiry. Так доступ не вернется ни
из старого бэкапа, ни после простоя панели.
"""

from __future__ import annotations

from datetime import datetime, timezone

EXTRA_FIELDS = ("expires_at", "note", "created_at")
_NEVER = datetime.max.replace(tzinfo=timezone.utc)
_PAST = datetime.min.replace(tzinfo=timezone.utc)


def now_utc() -> datetime:
    return datetime.now(timezone.utc)


def to_iso(moment: datetime) -> str:
    return moment.astimezone(timezone.utc).replace(microsecond=0).isoformat()


def expiry(rule: dict) -> datetime:
    """До какого момента правило действует; без срока - datetime.max.

    Срок, который не разбирается, считаем прошедшим: запись испорчена, а
    бессрочный доступ вместо временного хуже, чем снятый.
    """
    raw = rule.get("expires_at")
    if not raw:
        return _NEVER
    try:
        moment = datetime.fromisoformat(str(raw))
    except ValueError:
        return _PAST
    return moment if moment.tzinfo else moment.replace(tzinfo=timezone.utc)


def is_expired(rule: dict, now: datetime | None = None) -> bool:
    return expiry(rule) <= (now or now_utc())


def live(rules: list[dict], now: datetime | None = None) -> list[dict]:
    now = now or now_utc()
    return [r for r in rules if not is_expired(r, now)]


def _side(sel: dict) -> tuple[str, str]:
    kind = str(sel.get("kind") or "")
    value = str(sel.get("value") or "").strip()
    if kind == "tag":
        # в старых правилах роль осталась как ввели («Web»), headscale держит
        # теги в нижнем регистре
        value = value.lower().removeprefix("tag:")
    elif kind == "cidr":
        from app.routing import canonical_ip

        # правила до 0.39 хранят адрес как ввели: «10.0.0.5/24», «8.8.8.8/32»
        value = (canonical_ip(value) or value).removesuffix("/32")
    return kind, value


def grants(rule: dict) -> list[tuple]:
    """Что открывает правило: по одному ключу (кто, куда, порт) на каждый порт.

    Интерфейс хранит «80,443» двумя правилами, API - одним: доступ тот же."""
    src, dst = _side(rule.get("src") or {}), _side(rule.get("dst") or {})
    ports = [p.strip() for p in str(rule.get("ports") or "*").split(",")]
    return [(src, dst, p) for p in ports if p]


def _until(rules: list[dict]) -> dict[tuple, datetime]:
    out: dict[tuple, datetime] = {}
    for r in rules:
        for key in grants(r):
            out[key] = max(out.get(key, _PAST), expiry(r))
    return out


def widening(new: list[dict], old: list[dict]) -> list[dict]:
    """Правила нового набора, которые открывают больше прежнего: другая пара или
    порт, более поздний срок либо снятый срок. Заметка и более ранний срок
    доступа не добавляют."""
    known = _until(old)
    return [
        r for r in new
        if any(key not in known or expiry(r) > known[key] for key in grants(r))
    ]


def carry(new: list[dict], old: list[dict], now: datetime) -> list[dict]:
    """Новый набор в том виде, в каком он ляжет в хранилище.

    created_at ставит сервер. Поля, которых в запросе нет (None), берем из
    прежнего правила: скрипт или вкладка со старой версией интерфейса, которые
    про срок не знают, иначе превращали бы временный доступ в бессрочный. Если
    прежних правил несколько, берем самый ранний срок.
    """
    by_key: dict[tuple, list[dict]] = {}
    for r in old:
        for key in grants(r):
            by_key.setdefault(key, []).append(r)
    out: list[dict] = []
    for r in new:
        prev = [p for key in grants(r) for p in by_key.get(key, [])]
        rule = {k: v for k, v in r.items() if k not in EXTRA_FIELDS}
        expires = r.get("expires_at")
        if expires is None:
            expires = min(prev, key=expiry).get("expires_at") if prev else ""
        note = r.get("note")
        if note is None:
            note = next((p["note"] for p in prev if p.get("note")), "")
        # у правил, выданных до появления даты, она неизвестна - так и оставляем
        created = (
            min((p["created_at"] for p in prev if p.get("created_at")), default="")
            if prev else to_iso(now)
        )
        for name, value in (("expires_at", expires), ("note", note), ("created_at", created)):
            if value:
                rule[name] = value
        out.append(rule)
    return out


# --- текст для журнала и алертов ---


def _label(sel: dict, names: dict[str, str]) -> str:
    kind, value = _side(sel)
    if kind == "node":
        return names.get(value) or f"нода {value}"
    if kind == "tag":
        return f"#{value}"
    return {"any": "любой", "servers": "все серверы", "internet": "интернет"}.get(kind, value)


def describe(rule: dict, names: dict[str, str]) -> str:
    """«laptop → db-1 : 5432 до 25.12.2026 10:00 UTC (подрядчик)»."""
    ports = str(rule.get("ports") or "*")
    text = (
        f"{_label(rule.get('src') or {}, names)} → {_label(rule.get('dst') or {}, names)}"
        f" : {'все порты' if ports == '*' else ports}"
    )
    until = expiry(rule)
    if rule.get("expires_at") and until != _PAST:
        text += f" до {until.astimezone(timezone.utc):%d.%m.%Y %H:%M} UTC"
    return text + (f" ({rule['note']})" if rule.get("note") else "")


def changes(new: list[dict], old: list[dict], names: dict[str, str], limit: int = 1800) -> str:
    """Что изменилось в наборе - для журнала: + выдано, ~ срок или заметка, - снято.
    limit - знаков: журнал хранит до 2000, и приписка об остатке должна уместиться."""
    def flat(rules: list[dict]) -> dict[tuple, dict]:
        # Два правила на одну пару и порт: действует то, что дольше (_until).
        out: dict[tuple, dict] = {}
        for r in rules:
            for key in grants(r):
                if key not in out or expiry(r) > expiry(out[key]):
                    out[key] = {**r, "ports": key[2]}
        return out

    was, now = flat(old), flat(new)
    lines = [f"+ {describe(r, names)}" for key, r in now.items() if key not in was]
    lines += [
        f"~ {describe(r, names)}" for key, r in now.items()
        if key in was and any(
            (r.get(f) or "") != (was[key].get(f) or "") for f in ("expires_at", "note")
        )
    ]
    lines += [f"- {describe(r, names)}" for key, r in was.items() if key not in now]
    shown: list[str] = []
    for line in lines:
        if shown and sum(len(s) + 2 for s in shown) + len(line) > limit:
            break
        shown.append(line)
    rest = len(lines) - len(shown)
    return "; ".join(shown) + (f"; и еще {rest}" if rest else "")
