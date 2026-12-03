from __future__ import annotations

from dataclasses import dataclass
import csv
import io
import sqlite3
from typing import Callable, Iterable, Sequence

# Допустимые статусы отметки по занятию:
# 'present'  — присутствовал
# 'absent'   — прогул (неуважительный пропуск)
# 'medical'  — пропуск по медицинской справке
# 'olympiad' — освобождение (олимпиада / мероприятие вуза)
VALID_STATUSES = frozenset({'present', 'absent', 'medical', 'olympiad'})


@dataclass(frozen=True)
class AttendanceRecord:
    """Неизменяемая модель отметки о посещаемости одного занятия."""

    student_id: int
    student_name: str
    lesson_id: int
    status: str

    def __post_init__(self) -> None:
        if type(self.student_id) is not int or self.student_id <= 0:
            raise ValueError('ID студента должен быть положительным целым числом')
        if not isinstance(self.student_name, str) or not self.student_name.strip():
            raise ValueError('Имя студента не может быть пустым')
        if type(self.lesson_id) is not int or self.lesson_id <= 0:
            raise ValueError('ID занятия должен быть положительным целым числом')
        if not isinstance(self.status, str) or self.status not in VALID_STATUSES:
            raise ValueError(
                f'Недопустимый статус "{self.status}". '
                f'Разрешены: {", ".join(sorted(VALID_STATUSES))}'
            )


# Тип политики учета уважительных пропусков:
# принимает статус занятия и возвращает True, если занятие засчитывается как посещенное.
ExcusePolicy = Callable[[str], bool]


def strict_policy(status: str) -> bool:
    """Строгая политика: засчитывается только фактическое присутствие ('present')."""
    return status == 'present'


def respectful_policy(status: str) -> bool:
    """Лояльная политика: уважительные причины ('medical', 'olympiad') также засчитываются."""
    return status in {'present', 'medical', 'olympiad'}


def attendance_rate(
    records: Sequence[AttendanceRecord],
    policy: ExcusePolicy = strict_policy,
) -> float | None:
    """Чистая функция расчета доли посещаемости (в процентах от 0.0 до 100.0).

    Возвращает None, если список записей пуст (отсутствие занятий не равно 0%).
    """
    if not records:
        return None
    attended = sum(1 for rec in records if policy(rec.status))
    return (attended / len(records)) * 100.0


def analyze_attendance(
    records: Iterable[AttendanceRecord],
    risk_threshold: float = 75.0,
    policy: ExcusePolicy = strict_policy,
) -> tuple[list[tuple[int, str, float, int, int]], list[tuple[int, str, float]]]:
    """Чистое функциональное ядро анализа посещаемости.

    Контракт:
    - Вход: итерируемая коллекция AttendanceRecord, порог группы риска [0, 100],
      политика учета пропусков.
    - Ошибки: ValueError при некорректном пороге, дублировании пары
      (student_id, lesson_id) или конфликте имени для одного student_id.
    - Выход: кортеж из двух списков:
        1) общий отчет: [(student_id, student_name, percent, attended_count, total_count), ...],
           отсортированный по убыванию процента, затем по возрастанию student_id;
        2) группа риска (процент строго ниже risk_threshold):
           [(student_id, student_name, percent), ...],
           отсортированный по возрастанию процента, затем по возрастанию student_id.
    - Не изменяет входную коллекцию и не округляет проценты до сравнения с порогом.
    """
    if type(risk_threshold) not in (int, float) or not (0 <= risk_threshold <= 100):
        raise ValueError('Порог группы риска должен быть числом от 0 до 100')

    seen_pairs: set[tuple[int, int]] = set()
    student_names: dict[int, str] = {}
    grouped_records: dict[int, list[AttendanceRecord]] = {}

    for rec in records:
        if not isinstance(rec, AttendanceRecord):
            raise ValueError('Элемент коллекции должен быть объектом AttendanceRecord')

        pair = (rec.student_id, rec.lesson_id)
        if pair in seen_pairs:
            raise ValueError(
                f'Дублирующаяся отметка для студента {rec.student_id} на занятии {rec.lesson_id}'
            )
        seen_pairs.add(pair)

        existing_name = student_names.get(rec.student_id)
        if existing_name is not None and existing_name != rec.student_name:
            raise ValueError(
                f'Несовпадение имени для ID {rec.student_id}: '
                f'"{existing_name}" и "{rec.student_name}"'
            )
        student_names[rec.student_id] = rec.student_name
        grouped_records.setdefault(rec.student_id, []).append(rec)

    summary: list[tuple[int, str, float, int, int]] = []
    risk_group: list[tuple[int, str, float]] = []

    for student_id, student_recs in grouped_records.items():
        rate = attendance_rate(student_recs, policy=policy)
        assert rate is not None  # Для непустой группы rate всегда число
        attended = sum(1 for r in student_recs if policy(r.status))
        total = len(student_recs)
        name = student_names[student_id]

        summary.append((student_id, name, rate, attended, total))
        if rate < risk_threshold:
            risk_group.append((student_id, name, rate))

    summary.sort(key=lambda item: (-item[2], item[0]))
    risk_group.sort(key=lambda item: (item[2], item[0]))
    return summary, risk_group


