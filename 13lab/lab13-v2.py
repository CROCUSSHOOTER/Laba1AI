from __future__ import annotations

from concurrent.futures import ProcessPoolExecutor, ThreadPoolExecutor
from dataclasses import dataclass
from random import Random
from statistics import median
from threading import Lock
from time import perf_counter, sleep
from typing import Callable, Iterable, Sequence


@dataclass(frozen=True)
class BookingRequest:
    """Модель заявки на бронирование аудитории в интервале [start_min, end_min)."""

    request_id: int
    room_id: int
    start_min: int
    end_min: int
    group_name: str

    def __post_init__(self) -> None:
        if type(self.request_id) is not int or self.request_id <= 0:
            raise ValueError('ID заявки должен быть положительным целым числом')
        if type(self.room_id) is not int or self.room_id <= 0:
            raise ValueError('ID аудитории должен быть положительным целым числом')
        if type(self.start_min) is not int or type(self.end_min) is not int:
            raise ValueError('Границы интервала должны быть целыми числами (минуты от начала дня)')
        if not (0 <= self.start_min < self.end_min <= 1440):
            raise ValueError(
                f'Некорректный интервал [{self.start_min}, {self.end_min}): '
                'ожидается 0 <= start_min < end_min <= 1440'
            )
        if not isinstance(self.group_name, str) or not self.group_name.strip():
            raise ValueError('Название учебной группы не может быть пустым')


def intervals_overlap(a_start: int, a_end: int, b_start: int, b_end: int) -> bool:
    """Проверка пересечения полуинтервалов [a_start, a_end) и [b_start, b_end).

    Стыкующиеся интервалы (например, [540, 630) и [630, 720)) не конфликтуют.
    """
    return a_start < b_end and b_start < a_end


def analyze_room_block(
    block: Sequence[BookingRequest],
) -> dict[int, dict[str, object]]:
    """Работник уровня модуля для независимой обработки блока заявок по аудиториям.

    Проверяет элементы блока, группирует заявки по аудиториям, выполняет
    предварительную сортировку и выявление локальных пересечений, возвращая
    частичную статистику без обращения к общей изменяемой памяти.
    """
    by_room: dict[int, list[BookingRequest]] = {}
    for req in block:
        if not isinstance(req, BookingRequest):
            raise ValueError('Элемент блока должен быть объектом BookingRequest')
        by_room.setdefault(req.room_id, []).append(req)

    partial: dict[int, dict[str, object]] = {}
    for room_id, reqs in by_room.items():
        ordered = sorted(reqs, key=lambda r: (r.start_min, r.end_min, r.request_id))
        local_accepted: list[tuple[int, int, int]] = []
        local_conflicts: list[tuple[int, int, int]] = []

        for req in ordered:
            has_conflict = any(
                intervals_overlap(req.start_min, req.end_min, b_s, b_e)
                for _, b_s, b_e in local_accepted
            )
            if has_conflict:
                local_conflicts.append((req.request_id, req.start_min, req.end_min))
            else:
                local_accepted.append((req.request_id, req.start_min, req.end_min))

        partial[room_id] = {
            'requests': [(r.request_id, r.start_min, r.end_min) for r in ordered],
            'local_accepted': len(local_accepted),
            'local_conflicts': len(local_conflicts),
            'processed': len(reqs),
        }

    return partial


def analyze_room_block_io(
    block: Sequence[BookingRequest],
) -> dict[int, dict[str, object]]:
    """Работник с имитацией задержки ввода-вывода (ожидание ответа от СУБД/сети)."""
    sleep(0.05)
    return analyze_room_block(block)


