"""Несколько исполнений одной заявки РЕПО в одну секунду в отчёте QUIK."""

from decimal import Decimal

import pytest

from booking.quik import Report, parse_report

HEADER = (
    "Дата и время заключения сделки",
    "Номер сделки",
    "Номер заявки",
    "Код бумаги",
    "Краткое наименование инструмента",
    "Направление",
    "Кол-во",
    "Объём",
    "Сумма РЕПО",
    "Ставка РЕПО",
    "Дата расчётов",
)


def execution(start: int, lots: int = 100) -> list[list[str]]:
    amount = lots * 1000
    return [
        [
            "30.11.2026 15:16:06",
            str(start + i),
            "86400000201",
            "RU000A0JW4Z1",
            "КСУ обл.",
            "Купля" if i == 2 else "Продажа",
            str(lots),
            str(amount + lots) if i == 2 else str(amount),
            str(amount),
            "36.5",
            "01.12.2026" if i == 2 else "30.11.2026",
        ]
        for i in range(3)
    ]


def parse(rows: list[list[str]]) -> Report:
    header = "".join(f"<th>{name}</th>" for name in HEADER)
    body = "".join("<tr><td>" + "</td><td>".join(row) + "</td></tr>" for row in rows)
    return parse_report(f"<table><tr>{header}</tr>{body}</table>".encode("windows-1251"))


def test_same_second_shuffled_executions() -> None:
    # Первые две сделки одинаковые, перед третьей — разрыв в нумерации.
    a, b, c = execution(98), execution(101), execution(125, 250)
    report = parse([c[2], b[0], a[2], b[2], a[1], c[1], a[0], c[0], b[1]])
    assert not report.problems
    assert [(r.number, r.line, r.amount, r.second_amount) for r in report.repos] == [
        ("98", 7, Decimal(100000), Decimal(100100)),
        ("101", 2, Decimal(100000), Decimal(100100)),
        ("125", 8, Decimal(250000), Decimal(250250)),
    ]


@pytest.mark.parametrize("missing", [0, 1, 2])
def test_incomplete_execution_does_not_shift_the_next_one(missing: int) -> None:
    partial = execution(101)
    partial.pop(missing)
    report = parse(partial + execution(104))
    assert [r.number for r in report.repos] == ["104"]
    assert [p.line for p in report.problems] == [1, 2]
    for problem in report.problems:
        assert problem.code == "bad_repo"
        assert "86400000201" in problem.message
        assert "15:16:06" in problem.message


@pytest.mark.parametrize(
    ("column", "value"),
    [
        ("Номер сделки", "101"),  # повтор номера
        ("Номер сделки", "нет"),
        ("Номер сделки", "+102"),  # int() принимает знак, в номере допустимы только цифры
        ("Номер сделки", "112"),  # разрыв внутри тройки
        ("Код бумаги", "RU000A1038V6"),
        ("Кол-во", "200"),
        ("Кол-во", "нет"),
        ("Сумма РЕПО", "100001"),
        ("Ставка РЕПО", "36.6"),
        ("Ставка РЕПО", "sNaN"),
        ("Направление", "Купля"),
        ("Дата расчётов", "29.11.2026"),
    ],
)
def test_invalid_execution_rejected_separately(column: str, value: str) -> None:
    rows = execution(101) + execution(104)
    rows[1][HEADER.index(column)] = value
    report = parse(rows)
    assert [r.number for r in report.repos] == ["104"]
    assert [(p.line, p.code) for p in report.problems] == [
        (1, "bad_repo"),
        (2, "bad_repo"),
        (3, "bad_repo"),
    ]


def test_duplicate_leg_invalidates_both_copies() -> None:
    rows = execution(101)
    report = parse([*rows, rows[1], *execution(104)])
    assert [r.number for r in report.repos] == ["104"]
    assert [p.line for p in report.problems] == [1, 2, 3, 4]


def test_overlapping_triples_are_ambiguous() -> None:
    # Строка 103 подходит как вторая часть 101 и как начало обратного РЕПО.
    rows = execution(101) + execution(103)[1:]
    rows[3][HEADER.index("Направление")] = "Купля"
    rows[3][HEADER.index("Дата расчётов")] = "01.12.2026"
    rows[4][HEADER.index("Направление")] = "Продажа"
    rows[4][HEADER.index("Дата расчётов")] = "02.12.2026"
    report = parse(rows + execution(120))
    assert [r.number for r in report.repos] == ["120"]
    assert [p.line for p in report.problems] == [1, 2, 3, 4, 5]


def test_single_execution_keeps_legacy_numbering() -> None:
    rows = execution(101)
    rows[2][HEADER.index("Номер сделки")] = "110"
    report = parse(rows[::-1])
    assert [r.number for r in report.repos] == ["101"]
    assert not report.problems
