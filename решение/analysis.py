#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Поиск нетипичного поведения заявок на закупку.

Вход:  ../students.csv (журнал событий, UTF-8 с BOM, разделитель «,»)
Выход: anomalies.csv   (ProcessInstanceId, AnomalyType, Explanation)

Скрипт использует только стандартную библиотеку Python (pandas не требуется).

Запуск:
    python3 analysis.py
    python3 analysis.py --input ../students.csv --output anomalies.csv
"""

import argparse
import csv
import sys
from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone

# ---------------------------------------------------------------------------
# Календарь учебной организации: Пн–Пт, 09:00–18:00, без праздников и обеда.
# Срез наблюдения: 2026-07-01 00:00 UTC+03:00.
# ---------------------------------------------------------------------------
MSK = timezone(timedelta(hours=3))
WORK_START = 9
WORK_END = 18
SNAPSHOT = datetime(2026, 7, 1, 0, 0, tzinfo=MSK)

# Порог аномально долгой проверки: типичный максимум ~8 рабочих ч, разрыв до 60.
LONG_CHECK_WORK_HOURS = 30


def parse_ts(value):
    """ISO 8601 с часовым поясом -> aware datetime."""
    return datetime.fromisoformat(value)


def work_hours(start, end):
    """Рабочие часы между двумя моментами (Пн–Пт, 09:00–18:00, UTC+3)."""
    start = start.astimezone(MSK)
    end = end.astimezone(MSK)
    if end <= start:
        return 0.0
    total = 0.0
    cur = start
    step = timedelta(hours=1)
    while cur < end:
        nxt = min(cur + step, end)
        if cur.weekday() < 5 and WORK_START <= cur.hour < WORK_END:
            total += (nxt - cur).total_seconds() / 3600.0
        cur = nxt
    return total


def load(path):
    with open(path, encoding="utf-8-sig", newline="") as f:
        rows = list(csv.DictReader(f))
    by_proc = defaultdict(list)
    for row in rows:
        by_proc[row["ProcessInstanceId"]].append(row)
    for proc in by_proc.values():
        proc.sort(key=lambda e: int(e["EventIndex"]))
    return rows, by_proc


def task_names(events, event_type="task_created"):
    return [e["ActivityName"] for e in events if e["EventType"] == event_type]


def task_durations(events, activity):
    """Список (рабочие_ч, календарные_ч) для закрытых заданий указанного этапа."""
    created = {}
    result = []
    for e in events:
        if e["EventType"] == "task_created":
            created[e["TaskId"]] = parse_ts(e["Timestamp"])
        elif e["EventType"] == "task_completed" and e["TaskId"] in created:
            start = created[e["TaskId"]]
            end = parse_ts(e["Timestamp"])
            if e["ActivityName"] == activity:
                result.append((work_hours(start, end),
                               (end - start).total_seconds() / 3600.0))
    return result


def fmt_ts(ts):
    return ts.astimezone(MSK).strftime("%Y-%m-%d %H:%M:%S")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--input", default="../students.csv")
    ap.add_argument("--output", default="anomalies.csv")
    args = ap.parse_args()

    rows, by_proc = load(args.input)
    anomalies = []  # (ProcessInstanceId, AnomalyType, Explanation)

    for pid, ev in by_proc.items():
        rtype = ev[0]["RequestType"]
        amount = ev[0]["Amount"]
        names = task_names(ev)

        # 1. Исполнение раньше согласования бюджета -------------------------
        # Обязательный порядок из task.md: проверка → руководитель → бюджет →
        # [юрист для contract] → исполнение.
        if "Исполнение заявки" in names and "Согласование бюджета" in names:
            i_exec = names.index("Исполнение заявки")
            i_budget = names.index("Согласование бюджета")
            if i_exec < i_budget:
                anomalies.append((pid, "Исполнение до согласования бюджета",
                    "Этап «Исполнение заявки» (позиция %d) создан раньше этапа "
                    "«Согласование бюджета» (позиция %d): закупка начата до "
                    "утверждения бюджета. Тип=%s, сумма=%s."
                    % (i_exec + 1, i_budget + 1, rtype, amount)))

        # 2. Согласование руководителем выполнил не руководитель ----------
        for e in ev:
            if (e["EventType"] == "task_completed"
                    and e["ActivityName"] == "Согласование руководителем"
                    and e["Role"] != "manager"):
                anomalies.append((pid, "Согласование руководителем не руководителем",
                    "Этап «Согласование руководителем» закрыт пользователем с ролью "
                    "%s (ожидалась manager), результат=%s. Решение по заявке принял "
                    "не руководитель. Тип=%s." % (e["Role"], e["Result"], rtype)))

        # 3. Пропущено согласование руководителя ---------------------------
        if "Согласование бюджета" in names and "Согласование руководителем" not in names:
            anomalies.append((pid, "Пропущено согласование руководителя",
                "В маршруте отсутствует обязательный этап «Согласование руководителем»: "
                "после «Проверка заявки» сразу выполняется «Согласование бюджета». "
                "Маршрут: %s. Тип=%s." % (" → ".join(names), rtype)))

        # 4. Успешная договорная заявка без юридической проверки -----------
        # Для fulfilled-contract этап «Проверка договора» обязателен. У
        # отклонённых (rejected) заявок он не выполняется — это не аномалия.
        fulfilled = any(e["EventType"] == "process_completed"
                        and e["Result"] == "fulfilled" for e in ev)
        if rtype == "contract" and fulfilled and "Проверка договора" not in names:
            anomalies.append((pid, "Договор без юридической проверки",
                "Договорная заявка (contract) исполнена без обязательного этапа "
                "«Проверка договора». Маршрут: %s. Сумма=%s."
                % (" → ".join(names), amount)))

        # 5. Двойная проверка специалистом без возврата --------------------
        # По task.md дополнительные проверки требуют отдельного обоснования.
        if names.count("Проверка заявки") >= 2 and "Доработка заявки" not in names:
            users = sorted({e["UserId"] for e in ev
                            if e["EventType"] == "task_completed"
                            and e["ActivityName"] == "Проверка заявки"})
            ustr = ", ".join(u[:8] for u in users)
            if len(users) == 1:
                ustr += " (одно и то же лицо)"
            anomalies.append((pid, "Двойная проверка специалистом",
                "Выполнено %d проверки «Проверка заявки» подряд без промежуточного "
                "возврата/доработки (исполнители: %s). Дополнительная проверка не "
                "предусмотрена схемой и требует обоснования. Тип=%s."
                % (names.count("Проверка заявки"), ustr, rtype)))

        # 6. Аномально долгая проверка специалистом ------------------------
        for wh, cal in task_durations(ev, "Проверка заявки"):
            if wh > LONG_CHECK_WORK_HOURS:
                anomalies.append((pid, "Аномально долгая проверка заявки",
                    "Задание «Проверка заявки» выполнялось %.0f рабочих ч "
                    "(%.0f календарных ч) при типичном максимуме ~8 рабочих ч: "
                    "явный выброс длительности. Тип=%s."
                    % (wh, cal, rtype)))
                break

        # 7. События после среза наблюдения (качество данных) ---------------
        after = [e for e in ev if parse_ts(e["Timestamp"]) > SNAPSHOT]
        if after:
            after.sort(key=lambda e: parse_ts(e["Timestamp"]))
            kinds = Counter(e["EventType"] for e in after)
            kinds_str = ", ".join("%s: %d" % (k, v) for k, v in sorted(kinds.items()))
            anomalies.append((pid, "Событие после среза наблюдения",
                "В процессе %d событий позже среза 2026-07-01 00:00 +03:00 "
                "(%s ... %s; %s), что расходится с условием «события после среза "
                "отсутствуют». Требует проверки корректности среза. Тип=%s."
                % (len(after), fmt_ts(parse_ts(after[0]["Timestamp"])),
                   fmt_ts(parse_ts(after[-1]["Timestamp"])), kinds_str, rtype)))

    # --- открытые и аудиторские процессы: НЕ аномалии по методичке --------
    # По task.md открытая заявка и редкость внеплановой проверки сами по себе
    # аномалией не являются, поэтому в anomalies.csv они не попадают; описаны
    # в отчёте как случаи для ручной проверки.

    with open(args.output, "w", encoding="utf-8", newline="") as f:
        writer = csv.writer(f)
        writer.writerow(["ProcessInstanceId", "AnomalyType", "Explanation"])
        for rec in anomalies:
            writer.writerow(rec)

    print("Всего процессов: %d" % len(by_proc))
    print("Строк в anomalies.csv: %d" % len(anomalies))
    print("Уникальных процессов с отклонениями: %d"
          % len({a[0] for a in anomalies}))
    for name, cnt in sorted(Counter(a[1] for a in anomalies).items()):
        print("  %-45s %d" % (name, cnt))

    assert all(a[0] in by_proc for a in anomalies), "неизвестный ProcessInstanceId"
    assert len(anomalies) == len(set(anomalies)), "есть дубли строк"
    print("Проверки целостности пройдены.")


if __name__ == "__main__":
    sys.exit(main())