def parse_attendance_csv(text: str) -> tuple[AttendanceRecord, ...]:
    """Преобразование CSV-текста в неизменяемый кортеж объектов AttendanceRecord."""
    if not isinstance(text, str):
        raise ValueError('Входные данные должны быть строкой CSV')

    reader = csv.DictReader(io.StringIO(text))
    expected_fields = ['student_id', 'student_name', 'lesson_id', 'status']
    if reader.fieldnames != expected_fields:
        raise ValueError(
            f'Неверный заголовок CSV. Ожидалось: {",".join(expected_fields)}'
        )

    records: list[AttendanceRecord] = []
    for line_num, row in enumerate(reader, start=2):
        try:
            if None in row or any(val is None for val in row.values()):
                raise ValueError('Неверное количество столбцов в строке')
            student_id = int(row['student_id'].strip())
            student_name = row['student_name'].strip()
            lesson_id = int(row['lesson_id'].strip())
            status = row['status'].strip()
            records.append(
                AttendanceRecord(
                    student_id=student_id,
                    student_name=student_name,
                    lesson_id=lesson_id,
                    status=status,
                )
            )
        except ValueError as err:
            raise ValueError(f'Строка {line_num}: {err}') from err

    return tuple(records)


def analyze_attendance_sql(
    records: Sequence[AttendanceRecord],
    risk_threshold: float = 75.0,
    policy_name: str = 'strict',
) -> tuple[list[tuple[int, str, float, int, int]], list[tuple[int, str, float]]]:
    """Дополнительное задание: декларативная SQL-агрегация в sqlite3 для сверки результатов."""
    if type(risk_threshold) not in (int, float) or not (0 <= risk_threshold <= 100):
        raise ValueError('Порог группы риска должен быть числом от 0 до 100')
    if policy_name not in ('strict', 'respectful'):
        raise ValueError('Неизвестное имя политики для SQL')

    conn = sqlite3.connect(':memory:')
    try:
        cur = conn.cursor()
        cur.execute(
            """
            CREATE TABLE attendance (
                student_id INTEGER NOT NULL,
                student_name TEXT NOT NULL,
                lesson_id INTEGER NOT NULL,
                status TEXT NOT NULL,
                PRIMARY KEY (student_id, lesson_id)
            )
            """
        )
        cur.executemany(
            'INSERT INTO attendance (student_id, student_name, lesson_id, status) VALUES (?, ?, ?, ?)',
            [(r.student_id, r.student_name, r.lesson_id, r.status) for r in records],
        )

        if policy_name == 'strict':
            allowed_statuses = ('present',)
            placeholders = '?'
        else:
            allowed_statuses = ('present', 'medical', 'olympiad')
            placeholders = '?, ?, ?'

        query = f"""
            SELECT
                student_id,
                student_name,
                (SUM(CASE WHEN status IN ({placeholders}) THEN 1 ELSE 0 END) * 100.0) / COUNT(*) AS pct,
                SUM(CASE WHEN status IN ({placeholders}) THEN 1 ELSE 0 END) AS attended_cnt,
                COUNT(*) AS total_cnt
            FROM attendance
            GROUP BY student_id, student_name
            ORDER BY pct DESC, student_id ASC
        """
        params = allowed_statuses + allowed_statuses
        rows = cur.execute(query, params).fetchall()

        summary = [
            (int(row[0]), str(row[1]), float(row[2]), int(row[3]), int(row[4]))
            for row in rows
        ]
        risk_group = sorted(
            [(sid, name, pct) for sid, name, pct, _, _ in summary if pct < risk_threshold],
            key=lambda item: (item[2], item[0]),
        )
        return summary, risk_group
    finally:
        conn.close()