def compute_free_intervals(
    busy_intervals: Sequence[tuple[int, int]],
    day_start: int = 480,
    day_end: int = 1200,
) -> list[tuple[int, int]]:
    """Вычисляет свободные окна внутри рабочего дня [day_start, day_end)."""
    if not busy_intervals:
        return [(day_start, day_end)]

    merged: list[list[int]] = []
    for start, end in sorted(busy_intervals):
        clipped_start = max(start, day_start)
        clipped_end = min(end, day_end)
        if clipped_start >= clipped_end:
            continue
        if not merged or clipped_start > merged[-1][1]:
            merged.append([clipped_start, clipped_end])
        else:
            merged[-1][1] = max(merged[-1][1], clipped_end)

    free: list[tuple[int, int]] = []
    cursor = day_start
    for start, end in merged:
        if cursor < start:
            free.append((cursor, start))
        cursor = max(cursor, end)
    if cursor < day_end:
        free.append((cursor, day_end))
    return free


def find_nearest_free_slot(
    free_intervals: Sequence[tuple[int, int]],
    duration_min: int,
    earliest_start: int = 480,
) -> tuple[int, int] | None:
    """Повышенная сложность: подбор ближайшего свободного слота заданной длительности."""
    if type(duration_min) is not int or duration_min <= 0:
        raise ValueError('Длительность занятия должна быть положительным целым числом')

    for start, end in sorted(free_intervals):
        candidate_start = max(start, earliest_start)
        if end - candidate_start >= duration_min:
            return (candidate_start, candidate_start + duration_min)
    return None


def combine_room_parts(
    parts: Iterable[dict[int, dict[str, object]]],
    day_start: int = 480,
    day_end: int = 1200,
) -> tuple[int, int, int, dict[int, list[tuple[int, int]]]]:
    """Объединяет частичные результаты работников в главном потоке.

    Гарантирует идентичный детерминированный итог независимо от способа
    разбиения входного набора на блоки (включая неравные и пустые блоки).
    Возвращает кортеж: (total_processed, total_accepted, total_conflicts, free_by_room).
    """
    total_processed = 0
    reqs_by_room: dict[int, list[tuple[int, int, int]]] = {}

    for part in parts:
        for room_id, info in part.items():
            total_processed += int(info['processed'])  # type: ignore[arg-type]
            room_reqs = info['requests']  # type: ignore[assignment]
            reqs_by_room.setdefault(room_id, []).extend(room_reqs)

    total_accepted = 0
    total_conflicts = 0
    free_by_room: dict[int, list[tuple[int, int]]] = {}

    for room_id in sorted(reqs_by_room.keys()):
        ordered = sorted(reqs_by_room[room_id], key=lambda item: (item[1], item[2], item[0]))
        accepted_intervals: list[tuple[int, int]] = []
        room_conflicts = 0

        for _, start, end in ordered:
            if any(intervals_overlap(start, end, a_s, a_e) for a_s, a_e in accepted_intervals):
                room_conflicts += 1
            else:
                accepted_intervals.append((start, end))

        total_accepted += len(accepted_intervals)
        total_conflicts += room_conflicts
        free_by_room[room_id] = compute_free_intervals(
            accepted_intervals, day_start=day_start, day_end=day_end
        )

    return total_processed, total_accepted, total_conflicts, free_by_room


def run_schedule_analysis(
    blocks: Sequence[Sequence[BookingRequest]],
    worker: Callable[[Sequence[BookingRequest]], dict[int, dict[str, object]]],
    pool_cls: type[ThreadPoolExecutor] | type[ProcessPoolExecutor] | None = None,
    max_workers: int = 2,
) -> tuple[int, int, int, dict[int, list[tuple[int, int]]]]:
    """Запуск обработки блоков последовательно, через потоки или процессы."""
    if pool_cls is None:
        parts = list(map(worker, blocks))
    else:
        with pool_cls(max_workers=max_workers) as executor:
            parts = list(executor.map(worker, blocks))
    return combine_room_parts(parts)


