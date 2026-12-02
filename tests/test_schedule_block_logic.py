from app import google_calendar as gc
from app.google_calendar import grid_violation, merge_adjacent_windows, subtract_windows
from datetime import datetime

DAY = [(9, 0, 12, 0, "escolha"), (14, 0, 18, 0, "escolha")]


def test_full_day_blocks_everything():
    assert subtract_windows(DAY, "full_day", None) == []


def test_morning_keeps_afternoon():
    assert subtract_windows(DAY, "morning", None) == [(14, 0, 18, 0, "escolha")]


def test_afternoon_keeps_morning():
    assert subtract_windows(DAY, "afternoon", None) == [(9, 0, 12, 0, "escolha")]


def test_morning_clips_window_crossing_noon():
    assert subtract_windows([(9, 0, 13, 0, "escolha")], "morning", None) == [(12, 0, 13, 0, "escolha")]


def test_hours_splits_window():
    w = [(9, 0, 12, 0, "escolha")]
    assert subtract_windows(w, "hours", [11]) == [(9, 0, 11, 0, "escolha")]
    assert subtract_windows(w, "hours", [10]) == [
        (9, 0, 10, 0, "escolha"),
        (11, 0, 12, 0, "escolha"),
    ]


def test_hours_preserves_modality_per_window():
    w = [(8, 0, 12, 0, "escolha"), (13, 0, 16, 0, "online")]
    assert subtract_windows(w, "hours", [9, 14]) == [
        (8, 0, 9, 0, "escolha"),
        (10, 0, 12, 0, "escolha"),
        (13, 0, 14, 0, "online"),
        (15, 0, 16, 0, "online"),
    ]


def test_hours_split_preserves_julio_2h_fit(monkeypatch):
    split = subtract_windows([(9, 0, 12, 0, "escolha")], "hours", [10])
    # as duas metades não são adjacentes: o merge não pode recolar
    assert merge_adjacent_windows(split) == split
    monkeypatch.setattr("app.schedule_overrides._CACHE", {"julio": {"2026-12-14": [("panel", split)]}})
    # 2h às 9h atravessaria a hora bloqueada
    assert grid_violation("julio", datetime(2026, 12, 14, 9, 0), 120) == "estoura_expediente"
    # 1h às 9h e às 11h continua cabendo; 10h caiu da grade
    assert grid_violation("julio", datetime(2026, 12, 14, 9, 0), 60) is None
    assert grid_violation("julio", datetime(2026, 12, 14, 11, 0), 60) is None
    assert grid_violation("julio", datetime(2026, 12, 14, 10, 0), 60) == "fora_da_excecao"
    # bloqueando a última hora, 2h às 9h ainda cabe em 9-11
    monkeypatch.setattr(
        "app.schedule_overrides._CACHE",
        {"julio": {"2026-12-14": [("panel", subtract_windows([(9, 0, 12, 0, "escolha")], "hours", [11]))]}},
    )
    assert grid_violation("julio", datetime(2026, 12, 14, 9, 0), 120) is None