def expect_error(action: Callable[[], object]) -> None:
    """Вспомогательная функция проверки возбуждения ValueError в тестах."""
    try:
        action()
    except ValueError:
        return
    raise AssertionError('Ожидалось исключение ValueError, но оно не возникло')


def run_tests() -> None:
    """Набор модульных тестов (12 проверок) без запуска интерфейса."""
    r1 = AttendanceRecord(101, 'Алия', 1, 'present')
    r2 = AttendanceRecord(101, 'Алия', 2, 'medical')
    r3 = AttendanceRecord(101, 'Алия', 3, 'absent')
    r4 = AttendanceRecord(101, 'Алия', 4, 'olympiad')

    r5 = AttendanceRecord(102, 'Дамир', 1, 'present')
    r6 = AttendanceRecord(102, 'Дамир', 2, 'present')
    r7 = AttendanceRecord(102, 'Дамир', 3, 'present')
    r8 = AttendanceRecord(102, 'Дамир', 4, 'absent')

    r9 = AttendanceRecord(103, 'Мадина', 1, 'absent')
    r10 = AttendanceRecord(103, 'Мадина', 2, 'absent')

    dataset = (r1, r2, r3, r4, r5, r6, r7, r8, r9, r10)

    # Тест 1: Пустая коллекция записей
    assert attendance_rate(()) is None
    assert analyze_attendance((), risk_threshold=75.0) == ([], [])

    # Тест 2: Строгая политика (засчитывается только 'present')
    # Алия: 1/4 = 25.0%, Дамир: 3/4 = 75.0% (граница порога — не в группе риска), Мадина: 0/2 = 0.0%
    summary_strict, risk_strict = analyze_attendance(
        dataset, risk_threshold=75.0, policy=strict_policy
    )
    assert summary_strict == [
        (102, 'Дамир', 75.0, 3, 4),
        (101, 'Алия', 25.0, 1, 4),
        (103, 'Мадина', 0.0, 0, 2),
    ]
    assert risk_strict == [
        (103, 'Мадина', 0.0),
        (101, 'Алия', 25.0),
    ]

    # Тест 3: Лояльная политика (учитываются 'present', 'medical', 'olympiad') без изменения модели
    # Алия: 3/4 = 75.0% (выходит из группы риска!), Дамир: 3/4 = 75.0% (равные проценты -> сортировка по ID)
    summary_resp, risk_resp = analyze_attendance(
        dataset, risk_threshold=75.0, policy=respectful_policy
    )
    assert summary_resp == [
        (101, 'Алия', 75.0, 3, 4),
        (102, 'Дамир', 75.0, 3, 4),
        (103, 'Мадина', 0.0, 0, 2),
    ]
    assert risk_resp == [(103, 'Мадина', 0.0)]

    # Тест 4: Проверка отсутствия округления до сравнения с порогом (2/3 = 66.666... < 66.67)
    recs_precision = (
        AttendanceRecord(201, 'Тимур', 1, 'present'),
        AttendanceRecord(201, 'Тимур', 2, 'present'),
        AttendanceRecord(201, 'Тимур', 3, 'absent'),
    )
    _, risk_precision = analyze_attendance(recs_precision, risk_threshold=66.67)
    assert len(risk_precision) == 1 and risk_precision[0][0] == 201

    # Тест 5: Детерминизм и неизменность входных данных при повторных вызовах
    snapshot = tuple(dataset)
    res_first = analyze_attendance(dataset, 75.0, strict_policy)
    res_second = analyze_attendance(dataset, 75.0, strict_policy)
    assert res_first == res_second
    assert dataset == snapshot

    # Тест 6: Проверка инвариантов модели AttendanceRecord (некорректный ID, пустое имя, неверный статус)
    expect_error(lambda: AttendanceRecord(0, 'Алия', 1, 'present'))
    expect_error(lambda: AttendanceRecord(-5, 'Алия', 1, 'present'))
    expect_error(lambda: AttendanceRecord(101, '   ', 1, 'present'))
    expect_error(lambda: AttendanceRecord(101, 'Алия', 0, 'present'))
    expect_error(lambda: AttendanceRecord(101, 'Алия', 1, 'late'))

    # Тест 7: Защита от мутации объекта (frozen=True)
    try:
        r1.status = 'absent'  # type: ignore[misc]
        raise AssertionError('Ожидалась ошибка FrozenInstanceError при изменении поля')
    except AttributeError:
        pass

    # Тест 8: Дублирование отметки для одного студента и занятия
    expect_error(lambda: analyze_attendance((r1, r1), 75.0))

    # Тест 9: Несовпадение имени студента при одинаковом student_id
    conflict_rec = AttendanceRecord(101, 'Другое Имя', 5, 'present')
    expect_error(lambda: analyze_attendance((r1, conflict_rec), 75.0))

    # Тест 10: Некорректный порог (отрицательный, > 100, неверный тип)
    expect_error(lambda: analyze_attendance(dataset, -1))
    expect_error(lambda: analyze_attendance(dataset, 101))
    expect_error(lambda: analyze_attendance(dataset, '75'))  # type: ignore[arg-type]

    # Тест 11: Ошибки парсинга CSV (неверный заголовок, пропущенное поле, нечисловой ID)
    expect_error(lambda: parse_attendance_csv('id,name,lesson,status\n1,Алия,1,present'))
    expect_error(lambda: parse_attendance_csv('student_id,student_name,lesson_id,status\n1,Алия,1'))
    expect_error(
        lambda: parse_attendance_csv('student_id,student_name,lesson_id,status\nabc,Алия,1,present')
    )

    # Тест 12: Эквивалентность функционального ядра и декларативного SQL-запроса (повышенная сложность)
    assert analyze_attendance_sql(dataset, 75.0, 'strict') == (summary_strict, risk_strict)
    assert analyze_attendance_sql(dataset, 75.0, 'respectful') == (summary_resp, risk_resp)