def measure_execution(
    blocks: Sequence[Sequence[BookingRequest]],
    worker: Callable[[Sequence[BookingRequest]], dict[int, dict[str, object]]],
    pool_cls: type[ThreadPoolExecutor] | type[ProcessPoolExecutor] | None = None,
    max_workers: int = 2,
    repeats: int = 3,
) -> tuple[tuple[int, int, int, dict[int, list[tuple[int, int]]]], list[float], float]:
    """Выполняет 3 замера времени и возвращает (результат, список_времен, медиана)."""
    timings: list[float] = []
    last_result: tuple[int, int, int, dict[int, list[tuple[int, int]]]] | None = None
    for _ in range(repeats):
        t0 = perf_counter()
        last_result = run_schedule_analysis(
            blocks, worker=worker, pool_cls=pool_cls, max_workers=max_workers
        )
        timings.append(perf_counter() - t0)
    assert last_result is not None
    return last_result, timings, median(timings)


class RoomBookingRegistry:
    """Потокобезопасный реестр бронирования аудиторий с защитой критической секции через Lock."""

    def __init__(self, room_capacities: dict[int, int]) -> None:
        if not room_capacities or any(cap < 0 for cap in room_capacities.values()):
            raise ValueError('Лимит слотов аудитории должен быть неотрицательным')
        self._lock = Lock()
        self._booked: dict[int, list[tuple[int, int, str]]] = {
            room_id: [] for room_id in room_capacities
        }
        self._max_slots: dict[int, int] = dict(room_capacities)

    def try_book(self, req: BookingRequest) -> tuple[bool, str]:
        """Атомарная проверка доступности аудитории, лимита слотов и запись брони."""
        with self._lock:
            if req.room_id not in self._booked:
                return False, f'Аудитория {req.room_id} не найдена'

            current_bookings = self._booked[req.room_id]
            if len(current_bookings) >= self._max_slots[req.room_id]:
                return False, f'Достигнут лимит бронирований для аудитории {req.room_id}'

            for b_start, b_end, grp in current_bookings:
                if intervals_overlap(req.start_min, req.end_min, b_start, b_end):
                    return (
                        False,
                        f'Конфликт в аудитории {req.room_id} с группой {grp} [{b_start}, {b_end})',
                    )

            current_bookings.append((req.start_min, req.end_min, req.group_name))
            return True, f'Заявка #{req.request_id} подтверждена'

    def snapshot(self) -> dict[int, list[tuple[int, int, str]]]:
        """Безопасный снимок состояния бронирований."""
        with self._lock:
            return {room_id: list(items) for room_id, items in self._booked.items()}


def concurrent_booking_demo(
    requests: Sequence[BookingRequest],
    room_capacities: dict[int, int],
    max_workers: int = 4,
) -> tuple[int, int, dict[int, list[tuple[int, int, str]]]]:
    """Конкурентная обработка потока заявок на бронирование аудиторий с Lock."""
    registry = RoomBookingRegistry(room_capacities)

    def worker_book(req: BookingRequest) -> tuple[int, bool, str]:
        ok, msg = registry.try_book(req)
        return req.request_id, ok, msg

    with ThreadPoolExecutor(max_workers=max_workers) as executor:
        outcomes = list(executor.map(worker_book, requests))

    accepted = sum(1 for _, ok, _ in outcomes if ok)
    rejected = len(outcomes) - accepted
    return accepted, rejected, registry.snapshot()


def generate_requests(seed: int = 13, count: int = 40_000, rooms: int = 20) -> list[BookingRequest]:
    """Генератор воспроизводимых заявок на бронирование аудиторий."""
    rng = Random(seed)
    items: list[BookingRequest] = []
    for idx in range(1, count + 1):
        room_id = rng.randint(101, 100 + rooms)
        start = rng.randrange(480, 1110, 30)  # с 08:00 до 18:30 с шагом 30 мин
        duration = rng.choice([60, 90, 120])
        items.append(
            BookingRequest(
                request_id=idx,
                room_id=room_id,
                start_min=start,
                end_min=start + duration,
                group_name=f'ТИИ-25-{rng.randint(1, 25)}',
            )
        )
    return items