def main() -> None:
    """Процедурная оболочка: тестирование, разбор данных, расчет и вывод отчета."""
    run_tests()

    csv_data = (
        'student_id,student_name,lesson_id,status\n'
        '101,Алия Серикова,1,present\n'
        '101,Алия Серикова,2,medical\n'
        '101,Алия Серикова,3,absent\n'
        '101,Алия Серикова,4,olympiad\n'
        '102,Дамир Омаров,1,present\n'
        '102,Дамир Омаров,2,present\n'
        '102,Дамир Омаров,3,present\n'
        '102,Дамир Омаров,4,absent\n'
        '103,Мадина Касымова,1,absent\n'
        '103,Мадина Касымова,2,absent\n'
        '104,Ернар Нурланов,1,present\n'
        '104,Ернар Нурланов,2,present\n'
        '104,Ернар Нурланов,3,present\n'
        '104,Ернар Нурланов,4,present\n'
    )

    threshold = 75.0

    try:
        records = parse_attendance_csv(csv_data)
        summary_strict, risk_strict = analyze_attendance(
            records, risk_threshold=threshold, policy=strict_policy
        )
        summary_resp, risk_resp = analyze_attendance(
            records, risk_threshold=threshold, policy=respectful_policy
        )
    except ValueError as error:
        print(f'Ошибка входных данных: {error}')
        return

    print('=== УЧЕТ ПОСЕЩАЕМОСТИ (ПОЛИТИКА 1: СТРОГАЯ) ===')
    for sid, name, pct, attended, total in summary_strict:
        print(f'ID {sid} | {name}: {pct:.2f}% ({attended}/{total})')
    print(f'Группа риска (< {threshold:.0f}%):')
    for sid, name, pct in risk_strict:
        print(f'  - ID {sid} {name}: {pct:.2f}%')

    print('\n=== УЧЕТ ПОСЕЩАЕМОСТИ (ПОЛИТИКА 2: С УЧЕТОМ УВАЖИТЕЛЬНЫХ ПРИЧИН) ===')
    for sid, name, pct, attended, total in summary_resp:
        print(f'ID {sid} | {name}: {pct:.2f}% ({attended}/{total})')
    print(f'Группа риска (< {threshold:.0f}%):')
    for sid, name, pct in risk_resp:
        print(f'  - ID {sid} {name}: {pct:.2f}%')


if __name__ == '__main__':
    main()