def expect_error(action: Callable[[], object]) -> None:
    """Проверка возбуждения ожидаемого исключения ValueError в тестах."""
    try:
        action()
    except ValueError:
        return
    raise AssertionError('Ожидалось исключение ValueError, но оно не возникло')


def run_tests() -> None:
    """Набор модульных тестов (10 проверок) для Варианта № 5."""
    # Тест 1: Пустой набор заявок (нет деления на ноль, корректные нули)
    assert run_schedule_analysis([], analyze_room_block) == (0, 0, 0, {})

    # Тест 2: Граничные стыкующиеся интервалы [540, 630) и [630, 720) — не конфликтуют
    r1 = BookingRequest(1, 101, 540, 630, 'ТИИ-25-21')
    r2 = BookingRequest(2, 101, 630, 720, 'ТИИ-25-22')
    r3 = BookingRequest(3, 101, 600, 690, 'ТИИ-25-23')  # пересекается с r1 и r2 -> конфликт
    proc, acc, conf, free_map = run_schedule_analysis([[r1, r2, r3]], analyze_room_block)
    assert (proc, acc, conf) == (3, 2, 1)
    assert free_map[101] == [(480, 540), (720, 1200)]

    # Тест 3: Подбор ближайшего свободного слота (повышенная сложность)
    assert find_nearest_free_slot(free_map[101], duration_min=60, earliest_start=480) == (480, 540)
    assert find_nearest_free_slot(free_map[101], duration_min=90, earliest_start=480) == (720, 810)
    assert find_nearest_free_slot(free_map[101], duration_min=600, earliest_start=480) is None

    # Тест 4: Неравные размеры блоков и пустой блок среди непустых (3 модели дают один результат)
    r4 = BookingRequest(4, 102, 480, 570, 'ИС-25-01')
    blocks_unequal = [[r1], [], [r2, r3], [r4]]
    res_seq = run_schedule_analysis(blocks_unequal, analyze_room_block, pool_cls=None)
    res_thr = run_schedule_analysis(
        blocks_unequal, analyze_room_block, pool_cls=ThreadPoolExecutor, max_workers=2
    )
    res_prc = run_schedule_analysis(
        blocks_unequal, analyze_room_block, pool_cls=ProcessPoolExecutor, max_workers=2
    )
    assert res_seq == res_thr == res_prc

    # Тест 5: Одна задача и несколько задач дают одинаковые итоговые данные
    single_block = [[r1, r2, r3, r4]]
    assert run_schedule_analysis(single_block, analyze_room_block) == res_seq

    # Тест 6: Конкурентное бронирование 20 заявок на лимит 5 слотов в одной аудитории с Lock
    many_reqs = [
        BookingRequest(i, 201, 480 + (i - 1) * 30, 510 + (i - 1) * 30, f'ГР-{i}')
        for i in range(1, 21)
    ]
    ok_cnt, rej_cnt, snap = concurrent_booking_demo(many_reqs, {201: 5}, max_workers=4)
    assert ok_cnt == 5 and rej_cnt == 15 and len(snap[201]) == 5

    # Тест 7: Проверка инварианта отсутствия пересечений при конкурентной борьбе за один слот
    same_slot_reqs = [
        BookingRequest(i, 305, 600, 690, f'ГР-{i}')
        for i in range(1, 16)
    ]
    ok_same, rej_same, snap_same = concurrent_booking_demo(same_slot_reqs, {305: 10}, max_workers=4)
    assert ok_same == 1 and rej_same == 14 and len(snap_same[305]) == 1

    # Тест 8: Валидация некорректных интервалов и параметров
    expect_error(lambda: BookingRequest(0, 101, 500, 600, 'ГР-1'))
    expect_error(lambda: BookingRequest(1, 101, 600, 600, 'ГР-1'))
    expect_error(lambda: BookingRequest(1, 101, 700, 600, 'ГР-1'))
    expect_error(lambda: BookingRequest(1, 101, -10, 600, 'ГР-1'))
    expect_error(lambda: BookingRequest(1, 101, 500, 1500, 'ГР-1'))
    expect_error(lambda: BookingRequest(1, 101, 500, 600, '   '))

    # Тест 9: Обработка исключения внутри работника при чтении результатов из executor.map
    try:
        with ThreadPoolExecutor(max_workers=2) as ex:
            list(ex.map(analyze_room_block, [['некорректный_объект']]))  # type: ignore[list-item]
        raise AssertionError('Ожидалось исключение ValueError из работника пула')
    except ValueError:
        pass

    # Тест 10: Три замера и медиана
    _, times, med = measure_execution(blocks_unequal, analyze_room_block, repeats=3)
    assert len(times) == 3 and med == median(times)


def main() -> None:
    """Главная процедура: автотесты, замеры 3 моделей и демонстрация Lock-бронирования."""
    run_tests()

    data_size = 40_000
    block_size = 5_000
    workers = 2

    all_requests = generate_requests(seed=13, count=data_size, rooms=20)
    blocks = [all_requests[i:i + block_size] for i in range(0, len(all_requests), block_size)]

    print('=== ЛАБОРАТОРНАЯ РАБОТА 13 | ВАРИАНТ 5: АУДИТОРИИ ===')
    print(f'Размер набора: {data_size} заявок | Блоков: {len(blocks)} | Работников: {workers}\n')

    try:
        expected = run_schedule_analysis(blocks, analyze_room_block, pool_cls=None)

        scenarios = [
            ('CPU последовательно', analyze_room_block, None),
            ('CPU процессы (ProcessPoolExecutor)', analyze_room_block, ProcessPoolExecutor),
            ('I/O последовательно (sleep 0.05 c)', analyze_room_block_io, None),
            ('I/O потоки (ThreadPoolExecutor)', analyze_room_block_io, ThreadPoolExecutor),
        ]

        for title, fn, pool in scenarios:
            res, runs, med = measure_execution(
                blocks, worker=fn, pool_cls=pool, max_workers=workers, repeats=3
            )
            assert res == expected, f'Несовпадение результата в режиме {title}'
            proc, acc, conf, _ = res
            runs_str = ', '.join(f'{t:.4f}' for t in runs)
            print(
                f'{title:36} | обработано={proc}, принято={acc}, конфликтов={conf} '
                f'| запуски=[{runs_str}] c | медиана={med:.4f} c'
            )

        # Демонстрация подбора ближайшего свободного слота для аудитории 101
        sample_free = expected[3].get(101, [])
        nearest = find_nearest_free_slot(sample_free, duration_min=90, earliest_start=540)
        print(f'\nСвободные окна аудитории 101: {sample_free}')
        print(f'Ближайший слот на 90 мин после 09:00 (540 мин): {nearest}')

        # Демонстрация синхронизации бронирования через Lock
        booking_stream = [
            BookingRequest(1, 101, 540, 630, 'ТИИ-25-21'),
            BookingRequest(2, 101, 540, 630, 'ТИИ-25-22'),  # конфликт по времени с заявкой 1
            BookingRequest(3, 101, 630, 720, 'ТИИ-25-23'),  # свободный стыкующийся слот
            BookingRequest(4, 101, 720, 810, 'ИС-25-01'),   # превышение лимита 2 слотов
            BookingRequest(5, 102, 540, 630, 'ИС-25-02'),
        ]
        ok_b, rej_b, final_snap = concurrent_booking_demo(
            booking_stream, room_capacities={101: 2, 102: 1}, max_workers=4
        )
        print('\n=== СИНХРОНИЗАЦИЯ БРОНИРОВАНИЯ (Lock) ===')
        print(f'Подтверждено заявок: {ok_b} | Отклонено: {rej_b}')
        for rid, items in sorted(final_snap.items()):
            print(f'  Аудитория {rid}: {items}')

    except ValueError as err:
        print(f'Ошибка данных при обработке: {err}')


if __name__ == '__main__':
    main()
