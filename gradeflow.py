"""GradeFlow — single-file Python edition (NiceGUI + Pydantic + SQLite).

Run directly::

    python -X utf8 gradeflow.py

The SQLite database ``gradeflow.db`` is created next to this file (override with
the ``GRADEFLOW_DB`` environment variable).  The module bundles the domain
models, demo seed, GPA/CPA/What-If engine, storage layer, design system, hero
3D/galaxy landing and all five routes into one self-contained file.
"""

from __future__ import annotations

import html as html_lib
import math
import os
import re
import sqlite3
import sys
import time
import unicodedata
from collections.abc import Callable
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Iterator, Literal
from uuid import uuid4

from nicegui import ui
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    ValidationError,
    field_validator,
    model_validator,
)


# =============================================================================
# Domain models (Pydantic v2)
# =============================================================================
LetterGrade = Literal["A+", "A", "B+", "B", "C+", "C", "D+", "D", "F"]
SubjectColor = Literal[
    "indigo", "violet", "blue", "cyan", "emerald", "amber", "rose", "slate"
]

LETTER_ORDER: tuple[LetterGrade, ...] = (
    "A+",
    "A",
    "B+",
    "B",
    "C+",
    "C",
    "D+",
    "D",
    "F",
)

TARGET_LETTERS: tuple[LetterGrade, ...] = ("A+", "A", "B+", "B", "D")


def new_id(prefix: str) -> str:
    """Short, collision-resistant id used for SQLite primary keys."""
    return f"{prefix}-{uuid4().hex[:12]}"


def utcnow_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


class GradeScaleRule(BaseModel):
    """One editable row of the 10-point -> letter -> 4.0 conversion table."""

    model_config = ConfigDict(validate_assignment=True)

    letter: LetterGrade
    min_score: float = Field(ge=0.0, le=10.0)
    grade_point: float = Field(ge=0.0, le=4.0)


def default_grade_scale() -> list[GradeScaleRule]:
    """Vietnamese university standard scale required by the spec."""
    return [
        GradeScaleRule(letter="A+", min_score=9.0, grade_point=4.0),
        GradeScaleRule(letter="A", min_score=8.5, grade_point=3.7),
        GradeScaleRule(letter="B+", min_score=8.0, grade_point=3.5),
        GradeScaleRule(letter="B", min_score=7.0, grade_point=3.0),
        GradeScaleRule(letter="C+", min_score=6.5, grade_point=2.5),
        GradeScaleRule(letter="C", min_score=5.5, grade_point=2.0),
        GradeScaleRule(letter="D+", min_score=5.0, grade_point=1.5),
        GradeScaleRule(letter="D", min_score=4.0, grade_point=1.0),
        GradeScaleRule(letter="F", min_score=0.0, grade_point=0.0),
    ]


class GradeComponent(BaseModel):
    """A weighted assessment (Chuyên cần, Giữa kỳ, Cuối kỳ, ...)."""

    model_config = ConfigDict(validate_assignment=True)

    id: str = Field(default_factory=lambda: new_id("cmp"))
    name: str = Field(min_length=1, max_length=80)
    weight: float = Field(default=0.0, ge=0.0, le=1.0)
    score: float | None = Field(default=None, ge=0.0, le=10.0)

    @field_validator("name")
    @classmethod
    def _clean_name(cls, value: str) -> str:
        value = value.strip()
        if not value:
            raise ValueError("Tên đầu điểm không được để trống")
        return value

    @field_validator("score")
    @classmethod
    def _round_score(cls, value: float | None) -> float | None:
        return None if value is None else round(float(value), 1)


class Subject(BaseModel):
    model_config = ConfigDict(validate_assignment=True)

    id: str = Field(default_factory=lambda: new_id("sub"))
    semester_id: str = ""
    code: str = Field(default="", max_length=32)
    name: str = Field(min_length=1, max_length=120)
    credits: int = Field(default=3, ge=1, le=30)
    exclude_gpa: bool = False
    color: SubjectColor = "indigo"
    components: list[GradeComponent] = Field(default_factory=list)
    note: str = ""

    @field_validator("code")
    @classmethod
    def _clean_code(cls, value: str) -> str:
        return value.strip().upper()

    @field_validator("name")
    @classmethod
    def _clean_name(cls, value: str) -> str:
        value = value.strip()
        if not value:
            raise ValueError("Tên môn học không được để trống")
        return value

    @property
    def total_weight(self) -> float:
        return round(sum(c.weight for c in self.components), 6)

    @property
    def weights_valid(self) -> bool:
        return bool(self.components) and abs(self.total_weight - 1.0) < 1e-6

    @property
    def is_fully_graded(self) -> bool:
        return bool(self.components) and all(c.score is not None for c in self.components)

    @property
    def is_partially_graded(self) -> bool:
        return any(c.score is not None for c in self.components)

    @property
    def ungraded_components(self) -> list[GradeComponent]:
        return [c for c in self.components if c.score is None]

    def display_code(self) -> str:
        return self.code or "—"


class Semester(BaseModel):
    model_config = ConfigDict(validate_assignment=True)

    id: str = Field(default_factory=lambda: new_id("sem"))
    name: str = Field(min_length=1, max_length=80)
    start_date: str | None = None
    subjects: list[Subject] = Field(default_factory=list)
    created_at: int = Field(default_factory=lambda: int(datetime.now().timestamp() * 1000))

    @field_validator("name")
    @classmethod
    def _clean_name(cls, value: str) -> str:
        value = value.strip()
        if not value:
            raise ValueError("Tên học kỳ không được để trống")
        return value


class AppSettings(BaseModel):
    model_config = ConfigDict(validate_assignment=True)

    target_credits: int = Field(default=130, ge=1, le=1000)
    is_demo: bool = True
    passing_score: float = Field(default=5.0, ge=0.0, le=10.0)
    grade_scale: list[GradeScaleRule] = Field(default_factory=default_grade_scale)

    @model_validator(mode="after")
    def _validate_scale(self) -> "AppSettings":
        if not self.grade_scale:
            self.grade_scale = default_grade_scale()
        letters = [row.letter for row in self.grade_scale]
        if len(letters) != len(set(letters)):
            raise ValueError("Thang điểm chứa hạng chữ trùng lặp")
        return self

    def rule_for(self, letter: LetterGrade) -> GradeScaleRule | None:
        return next((row for row in self.grade_scale if row.letter == letter), None)

    def sorted_scale(self) -> list[GradeScaleRule]:
        return sorted(self.grade_scale, key=lambda row: row.min_score, reverse=True)


class AppExport(BaseModel):
    """Portable snapshot of the whole app (JSON export / SQLite round-trip)."""

    model_config = ConfigDict(validate_assignment=True)

    schema_version: int = 1
    exported_at: str = Field(default_factory=utcnow_iso)
    settings: AppSettings = Field(default_factory=AppSettings)
    semesters: list[Semester] = Field(default_factory=list)

    @model_validator(mode="after")
    def _normalise(self) -> "AppExport":
        seen: set[str] = set()
        for semester in self.semesters:
            if semester.id in seen:
                raise ValueError(f"Mã học kỳ bị trùng: {semester.id}")
            seen.add(semester.id)
            for subject in semester.subjects:
                # The parent owns the foreign key; never trust the file.
                subject.semester_id = semester.id
        return self

    @property
    def all_subjects(self) -> list[Subject]:
        return [subject for semester in self.semesters for subject in semester.subjects]

    @property
    def total_credits(self) -> int:
        return sum(s.credits for s in self.all_subjects)

    def to_json(self) -> str:
        return self.model_dump_json(indent=2)

    @classmethod
    def from_json(cls, raw: str | bytes) -> "AppExport":
        import json

        try:
            data = json.loads(raw)
        except (TypeError, ValueError) as exc:
            raise ValueError("File JSON không hợp lệ") from exc
        if not isinstance(data, dict):
            raise ValueError("File JSON phải là một object")
        missing = {"settings", "semesters"} - set(data)
        if missing:
            raise ValueError(
                "File backup thiếu trường: " + ", ".join(sorted(missing))
            )
        return cls.model_validate(data)


# =============================================================================
# Demo data — 3 semesters of a Vietnamese CS degree
# =============================================================================
def _component(cid: str, name: str, weight: float, score: float | None) -> GradeComponent:
    return GradeComponent(id=cid, name=name, weight=weight, score=score)


def _subject(
    sid: str,
    semester_id: str,
    code: str,
    name: str,
    credits: int,
    color: str,
    components: list[GradeComponent],
    *,
    exclude_gpa: bool = False,
) -> Subject:
    return Subject(
        id=sid,
        semester_id=semester_id,
        code=code,
        name=name,
        credits=credits,
        color=color,  # type: ignore[arg-type]
        exclude_gpa=exclude_gpa,
        components=components,
    )


def build_demo_export() -> AppExport:
    """Return a brand-new demo snapshot (fresh objects on every call)."""
    sem1_id = "sem-demo-1"
    sem2_id = "sem-demo-2"
    sem3_id = "sem-demo-3"

    sem1 = Semester(
        id=sem1_id,
        name="HK1 2025–2026",
        subjects=[
            _subject(
                "sub-demo-101", sem1_id, "MAT101", "Giải tích 1", 3, "indigo",
                [
                    _component("cmp-101-1", "Chuyên cần", 0.1, 8.8),
                    _component("cmp-101-2", "Bài tập", 0.2, 8.2),
                    _component("cmp-101-3", "Giữa kỳ", 0.3, 7.5),
                    _component("cmp-101-4", "Cuối kỳ", 0.4, 7.0),
                ],
            ),
            _subject(
                "sub-demo-102", sem1_id, "PHY101", "Vật lý đại cương", 4, "blue",
                [
                    _component("cmp-102-1", "Chuyên cần", 0.1, 6.0),
                    _component("cmp-102-2", "Giữa kỳ", 0.3, 3.5),
                    _component("cmp-102-3", "Cuối kỳ", 0.6, 3.0),
                ],
                exclude_gpa=False,
            ),
            _subject(
                "sub-demo-103", sem1_id, "INF101", "Tin học cơ bản", 2, "cyan",
                [
                    _component("cmp-103-1", "Thực hành", 0.4, 9.5),
                    _component("cmp-103-2", "Cuối kỳ", 0.6, 9.2),
                ],
            ),
            _subject(
                "sub-demo-104", sem1_id, "ENG101", "Tiếng Anh 1", 3, "violet",
                [
                    _component("cmp-104-1", "Thường xuyên", 0.3, 8.0),
                    _component("cmp-104-2", "Giữa kỳ", 0.3, 7.5),
                    _component("cmp-104-3", "Cuối kỳ", 0.4, 7.8),
                ],
            ),
            _subject(
                "sub-demo-105", sem1_id, "PED101", "Giáo dục thể chất", 1, "emerald",
                [_component("cmp-105-1", "Thường xuyên", 1.0, 8.5)],
                exclude_gpa=True,
            ),
            _subject(
                "sub-demo-106", sem1_id, "DEF101", "Giáo dục quốc phòng", 2, "slate",
                [
                    _component("cmp-106-1", "Tiểu luận", 0.4, 9.0),
                    _component("cmp-106-2", "Cuối kỳ", 0.6, 9.0),
                ],
                exclude_gpa=True,
            ),
        ],
    )

    sem2 = Semester(
        id=sem2_id,
        name="HK2 2025–2026",
        subjects=[
            _subject(
                "sub-demo-201", sem2_id, "PHY101", "Vật lý đại cương (học lại)", 4, "blue",
                [
                    _component("cmp-201-1", "Chuyên cần", 0.1, 8.5),
                    _component("cmp-201-2", "Thực hành", 0.2, 8.5),
                    _component("cmp-201-3", "Cuối kỳ", 0.7, 8.2),
                ],
            ),
            _subject(
                "sub-demo-202", sem2_id, "MAT102", "Giải tích 2", 3, "indigo",
                [
                    _component("cmp-202-1", "Chuyên cần", 0.1, 8.5),
                    _component("cmp-202-2", "Bài tập", 0.2, 8.0),
                    _component("cmp-202-3", "Giữa kỳ", 0.3, 7.8),
                    _component("cmp-202-4", "Cuối kỳ", 0.4, 7.3),
                ],
            ),
            _subject(
                "sub-demo-203", sem2_id, "CSE201", "Cấu trúc dữ liệu & thuật toán", 4, "violet",
                [
                    _component("cmp-203-1", "Chuyên cần", 0.1, 9.0),
                    _component("cmp-203-2", "Bài tập", 0.2, 8.8),
                    _component("cmp-203-3", "Giữa kỳ", 0.3, 8.5),
                    _component("cmp-203-4", "Cuối kỳ", 0.4, 8.6),
                ],
            ),
            _subject(
                "sub-demo-204", sem2_id, "DBS201", "Cơ sở dữ liệu", 3, "amber",
                [
                    _component("cmp-204-1", "Chuyên cần", 0.1, 9.5),
                    _component("cmp-204-2", "Tiểu luận", 0.3, 9.0),
                    _component("cmp-204-3", "Cuối kỳ", 0.6, 8.8),
                ],
            ),
            _subject(
                "sub-demo-205", sem2_id, "ENG102", "Tiếng Anh 2", 3, "rose",
                [
                    _component("cmp-205-1", "Thường xuyên", 0.3, 8.0),
                    _component("cmp-205-2", "Giữa kỳ", 0.3, 7.6),
                    _component("cmp-205-3", "Cuối kỳ", 0.4, 7.9),
                ],
            ),
        ],
    )

    sem3 = Semester(
        id=sem3_id,
        name="HK1 2026–2027 (đang học)",
        subjects=[
            _subject(
                "sub-demo-301", sem3_id, "NET301", "Mạng máy tính", 4, "cyan",
                [
                    _component("cmp-301-1", "Chuyên cần", 0.1, 9.0),
                    _component("cmp-301-2", "Bài tập", 0.2, 8.0),
                    _component("cmp-301-3", "Giữa kỳ", 0.3, 7.5),
                    _component("cmp-301-4", "Cuối kỳ", 0.4, None),
                ],
            ),
            _subject(
                "sub-demo-302", sem3_id, "ML301", "Học máy", 4, "indigo",
                [
                    _component("cmp-302-1", "Chuyên cần", 0.1, 9.5),
                    _component("cmp-302-2", "Tiểu luận", 0.3, 8.5),
                    _component("cmp-302-3", "Cuối kỳ", 0.6, None),
                ],
            ),
            _subject(
                "sub-demo-303", sem3_id, "WEB301", "Thiết kế web", 3, "amber",
                [
                    _component("cmp-303-1", "Chuyên cần", 0.1, 10.0),
                    _component("cmp-303-2", "Đồ án", 0.5, 9.0),
                    _component("cmp-303-3", "Cuối kỳ", 0.4, None),
                ],
            ),
            _subject(
                "sub-demo-304", sem3_id, "ENG201", "Tiếng Anh 3", 2, "rose",
                [
                    _component("cmp-304-1", "Thường xuyên", 0.3, 8.5),
                    _component("cmp-304-2", "Cuối kỳ", 0.7, None),
                ],
            ),
        ],
    )

    settings = AppSettings(
        target_credits=130,
        is_demo=True,
        passing_score=5.0,
        grade_scale=default_grade_scale(),
    )
    return AppExport(settings=settings, semesters=[sem1, sem2, sem3])


def demo_subject_count() -> int:
    return sum(len(sem.subjects) for sem in build_demo_export().semesters)


# =============================================================================
# Pure GPA / CPA / What-If engine
# =============================================================================
PASSING_DEFAULT = 5.0
EPS = 1e-9

# Classification thresholds required by the product spec.
EXCELLENT = 3.6
GOOD = 3.2
FAIR = 2.5
AVERAGE = 2.0


# --------------------------------------------------------------------------- #
# Basic conversions
# --------------------------------------------------------------------------- #
def clamp_score(score: float | None, default: float = 0.0) -> float:
    """Clamp to 0..10 and round to one decimal (matches the UI step)."""
    if score is None:
        return default
    try:
        value = float(score)
    except (TypeError, ValueError):
        return default
    value = round(value, 1)
    return max(0.0, min(10.0, value))


def sorted_scale(settings: AppSettings) -> list[GradeScaleRule]:
    return sorted(settings.grade_scale, key=lambda row: row.min_score, reverse=True)


def to_letter(score: float | None, settings: AppSettings) -> LetterGrade:
    """Convert a 0..10 score to a letter using the editable scale."""
    if score is None:
        return "F"
    value = clamp_score(score)
    for row in sorted_scale(settings):
        if value + EPS >= row.min_score:
            return row.letter
    return "F"


def letter_to_grade_point(letter: LetterGrade, settings: AppSettings) -> float:
    rule = settings.rule_for(letter)
    return float(rule.grade_point) if rule else 0.0


def to_grade_point(score: float | None, settings: AppSettings) -> float:
    return letter_to_grade_point(to_letter(score, settings), settings)


def min_score_for_letter(letter: LetterGrade, settings: AppSettings) -> float:
    rule = settings.rule_for(letter)
    return float(rule.min_score) if rule else 0.0


def classify_gpa(gpa: float | None) -> str:
    """Academic classification (Vietnamese standard, four tiers per spec)."""
    if gpa is None:
        return "—"
    if gpa >= EXCELLENT:
        return "Xuất sắc"
    if gpa >= GOOD:
        return "Giỏi"
    if gpa >= FAIR:
        return "Khá"
    if gpa >= AVERAGE:
        return "Trung bình"
    return "Yếu"


def classification_tone(classification: str) -> str:
    """Semantic colour key; only Emerald/Amber/Rose are allowed for status."""
    return {
        "Xuất sắc": "emerald",
        "Giỏi": "emerald",
        "Khá": "cyan",
        "Trung bình": "amber",
        "Yếu": "rose",
    }.get(classification, "slate")


# --------------------------------------------------------------------------- #
# Subject-level scoring
# --------------------------------------------------------------------------- #
def total_weight(subject: Subject) -> float:
    return round(sum(c.weight for c in subject.components), 6)


def weights_valid(subject: Subject) -> bool:
    return bool(subject.components) and abs(total_weight(subject) - 1.0) < 1e-6


def weighted_average(subject: Subject) -> float | None:
    """Weighted score of the graded components, normalised over graded weight.

    Returns ``None`` when nothing has been graded yet.  The normalisation lets
    partially graded subjects show a meaningful running average.
    """
    graded = [c for c in subject.components if c.score is not None and c.weight > 0]
    if not graded:
        return None
    graded_weight = sum(c.weight for c in graded)
    if graded_weight <= 0:
        return None
    total = sum(float(c.score) * c.weight for c in graded)  # type: ignore[arg-type]
    return total / graded_weight


def is_effective_graded(subject: Subject, overrides: dict[str, float] | None) -> bool:
    """A subject counts toward GPA only when fully graded — or slider-projected."""
    if overrides and subject.id in overrides:
        return True
    return subject.is_fully_graded


def effective_score(subject: Subject, overrides: dict[str, float] | None) -> float | None:
    """Current score, or a What-If slider override when one is present."""
    if overrides and subject.id in overrides:
        return clamp_score(overrides[subject.id])
    return weighted_average(subject)


def is_passed(score: float | None, settings: AppSettings) -> bool:
    return score is not None and score + EPS >= settings.passing_score


def _group_key(subject: Subject) -> str:
    """Retakes/improvements share a course code; blank codes stay unique."""
    return f"code:{subject.code}" if subject.code else f"id:{subject.id}"


def _best_attempt(
    subjects: list[Subject],
    overrides: dict[str, float] | None,
    *,
    eligible=None,
) -> tuple[Subject | None, float | None]:
    best: Subject | None = None
    best_score: float | None = None
    for subject in subjects:
        if not is_effective_graded(subject, overrides):
            continue
        if eligible is not None and not eligible(subject):
            continue
        score = effective_score(subject, overrides)
        if score is None:
            continue
        if best_score is None or score > best_score:
            best, best_score = subject, score
    return best, best_score


# --------------------------------------------------------------------------- #
# Semester GPA
# --------------------------------------------------------------------------- #
@dataclass
class SemesterGpa:
    semester_id: str
    semester_name: str
    gpa: float | None
    gpa_credits: int
    passed_credits: int
    total_credits: int
    graded_count: int
    subject_count: int
    letter_counts: dict[str, int] = field(default_factory=dict)

    def as_dict(self) -> dict:
        return {
            "semester_id": self.semester_id,
            "semester_name": self.semester_name,
            "gpa": self.gpa,
            "gpa_credits": self.gpa_credits,
            "passed_credits": self.passed_credits,
            "total_credits": self.total_credits,
            "graded_count": self.graded_count,
            "subject_count": self.subject_count,
        }


def compute_semester_gpa(
    semester: Semester,
    settings: AppSettings,
    overrides: dict[str, float] | None = None,
) -> SemesterGpa:
    """GPA for one semester.

    * Only fully-graded (or slider-projected) non-excluded courses contribute.
    * Retakes inside the same semester are collapsed to the best attempt.
    * Subjects marked *exclude GPA* still earn credits when passed.
    """
    groups: dict[str, list[Subject]] = {}
    for subject in semester.subjects:
        groups.setdefault(_group_key(subject), []).append(subject)

    points = 0.0
    gpa_credits = 0
    passed_credits = 0
    total_credits = 0
    graded_count = 0
    letter_counts = {letter: 0 for letter in LETTER_ORDER}

    for attempts in groups.values():
        credits = max(s.credits for s in attempts)
        total_credits += credits

        _, best_score = _best_attempt(attempts, overrides)

        # Credits once per course code when passing.
        if is_passed(best_score, settings):
            passed_credits += credits

        gpa_subject, gpa_score = _best_attempt(
            attempts, overrides, eligible=lambda s: not s.exclude_gpa
        )
        if gpa_subject is not None and gpa_score is not None:
            gpa_credits += credits
            points += to_grade_point(gpa_score, settings) * credits
            letter_counts[to_letter(gpa_score, settings)] += 1
            graded_count += 1

    gpa = round(points / gpa_credits, 3) if gpa_credits else None
    return SemesterGpa(
        semester_id=semester.id,
        semester_name=semester.name,
        gpa=gpa,
        gpa_credits=gpa_credits,
        passed_credits=passed_credits,
        total_credits=total_credits,
        graded_count=graded_count,
        subject_count=len(groups),
        letter_counts=letter_counts,
    )


# --------------------------------------------------------------------------- #
# Cumulative CPA
# --------------------------------------------------------------------------- #
@dataclass
class CpaResult:
    cpa: float | None
    gpa_credits: int
    passed_credits: int
    total_credits: int
    classification: str
    letter_counts: dict[str, int]

    def as_dict(self) -> dict:
        return {
            "cpa": self.cpa,
            "gpa_credits": self.gpa_credits,
            "passed_credits": self.passed_credits,
            "total_credits": self.total_credits,
            "classification": self.classification,
            "letter_counts": self.letter_counts,
        }


def compute_cpa(
    semesters: list[Semester],
    settings: AppSettings,
    overrides: dict[str, float] | None = None,
) -> CpaResult:
    """Cumulative GPA across the whole programme.

    Improvement/retake handling: attempts sharing the same course ``code`` are
    collapsed to the highest score.  Credits are counted once per course.
    """
    groups: dict[str, list[Subject]] = {}
    for semester in semesters:
        for subject in semester.subjects:
            groups.setdefault(_group_key(subject), []).append(subject)

    points = 0.0
    gpa_credits = 0
    passed_credits = 0
    total_credits = 0
    letter_counts = {letter: 0 for letter in LETTER_ORDER}

    for attempts in groups.values():
        credits = max(s.credits for s in attempts)
        total_credits += credits

        _, best_score = _best_attempt(attempts, overrides)
        if is_passed(best_score, settings):
            passed_credits += credits

        gpa_subject, gpa_score = _best_attempt(
            attempts, overrides, eligible=lambda s: not s.exclude_gpa
        )
        if gpa_subject is not None and gpa_score is not None:
            gpa_credits += credits
            points += to_grade_point(gpa_score, settings) * credits
            letter_counts[to_letter(gpa_score, settings)] += 1

    cpa = round(points / gpa_credits, 3) if gpa_credits else None
    return CpaResult(
        cpa=cpa,
        gpa_credits=gpa_credits,
        passed_credits=passed_credits,
        total_credits=total_credits,
        classification=classify_gpa(cpa),
        letter_counts=letter_counts,
    )


# --------------------------------------------------------------------------- #
# Aggregates used by the dashboard / landing
# --------------------------------------------------------------------------- #
def gpa_trend(semesters: list[Semester], settings: AppSettings) -> list[dict]:
    """One entry per semester; ``gpa`` may be ``None`` for in-progress terms."""
    return [
        {
            "semester_id": semester.id,
            "name": semester.name,
            "short": _short_semester_name(semester.name),
            "gpa": compute_semester_gpa(semester, settings).gpa,
        }
        for semester in semesters
    ]


def letter_distribution(semesters: list[Semester], settings: AppSettings) -> dict[str, int]:
    """Distribution of letter grades using the *best* attempt per course."""
    counts = {letter: 0 for letter in LETTER_ORDER}
    groups: dict[str, list[Subject]] = {}
    for semester in semesters:
        for subject in semester.subjects:
            groups.setdefault(_group_key(subject), []).append(subject)

    for attempts in groups.values():
        _, best_score = _best_attempt(
            attempts, None, eligible=lambda s: not s.exclude_gpa
        )
        if best_score is not None:
            counts[to_letter(best_score, settings)] += 1
    return counts


def latest_semester_gpa(semesters: list[Semester], settings: AppSettings) -> float | None:
    for semester in reversed(semesters):
        result = compute_semester_gpa(semester, settings)
        if result.gpa is not None:
            return result.gpa
    return None


def all_subjects(semesters: list[Semester]) -> list[Subject]:
    return [subject for semester in semesters for subject in semester.subjects]


def credits_remaining(settings: AppSettings, cpa: CpaResult) -> int:
    return max(0, settings.target_credits - cpa.passed_credits)


def credits_progress(settings: AppSettings, cpa: CpaResult) -> float:
    if settings.target_credits <= 0:
        return 0.0
    return max(0.0, min(1.0, cpa.passed_credits / settings.target_credits))


def _short_semester_name(name: str) -> str:
    """Compact chart label: 'HK1 2026–2027 (đang học)' -> 'HK1 26–27'."""
    cleaned = name.replace("(đang học)", "").strip()
    import re

    match = re.match(r"(HK\s*\d)\s*(\d{4})\s*[–-]\s*(\d{4})", cleaned, re.IGNORECASE)
    if match:
        term = match.group(1).replace(" ", "")
        return f"{term} {match.group(2)[2:]}–{match.group(3)[2:]}"
    return cleaned[:14]


# --------------------------------------------------------------------------- #
# What-If / Target calculator
# --------------------------------------------------------------------------- #
@dataclass
class WhatIfTarget:
    targets: dict[str, float | None]
    pass_target: float | None
    can_pass: bool
    fully_graded: bool
    ungraded_weight: float
    locked_score: float
    total_weight: float


def compute_what_if_target(subject: Subject, settings: AppSettings) -> WhatIfTarget:
    """Minimum uniform score on the remaining components for each milestone.

    With ``locked`` = Σ(score·weight) of graded parts and ``unlocked`` = Σweight
    of ungraded parts, reaching overall target ``T`` needs::

        x = (T · total_weight − locked) / unlocked
    """
    total = total_weight(subject)
    if not subject.components or total <= 0:
        return WhatIfTarget({}, None, False, False, 0.0, 0.0, total)

    graded = [c for c in subject.components if c.score is not None]
    pending = [c for c in subject.components if c.score is None]
    locked = sum(float(c.score) * c.weight for c in graded)  # type: ignore[arg-type]
    unlocked = sum(c.weight for c in pending)

    if not pending:
        current = weighted_average(subject)
        return WhatIfTarget(
            {letter: None for letter in TARGET_LETTERS},
            None,
            is_passed(current, settings),
            True,
            0.0,
            round(locked, 4),
            total,
        )

    def required(threshold: float) -> float | None:
        if unlocked <= 0:
            return None
        value = (threshold * total - locked) / unlocked
        if value > 10.0 + 1e-9:
            return None
        if value <= 1e-9:
            return 0.0
        return round(value, 1)

    targets = {letter: required(min_score_for_letter(letter, settings)) for letter in TARGET_LETTERS}
    pass_target = required(settings.passing_score)
    return WhatIfTarget(
        targets=targets,
        pass_target=pass_target,
        can_pass=pass_target is not None,
        fully_graded=False,
        ungraded_weight=round(unlocked, 6),
        locked_score=round(locked, 4),
        total_weight=total,
    )


# --------------------------------------------------------------------------- #
# Formatting helpers
# --------------------------------------------------------------------------- #
def fmt(value: float | None, decimals: int = 2) -> str:
    if value is None:
        return "—"
    return f"{value:.{decimals}f}"


def fmt_signed(value: float | None, decimals: int = 2) -> str:
    if value is None:
        return "—"
    return f"{value:+.{decimals}f}"


# =============================================================================
# SQLite storage + JSON export/import
# =============================================================================
DEFAULT_DB_NAME = "gradeflow.db"

_SCHEMA = """
CREATE TABLE IF NOT EXISTS app_settings (
    id      INTEGER PRIMARY KEY CHECK (id = 1),
    payload TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS semesters (
    id         TEXT PRIMARY KEY,
    name       TEXT NOT NULL,
    start_date TEXT,
    created_at INTEGER NOT NULL,
    position   INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS subjects (
    id          TEXT PRIMARY KEY,
    semester_id TEXT NOT NULL REFERENCES semesters(id) ON DELETE CASCADE,
    code        TEXT NOT NULL DEFAULT '',
    name        TEXT NOT NULL,
    credits     INTEGER NOT NULL,
    exclude_gpa INTEGER NOT NULL DEFAULT 0,
    color       TEXT NOT NULL DEFAULT 'indigo',
    note        TEXT NOT NULL DEFAULT '',
    position    INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS components (
    id         TEXT PRIMARY KEY,
    subject_id TEXT NOT NULL REFERENCES subjects(id) ON DELETE CASCADE,
    name       TEXT NOT NULL,
    weight     REAL NOT NULL DEFAULT 0,
    score      REAL,
    position   INTEGER NOT NULL DEFAULT 0
);

CREATE INDEX IF NOT EXISTS idx_subjects_semester ON subjects(semester_id);
CREATE INDEX IF NOT EXISTS idx_components_subject ON components(subject_id);
"""


def default_db_path() -> Path:
    """``gradeflow_py/gradeflow.db`` by default, overridable via env."""
    override = os.environ.get("GRADEFLOW_DB")
    if override:
        return Path(override)
    return Path(__file__).resolve().parent / DEFAULT_DB_NAME


class Storage:
    def __init__(self, db_path: str | Path | None = None, *, seed_if_empty: bool = True) -> None:
        self.db_path = Path(db_path) if db_path else default_db_path()
        if str(self.db_path) != ":memory:":
            self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._initialize(seed_if_empty=seed_if_empty)

    # ------------------------------------------------------------------ #
    # Connection / schema
    # ------------------------------------------------------------------ #
    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        conn = sqlite3.connect(str(self.db_path), timeout=15)
        conn.row_factory = sqlite3.Row
        try:
            conn.execute("PRAGMA foreign_keys = ON")
            conn.execute("PRAGMA journal_mode = WAL")
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    def _initialize(self, *, seed_if_empty: bool) -> None:
        with self._connect() as conn:
            conn.executescript(_SCHEMA)
            row = conn.execute("SELECT 1 FROM app_settings WHERE id = 1").fetchone()
            if row is None:
                conn.execute(
                    "INSERT INTO app_settings (id, payload) VALUES (1, ?)",
                    (AppSettings().model_dump_json(),),
                )
                if seed_if_empty:
                    self._write_export(conn, build_demo_export())

    # ------------------------------------------------------------------ #
    # Settings
    # ------------------------------------------------------------------ #
    def get_settings(self) -> AppSettings:
        with self._connect() as conn:
            row = conn.execute("SELECT payload FROM app_settings WHERE id = 1").fetchone()
        if row is None:
            return AppSettings()
        try:
            return AppSettings.model_validate_json(row["payload"])
        except Exception:
            return AppSettings()

    def save_settings(self, settings: AppSettings) -> AppSettings:
        validated = AppSettings.model_validate(settings.model_dump())
        with self._connect() as conn:
            conn.execute(
                "INSERT INTO app_settings (id, payload) VALUES (1, ?) "
                "ON CONFLICT(id) DO UPDATE SET payload = excluded.payload",
                (validated.model_dump_json(),),
            )
        return validated

    # ------------------------------------------------------------------ #
    # Reading
    # ------------------------------------------------------------------ #
    def _read_semesters(self, conn: sqlite3.Connection) -> list[Semester]:
        sem_rows = conn.execute(
            "SELECT * FROM semesters ORDER BY position, created_at, rowid"
        ).fetchall()
        semesters: list[Semester] = []
        for sem_row in sem_rows:
            sub_rows = conn.execute(
                "SELECT * FROM subjects WHERE semester_id = ? ORDER BY position, rowid",
                (sem_row["id"],),
            ).fetchall()
            subjects: list[Subject] = []
            for sub_row in sub_rows:
                comp_rows = conn.execute(
                    "SELECT * FROM components WHERE subject_id = ? ORDER BY position, rowid",
                    (sub_row["id"],),
                ).fetchall()
                components = [
                    GradeComponent(
                        id=c["id"],
                        name=c["name"],
                        weight=c["weight"],
                        score=c["score"],
                    )
                    for c in comp_rows
                ]
                subjects.append(
                    Subject(
                        id=sub_row["id"],
                        semester_id=sub_row["semester_id"],
                        code=sub_row["code"],
                        name=sub_row["name"],
                        credits=sub_row["credits"],
                        exclude_gpa=bool(sub_row["exclude_gpa"]),
                        color=sub_row["color"],
                        note=sub_row["note"],
                        components=components,
                    )
                )
            semesters.append(
                Semester(
                    id=sem_row["id"],
                    name=sem_row["name"],
                    start_date=sem_row["start_date"],
                    subjects=subjects,
                    created_at=sem_row["created_at"],
                )
            )
        return semesters

    def list_semesters(self) -> list[Semester]:
        with self._connect() as conn:
            return self._read_semesters(conn)

    def get_semester(self, semester_id: str) -> Semester | None:
        for semester in self.list_semesters():
            if semester.id == semester_id:
                return semester
        return None

    def get_subject(self, subject_id: str) -> Subject | None:
        for semester in self.list_semesters():
            for subject in semester.subjects:
                if subject.id == subject_id:
                    return subject
        return None

    def find_semester_of_subject(self, subject_id: str) -> str | None:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT semester_id FROM subjects WHERE id = ?", (subject_id,)
            ).fetchone()
        return row["semester_id"] if row else None

    def subject_count(self) -> int:
        with self._connect() as conn:
            row = conn.execute("SELECT COUNT(*) AS n FROM subjects").fetchone()
        return int(row["n"])

    # ------------------------------------------------------------------ #
    # Semester mutations
    # ------------------------------------------------------------------ #
    def add_semester(self, name: str) -> Semester:
        name = name.strip() or "Học kỳ mới"
        semester = Semester(name=name)
        with self._connect() as conn:
            position = conn.execute(
                "SELECT COALESCE(MAX(position), -1) + 1 AS p FROM semesters"
            ).fetchone()["p"]
            conn.execute(
                "INSERT INTO semesters (id, name, start_date, created_at, position) "
                "VALUES (?, ?, ?, ?, ?)",
                (semester.id, semester.name, semester.start_date, semester.created_at, position),
            )
        return semester

    def rename_semester(self, semester_id: str, name: str) -> bool:
        name = name.strip()
        if not name:
            return False
        with self._connect() as conn:
            cursor = conn.execute(
                "UPDATE semesters SET name = ? WHERE id = ?", (name, semester_id)
            )
        return cursor.rowcount > 0

    def delete_semester(self, semester_id: str) -> bool:
        with self._connect() as conn:
            cursor = conn.execute("DELETE FROM semesters WHERE id = ?", (semester_id,))
        return cursor.rowcount > 0

    # ------------------------------------------------------------------ #
    # Subject mutations
    # ------------------------------------------------------------------ #
    def _insert_subject(
        self, conn: sqlite3.Connection, semester_id: str, subject: Subject, position: int
    ) -> None:
        conn.execute(
            "INSERT INTO subjects (id, semester_id, code, name, credits, exclude_gpa, "
            "color, note, position) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                subject.id,
                semester_id,
                subject.code,
                subject.name,
                subject.credits,
                int(subject.exclude_gpa),
                subject.color,
                subject.note,
                position,
            ),
        )
        for idx, component in enumerate(subject.components):
            conn.execute(
                "INSERT INTO components (id, subject_id, name, weight, score, position) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                (component.id, subject.id, component.name, component.weight, component.score, idx),
            )

    def add_subject(self, semester_id: str, subject: Subject) -> Subject:
        subject = Subject.model_validate(
            {**subject.model_dump(), "semester_id": semester_id}
        )
        with self._connect() as conn:
            exists = conn.execute(
                "SELECT 1 FROM semesters WHERE id = ?", (semester_id,)
            ).fetchone()
            if exists is None:
                raise ValueError(f"Không tìm thấy học kỳ: {semester_id}")
            position = conn.execute(
                "SELECT COALESCE(MAX(position), -1) + 1 AS p FROM subjects "
                "WHERE semester_id = ?",
                (semester_id,),
            ).fetchone()["p"]
            self._insert_subject(conn, semester_id, subject, position)
        return subject

    def update_subject(self, subject: Subject) -> Subject:
        semester_id = subject.semester_id or self.find_semester_of_subject(subject.id)
        if not semester_id:
            raise ValueError(f"Không tìm thấy môn học: {subject.id}")
        subject = Subject.model_validate(
            {**subject.model_dump(), "semester_id": semester_id}
        )
        with self._connect() as conn:
            row = conn.execute(
                "SELECT position FROM subjects WHERE id = ?", (subject.id,)
            ).fetchone()
            if row is None:
                raise ValueError(f"Không tìm thấy môn học: {subject.id}")
            conn.execute(
                "UPDATE subjects SET code = ?, name = ?, credits = ?, exclude_gpa = ?, "
                "color = ?, note = ?, semester_id = ? WHERE id = ?",
                (
                    subject.code,
                    subject.name,
                    subject.credits,
                    int(subject.exclude_gpa),
                    subject.color,
                    subject.note,
                    semester_id,
                    subject.id,
                ),
            )
            conn.execute("DELETE FROM components WHERE subject_id = ?", (subject.id,))
            for idx, component in enumerate(subject.components):
                conn.execute(
                    "INSERT INTO components (id, subject_id, name, weight, score, position) "
                    "VALUES (?, ?, ?, ?, ?, ?)",
                    (
                        component.id,
                        subject.id,
                        component.name,
                        component.weight,
                        component.score,
                        idx,
                    ),
                )
        return subject

    def delete_subject(self, subject_id: str) -> bool:
        with self._connect() as conn:
            cursor = conn.execute("DELETE FROM subjects WHERE id = ?", (subject_id,))
        return cursor.rowcount > 0

    # ------------------------------------------------------------------ #
    # Export / Import / Reset
    # ------------------------------------------------------------------ #
    def export_state(self) -> AppExport:
        return AppExport(settings=self.get_settings(), semesters=self.list_semesters())

    def export_json(self, *, indent: int = 2) -> str:
        return self.export_state().model_dump_json(indent=indent)

    def _write_export(self, conn: sqlite3.Connection, export: AppExport) -> None:
        conn.execute("DELETE FROM components")
        conn.execute("DELETE FROM subjects")
        conn.execute("DELETE FROM semesters")
        conn.execute(
            "INSERT INTO app_settings (id, payload) VALUES (1, ?) "
            "ON CONFLICT(id) DO UPDATE SET payload = excluded.payload",
            (export.settings.model_dump_json(),),
        )
        for sem_idx, semester in enumerate(export.semesters):
            conn.execute(
                "INSERT INTO semesters (id, name, start_date, created_at, position) "
                "VALUES (?, ?, ?, ?, ?)",
                (
                    semester.id,
                    semester.name,
                    semester.start_date,
                    semester.created_at,
                    sem_idx,
                ),
            )
            for sub_idx, subject in enumerate(semester.subjects):
                subject.semester_id = semester.id
                self._insert_subject(conn, semester.id, subject, sub_idx)

    def replace_all(self, export: AppExport) -> AppExport:
        validated = AppExport.model_validate(export.model_dump())
        with self._connect() as conn:
            self._write_export(conn, validated)
        return validated

    def import_json(self, raw: str | bytes, *, mark_as_user_data: bool = True) -> AppExport:
        export = AppExport.from_json(raw)
        if mark_as_user_data:
            export.settings.is_demo = False
        return self.replace_all(export)

    def clear_all(self) -> None:
        """Delete every semester, keep settings but leave demo mode."""
        settings = self.get_settings()
        settings.is_demo = False
        with self._connect() as conn:
            conn.execute("DELETE FROM components")
            conn.execute("DELETE FROM subjects")
            conn.execute("DELETE FROM semesters")
            conn.execute(
                "UPDATE app_settings SET payload = ? WHERE id = 1",
                (settings.model_dump_json(),),
            )

    def load_demo(self) -> AppExport:
        demo = build_demo_export()
        return self.replace_all(demo)

    @staticmethod
    def now_ms() -> int:
        return int(time.time() * 1000)


# =============================================================================
# Design system: theme CSS, helpers
# =============================================================================
# --------------------------------------------------------------------------- #
# Palette
# --------------------------------------------------------------------------- #
SAPPHIRE = "#3B82F6"
CYAN = "#38BDF8"
EMERALD = "#10B981"
AMBER = "#F59E0B"
ROSE = "#F43F5E"
SILVER = "#D4DAE3"

LETTER_COLORS: dict[str, str] = {
    "A+": EMERALD,
    "A": "#34D399",
    "B+": CYAN,
    "B": "#60A5FA",
    "C+": "#818CF8",
    "C": "#94A3B8",
    "D+": AMBER,
    "D": "#FB923C",
    "F": ROSE,
}

COLOR_HEX: dict[str, str] = {
    "indigo": "#818CF8",
    "violet": "#A78BFA",
    "blue": "#60A5FA",
    "cyan": CYAN,
    "emerald": EMERALD,
    "amber": AMBER,
    "rose": ROSE,
    "slate": "#94A3B8",
}

THEME_HEAD = """
<link rel="preconnect" href="https://fonts.googleapis.com">
<link rel="preconnect" href="https://fonts.gstatic.com" crossorigin>
<link href="https://fonts.googleapis.com/css2?family=Be+Vietnam+Pro:wght@300;400;500;600;700;800&family=JetBrains+Mono:wght@400;500;600;700;800&display=swap" rel="stylesheet">
<style>
:root{
  --gf-bg:#05060A; --gf-bg-2:#080A10; --gf-card:rgba(255,255,255,.03);
  --gf-card-2:rgba(255,255,255,.045); --gf-border:rgba(255,255,255,.08);
  --gf-border-strong:rgba(255,255,255,.14); --gf-text:#F4F6FA;
  --gf-muted:#9AA3B2; --gf-subtle:#5E6776;
  --gf-sapphire:#3B82F6; --gf-cyan:#38BDF8; --gf-emerald:#10B981;
  --gf-amber:#F59E0B; --gf-rose:#F43F5E; --gf-silver:#D4DAE3;
  --gf-radius:20px; --gf-inset:inset 0 1px 0 0 rgba(255,255,255,.08);
  --gf-shadow:0 24px 70px -34px rgba(0,0,0,.9);
}
html,body,.nicegui-content,.q-page{background:var(--gf-bg)!important;color:var(--gf-text);}
body{
  font-family:'Be Vietnam Pro',ui-sans-serif,system-ui,-apple-system,'Segoe UI',sans-serif!important;
  -webkit-font-smoothing:antialiased;text-rendering:optimizeLegibility;
  background-image:
    radial-gradient(circle at 50% -10%, rgba(59,130,246,.10), transparent 46%),
    radial-gradient(circle at 92% 8%, rgba(56,189,248,.06), transparent 38%),
    radial-gradient(rgba(255,255,255,.018) 1px, transparent 1px)!important;
  background-size:100% 100%,100% 100%,22px 22px!important;
  background-attachment:fixed!important;
}
body.body--dark{background-color:var(--gf-bg)!important;}
.nicegui-content{padding:0!important;}
.q-layout,.q-page-container,.q-page{background:transparent!important;}
::selection{background:rgba(56,189,248,.28);color:#fff;}
*{scrollbar-width:thin;scrollbar-color:rgba(255,255,255,.16) transparent;}
*::-webkit-scrollbar{width:9px;height:9px}
*::-webkit-scrollbar-thumb{background:rgba(255,255,255,.14);border-radius:99px}
*::-webkit-scrollbar-track{background:transparent}

.gf-num,.gf-number{font-family:'JetBrains Mono',ui-monospace,SFMono-Regular,Consolas,monospace;font-variant-numeric:tabular-nums;font-feature-settings:'tnum' 1;}

/* ---------------- App shell ---------------- */
.gf-app{min-height:100dvh;background:transparent;}
.gf-ambient{position:fixed;inset:0;z-index:0;pointer-events:none;
  background:
   radial-gradient(900px 520px at 18% -10%, rgba(59,130,246,.14), transparent 60%),
   radial-gradient(760px 460px at 92% 4%, rgba(56,189,248,.09), transparent 62%),
   radial-gradient(700px 520px at 60% 110%, rgba(99,102,241,.07), transparent 65%);
}
.gf-sidebar{
  position:fixed;inset:0 auto 0 0;width:248px;z-index:30;
  display:flex;flex-direction:column;gap:8px;padding:26px 18px 20px;
  background:linear-gradient(180deg, rgba(9,11,17,.86), rgba(5,6,10,.92));
  border-right:1px solid var(--gf-border);backdrop-filter:blur(22px);
}
.gf-brand{display:flex;align-items:center;gap:11px;padding:2px 8px 22px;}
.gf-brand .gf-logo{width:38px;height:38px;flex:0 0 auto;filter:drop-shadow(0 0 18px rgba(56,189,248,.35));}
.gf-brand-name{font-family:'Be Vietnam Pro',sans-serif;font-weight:800;font-size:19px;letter-spacing:-.03em;color:#fff;line-height:1;}
.gf-brand-sub{font-size:10.5px;letter-spacing:.16em;text-transform:uppercase;color:var(--gf-subtle);margin-top:5px;}
.gf-nav{display:flex;flex-direction:column;gap:4px;margin-top:6px;}
.gf-nav-label{font-size:10px;letter-spacing:.18em;text-transform:uppercase;color:var(--gf-subtle);padding:10px 12px 6px;}
.gf-nav-item{
  position:relative;display:flex;align-items:center;gap:12px;
  padding:11px 13px;border-radius:13px;color:var(--gf-muted);text-decoration:none;
  font-size:13.5px;font-weight:500;transition:background .18s ease,color .18s ease,transform .18s ease;
  border:1px solid transparent;
}
.gf-nav-item .material-symbols-rounded,.gf-nav-item .material-icons{font-size:20px;opacity:.85;}
.gf-nav-item:hover{background:rgba(255,255,255,.045);color:var(--gf-text);}
.gf-nav-item.is-active{
  color:#EAF6FF;background:linear-gradient(100deg,rgba(59,130,246,.20),rgba(56,189,248,.07) 70%,transparent);
  border-color:rgba(96,165,250,.22);box-shadow:var(--gf-inset);
}
.gf-nav-item.is-active::before{content:'';position:absolute;left:-18px;top:22%;bottom:22%;width:3px;border-radius:99px;background:linear-gradient(#38BDF8,#3B82F6);box-shadow:0 0 14px rgba(56,189,248,.7);}
.gf-sidebar-foot{margin-top:auto;padding:14px 10px 4px;border-top:1px solid rgba(255,255,255,.06);}
.gf-sidebar-note{font-size:11px;line-height:1.55;color:var(--gf-subtle);}
.gf-home-link{display:flex;align-items:center;gap:9px;font-size:12.5px;color:var(--gf-muted);text-decoration:none;padding:9px 12px;border-radius:11px;border:1px solid transparent;transition:.18s ease;}
.gf-home-link:hover{color:#fff;background:rgba(255,255,255,.04);border-color:var(--gf-border);}

.gf-main{position:relative;z-index:1;min-height:100dvh;margin-left:248px;}
.gf-page{max-width:1220px;margin:0 auto;padding:38px 40px 70px;}
.gf-mobilebar{display:none;}
.gf-dock{display:none;}

@media (max-width: 900px){
  .gf-sidebar{display:none;}
  .gf-main{margin-left:0;padding-bottom:102px;}
  .gf-page{padding:18px 16px 40px;}
  .gf-mobilebar{
    display:flex;align-items:center;justify-content:space-between;
    position:sticky;top:0;z-index:25;padding:12px 16px;
    background:rgba(5,6,10,.72);backdrop-filter:blur(18px);
    border-bottom:1px solid rgba(255,255,255,.06);
  }
  .gf-mobilebar .gf-brand{padding:0;}
  .gf-mobilebar .gf-brand .gf-logo{width:30px;height:30px;}
  .gf-mobilebar .gf-brand-name{font-size:16px;}
  .gf-mobilebar .gf-brand-sub{display:none;}
  .gf-mobile-page{font-size:12px;color:var(--gf-muted);letter-spacing:.02em;}
  .gf-dock{
    display:flex;position:fixed;z-index:40;left:12px;right:12px;bottom:14px;
    padding:8px;gap:2px;border-radius:22px;
    background:rgba(10,12,18,.78);border:1px solid rgba(255,255,255,.10);
    box-shadow:0 24px 60px -18px rgba(0,0,0,.9), var(--gf-inset);
    backdrop-filter:blur(24px);
  }
  .gf-dock a{
    flex:1;display:flex;flex-direction:column;align-items:center;gap:3px;padding:8px 4px 7px;
    border-radius:16px;text-decoration:none;color:var(--gf-subtle);font-size:10.5px;font-weight:500;
    transition:.18s ease;border:1px solid transparent;
  }
  .gf-dock a .material-symbols-rounded,.gf-dock a .material-icons{font-size:22px;}
  .gf-dock a.is-active{color:#EAF6FF;background:linear-gradient(160deg,rgba(59,130,246,.22),rgba(56,189,248,.08));border-color:rgba(96,165,250,.20);}
  .gf-dock a.is-active span:last-child{color:#BAE6FD;}
}

/* ---------------- Page heading ---------------- */
.gf-head{display:flex;align-items:flex-end;justify-content:space-between;gap:18px;flex-wrap:wrap;margin-bottom:26px;}
.gf-eyebrow{font-size:10.5px;letter-spacing:.2em;text-transform:uppercase;color:var(--gf-cyan);font-weight:600;margin-bottom:9px;}
.gf-h1{font-family:'Be Vietnam Pro',sans-serif;font-size:clamp(25px,3vw,33px);font-weight:800;letter-spacing:-.035em;line-height:1.08;margin:0;color:#fff;}
.gf-sub{color:var(--gf-muted);font-size:13.5px;line-height:1.6;margin-top:9px;max-width:640px;}
.gf-actions{display:flex;align-items:center;gap:9px;flex-wrap:wrap;}

/* ---------------- Surfaces ---------------- */
.gf-card{
  background:var(--gf-card);border:1px solid var(--gf-border);border-radius:var(--gf-radius);
  box-shadow:var(--gf-inset), var(--gf-shadow);backdrop-filter:blur(20px);
  -webkit-backdrop-filter:blur(20px);overflow:hidden;
}
.gf-card-pad{padding:22px 22px 20px;}
.gf-card-sub{background:rgba(255,255,255,.022);border:1px solid rgba(255,255,255,.06);border-radius:16px;}
.gf-kpi{padding:19px 20px 17px;position:relative;overflow:hidden;transition:border-color .25s ease,transform .25s ease;}
.gf-kpi:hover{border-color:rgba(255,255,255,.14);transform:translateY(-1px);}
.gf-spotlight::after{content:'';position:absolute;inset:0;pointer-events:none;opacity:0;transition:opacity .28s ease;
  background:radial-gradient(340px circle at var(--mx,50%) var(--my,0%), rgba(56,189,248,.10), transparent 55%);}
.gf-spotlight:hover::after{opacity:1;}
.gf-kpi-top{display:flex;align-items:center;justify-content:space-between;gap:10px;}
.gf-kpi-label{font-size:11.5px;letter-spacing:.09em;text-transform:uppercase;color:var(--gf-muted);font-weight:600;}
.gf-kpi-icon{width:31px;height:31px;border-radius:10px;display:grid;place-items:center;background:rgba(255,255,255,.045);border:1px solid rgba(255,255,255,.07);color:var(--gf-silver);}
.gf-kpi-icon .material-symbols-rounded{font-size:17px;}
.gf-kpi-value{font-family:'JetBrains Mono',ui-monospace,SFMono-Regular,Consolas,monospace;font-weight:800;font-size:34px;line-height:1.05;letter-spacing:-.045em;margin-top:14px;color:#fff;}
.gf-kpi-value .unit{font-size:15px;color:var(--gf-subtle);font-weight:600;letter-spacing:0;margin-left:3px;}
.gf-kpi-foot{display:flex;align-items:center;gap:8px;margin-top:10px;font-size:12px;color:var(--gf-muted);min-height:20px;}

.gf-badge{display:inline-flex;align-items:center;gap:5px;padding:4px 9px;border-radius:999px;font-size:10.5px;font-weight:700;letter-spacing:.03em;border:1px solid transparent;line-height:1.3;}
.gf-badge .dot{width:5px;height:5px;border-radius:99px;background:currentColor;}
.gf-badge.emerald{color:#6EE7B7;background:rgba(16,185,129,.12);border-color:rgba(16,185,129,.28);}
.gf-badge.amber{color:#FCD34D;background:rgba(245,158,11,.12);border-color:rgba(245,158,11,.28);}
.gf-badge.rose{color:#FDA4AF;background:rgba(244,63,94,.12);border-color:rgba(244,63,94,.28);}
.gf-badge.cyan{color:#7DD3FC;background:rgba(56,189,248,.11);border-color:rgba(56,189,248,.26);}
.gf-badge.sapphire{color:#93C5FD;background:rgba(59,130,246,.13);border-color:rgba(59,130,246,.28);}
.gf-badge.silver{color:#CBD5E1;background:rgba(255,255,255,.05);border-color:rgba(255,255,255,.10);}
.gf-badge.slate{color:#94A3B8;background:rgba(148,163,184,.10);border-color:rgba(148,163,184,.22);}
.gf-badge.violet{color:#C4B5FD;background:rgba(139,92,246,.12);border-color:rgba(139,92,246,.25);}

/* ---------------- Buttons (Qt/Quasar overrides) ---------------- */
.gf-btn{min-height:38px!important;padding:0 16px!important;border-radius:12px!important;font-family:inherit!important;
  font-weight:600!important;font-size:13px!important;letter-spacing:.005em!important;text-transform:none!important;
  box-shadow:none!important;transition:transform .16s ease,box-shadow .2s ease,background .2s ease,border-color .2s ease!important;}
.gf-btn:hover{transform:translateY(-1px);}
.gf-btn .q-icon{font-size:17px!important;margin-right:2px;}
.gf-btn-primary{color:#021018!important;background:linear-gradient(135deg,#38BDF8 0%,#3B82F6 58%,#2563EB 100%)!important;
  box-shadow:0 10px 30px -12px rgba(56,189,248,.65), inset 0 1px 0 rgba(255,255,255,.42)!important;border:1px solid rgba(125,211,252,.45)!important;}
.gf-btn-primary:hover{box-shadow:0 14px 38px -12px rgba(56,189,248,.8), inset 0 1px 0 rgba(255,255,255,.5)!important;}
.gf-btn-ghost{color:#DDE5F0!important;background:rgba(255,255,255,.045)!important;border:1px solid rgba(255,255,255,.11)!important;}
.gf-btn-ghost:hover{background:rgba(255,255,255,.075)!important;border-color:rgba(255,255,255,.18)!important;}
.gf-btn-danger{color:#FDA4AF!important;background:rgba(244,63,94,.09)!important;border:1px solid rgba(244,63,94,.26)!important;}
.gf-btn-danger:hover{background:rgba(244,63,94,.15)!important;}
.gf-btn-quiet{color:var(--gf-muted)!important;background:transparent!important;border:1px solid transparent!important;padding:0 10px!important;}
.gf-btn-quiet:hover{color:#fff!important;background:rgba(255,255,255,.05)!important;}
.gf-btn-sm{min-height:30px!important;font-size:12px!important;padding:0 11px!important;border-radius:9px!important;}

/* ---------------- Inputs ---------------- */
.gf-input .q-field__control{background:rgba(255,255,255,.035)!important;border-radius:12px!important;min-height:44px;}
.gf-input.q-field--outlined .q-field__control:before{border:1px solid rgba(255,255,255,.10)!important;border-radius:12px!important;}
.gf-input.q-field--outlined .q-field__control:hover:before{border-color:rgba(255,255,255,.18)!important;}
.gf-input.q-field--outlined.q-field--focused .q-field__control:after{border:1px solid rgba(56,189,248,.55)!important;border-radius:12px!important;}
.gf-input .q-field__native,.gf-input .q-field__input{color:#F4F6FA!important;font-family:inherit!important;font-size:13.5px!important;}
.gf-input .q-field__label{color:var(--gf-muted)!important;font-size:12.5px!important;}
.gf-input .q-field__marginal{color:var(--gf-subtle)!important;}
.gf-select .q-field__control{background:rgba(255,255,255,.035)!important;border-radius:12px!important;}
.gf-field-label{font-size:11px;letter-spacing:.09em;text-transform:uppercase;color:var(--gf-muted);font-weight:600;margin-bottom:6px;}
.q-menu{background:#0B0E15!important;color:var(--gf-text)!important;border:1px solid rgba(255,255,255,.10)!important;border-radius:14px!important;box-shadow:0 30px 80px -20px rgba(0,0,0,.9)!important;}
.q-item{color:#CBD5E1!important;font-size:13px!important;}
.q-item.q-item--active,.q-item:hover{background:rgba(56,189,248,.10)!important;color:#fff!important;}

/* Slider */
.q-slider__track{background:rgba(255,255,255,.09)!important;height:5px!important;}
.q-slider__track-fill,.q-slider__selection{background:linear-gradient(90deg,#38BDF8,#3B82F6)!important;}
.q-slider__thumb{color:#38BDF8!important;}
.q-slider__thumb-shape{box-shadow:0 0 0 5px rgba(56,189,248,.15),0 6px 16px rgba(0,0,0,.5)!important;}
.q-slider__pin{color:#38BDF8!important;font-variant-numeric:tabular-nums;}

/* Switch */
.q-toggle__track{background:rgba(255,255,255,.10)!important;}
.q-toggle__inner--truthy .q-toggle__track{background:rgba(56,189,248,.28)!important;}
.q-toggle__inner--truthy .q-toggle__thumb{color:#38BDF8!important;}
.q-toggle__label{color:var(--gf-muted)!important;font-size:12.5px!important;}

/* Dialogs */
.q-dialog .q-card{background:linear-gradient(180deg,#0C1018,#080A10)!important;border:1px solid rgba(255,255,255,.10)!important;
 border-radius:22px!important;box-shadow:0 50px 120px -30px rgba(0,0,0,.95), var(--gf-inset)!important;color:var(--gf-text)!important;max-width:min(94vw,640px);}
.q-dialog__backdrop{background:rgba(2,4,8,.72)!important;backdrop-filter:blur(6px);}
.gf-dialog-title{font-family:'Be Vietnam Pro',sans-serif;font-weight:800;font-size:20px;letter-spacing:-.02em;color:#fff;}
.gf-dialog-sub{color:var(--gf-muted);font-size:12.5px;margin-top:4px;}

/* Expansion */
.gf-expansion{background:transparent!important;border:none!important;}
.gf-expansion .q-expansion-item__container{border:none!important;}
.gf-expansion .q-expansion-item__content{padding:0!important;}
.gf-expansion .q-item{padding:0!important;min-height:0!important;}
.gf-expansion .q-item__section--side{display:none!important;}
.gf-expansion .q-expansion-item__toggle-icon{display:none!important;}
.gf-expansion .q-expansion-item__content{border-top:1px solid rgba(255,255,255,.06);margin-top:14px;padding-top:14px!important;}

/* Tooltips / notifications */
.q-tooltip{background:#0B0E15!important;border:1px solid rgba(255,255,255,.10)!important;color:#E2E8F0!important;font-size:12px!important;border-radius:10px!important;padding:8px 11px!important;}
.q-notification{background:#0B0E15!important;border:1px solid rgba(255,255,255,.12)!important;color:#F4F6FA!important;border-radius:14px!important;box-shadow:0 24px 60px -20px rgba(0,0,0,.9)!important;font-family:inherit!important;}
.q-notification .q-icon{color:#38BDF8!important;}
.q-notification.bg-negative .q-icon{color:#F43F5E!important;}
.q-notification.bg-positive .q-icon{color:#10B981!important;}

/* Misc */
.gf-divider{height:1px;background:linear-gradient(90deg,transparent,rgba(255,255,255,.10),transparent);border:none;margin:20px 0;}
.gf-sim-sticky{position:sticky;top:0;z-index:20;margin-bottom:16px;background:linear-gradient(160deg,rgba(13,17,26,.88),rgba(8,10,16,.82));
  backdrop-filter:blur(24px);-webkit-backdrop-filter:blur(24px);transition:border-color .3s ease,box-shadow .3s ease;}
@media (max-width:900px){.gf-sim-sticky{top:52px;}}
.gf-grid{display:grid;gap:14px;}
.gf-grid-4{grid-template-columns:repeat(4,minmax(0,1fr));}
.gf-grid-3{grid-template-columns:repeat(3,minmax(0,1fr));}
.gf-grid-2{grid-template-columns:repeat(2,minmax(0,1fr));}
.gf-dash-main{display:grid;grid-template-columns:minmax(0,1.52fr) minmax(0,.86fr);gap:16px;align-items:stretch;}
.gf-dash-side{display:flex;flex-direction:column;gap:16px;}
@media (max-width:1180px){.gf-grid-4{grid-template-columns:repeat(2,minmax(0,1fr));}}
@media (max-width:960px){.gf-dash-main{grid-template-columns:1fr;}}
@media (max-width:620px){
  .gf-grid-4,.gf-grid-3,.gf-grid-2{grid-template-columns:1fr;}
  .gf-kpi-value{font-size:30px;}
}
.gf-muted{color:var(--gf-muted);}
.gf-subtle{color:var(--gf-subtle);}
.gf-tiny{font-size:11px;}
.gf-link{color:#7DD3FC;text-decoration:none;}
.gf-link:hover{color:#BAE6FD;text-decoration:underline;}
.gf-scroll-x{overflow-x:auto;overflow-y:hidden;scrollbar-width:none;}
.gf-scroll-x::-webkit-scrollbar{display:none;}

/* Landing is rendered as raw HTML and carries its own embedded styles. */
</style>
"""


def apply_theme() -> None:
    """Lock dark mode and inject the design system (safe to call per page)."""
    ui.dark_mode().enable()
    ui.add_head_html(THEME_HEAD, shared=True)


# --------------------------------------------------------------------------- #
# Small helpers
# --------------------------------------------------------------------------- #
def esc(value: object) -> str:
    return html_lib.escape(str(value))


def logo_svg(size: int = 38, uid: str = "gf") -> str:
    """Two-layer GradeFlow mark: a 'G' monogram + ascending silver/cyan wave."""
    return f"""
<svg class="gf-logo" width="{size}" height="{size}" viewBox="0 0 48 48" fill="none" xmlns="http://www.w3.org/2000/svg" aria-label="GradeFlow">
  <defs>
    <linearGradient id="{uid}-ring" x1="6" y1="4" x2="44" y2="44" gradientUnits="userSpaceOnUse">
      <stop stop-color="#E8EEF7"/><stop offset=".48" stop-color="#9FB3C8"/><stop offset="1" stop-color="#38BDF8"/>
    </linearGradient>
    <linearGradient id="{uid}-wave" x1="8" y1="36" x2="42" y2="12" gradientUnits="userSpaceOnUse">
      <stop stop-color="#3B82F6"/><stop offset=".55" stop-color="#38BDF8"/><stop offset="1" stop-color="#E2E8F0"/>
    </linearGradient>
    <radialGradient id="{uid}-core" cx="0" cy="0" r="1" gradientTransform="translate(24 24) rotate(90) scale(20)">
      <stop stop-color="#0EA5E9" stop-opacity=".35"/><stop offset="1" stop-color="#0EA5E9" stop-opacity="0"/>
    </radialGradient>
  </defs>
  <rect x="1" y="1" width="46" height="46" rx="14" fill="#0A0E16" stroke="url(#{uid}-ring)" stroke-opacity=".55"/>
  <rect x="1" y="1" width="46" height="46" rx="14" fill="url(#{uid}-core)"/>
  <path d="M33.5 18.2c-1.9-2.6-5-4.2-8.6-4.2-5.9 0-10.4 4.3-10.4 10.1 0 5.9 4.4 10 10.6 10 5.2 0 8.9-3 9.2-8.1h-8.9v-3.5h12.8v2.1C38.2 31.4 32.7 38 24.9 38 16.2 38 9.3 31.6 9.3 24S16.1 10 24.7 10c4.7 0 8.8 2 11.3 5.4l-2.5 2.8Z" fill="url(#{uid}-ring)"/>
  <path d="M17.5 31.5l5.1-5.3 3.6 2.6 6.6-8.6" stroke="url(#{uid}-wave)" stroke-width="2.4" stroke-linecap="round" stroke-linejoin="round"/>
  <circle cx="32.9" cy="20.1" r="2.3" fill="#BAE6FD"/>
  <circle cx="32.9" cy="20.1" r="4.6" fill="#38BDF8" opacity=".22"/>
</svg>
"""


def card(*, pad: bool = True, classes: str = ""):
    """Context manager for a glass surface."""
    return ui.element("div").classes(("gf-card gf-card-pad " if pad else "gf-card ") + classes)


def button(
    text: str,
    on_click=None,
    *,
    variant: str = "primary",
    icon: str | None = None,
    small: bool = False,
) -> ui.button:
    element = ui.button(text, on_click=on_click, color=None, icon=icon)
    element.props("no-caps unelevated")
    element.classes(f"gf-btn gf-btn-{variant}" + (" gf-btn-sm" if small else ""))
    return element


def letter_badge(letter: str) -> str:
    color = LETTER_COLORS.get(letter, "#94A3B8")
    return (
        f'<span class="gf-badge" style="color:{color};border-color:{color}44;'
        f'background:{color}1a;">{esc(letter)}</span>'
    )


def tone_badge(text: str, tone: str = "slate") -> str:
    return f'<span class="gf-badge {tone}"><span class="dot"></span>{esc(text)}</span>'


def subject_color(subject) -> str:
    return COLOR_HEX.get(getattr(subject, "color", "indigo"), COLOR_HEX["indigo"])


# =============================================================================
# Responsive app shell
# =============================================================================
NAV_ITEMS: list[tuple[str, str, str, str]] = [
    # key, label, path, material icon
    ("dashboard", "Tổng quan", "/dashboard", "space_dashboard"),
    ("subjects", "Môn học", "/subjects", "school"),
    ("simulator", "Mô phỏng", "/simulator", "insights"),
    ("settings", "Cài đặt", "/settings", "tune"),
]

SPOTLIGHT_JS = """
<script>
(function(){
  if (window.__gfSpotlight) return;
  window.__gfSpotlight = true;
  document.addEventListener('pointermove', function(ev){
    var card = ev.target && ev.target.closest ? ev.target.closest('.gf-spotlight') : null;
    if (!card) return;
    var r = card.getBoundingClientRect();
    card.style.setProperty('--mx', (ev.clientX - r.left) + 'px');
    card.style.setProperty('--my', (ev.clientY - r.top) + 'px');
  }, {passive:true});
})();
</script>
"""


def _go(path: str) -> None:
    ui.navigate.to(path)


def _sidebar(active: str) -> None:
    with ui.element("aside").classes("gf-sidebar"):
        with ui.element("div").classes("gf-brand"):
            ui.html(logo_svg(38, "side"), sanitize=False)
            with ui.element("div"):
                ui.html('<div class="gf-brand-name">GradeFlow</div>'
                        '<div class="gf-brand-sub">Grade intelligence</div>', sanitize=False)

        with ui.element("nav").classes("gf-nav"):
            ui.html('<div class="gf-nav-label">Không gian làm việc</div>', sanitize=False)
            for key, label, path, icon in NAV_ITEMS:
                active_class = " is-active" if key == active else ""
                with ui.element("a").classes("gf-nav-item" + active_class).on(
                    "click", lambda p=path: _go(p)
                ).style("cursor:pointer"):
                    ui.html(
                        f'<span class="material-icons" style="font-size:20px;opacity:.85">{esc(icon)}</span>'
                        f"<span>{esc(label)}</span>",
                        sanitize=False,
                    )

        with ui.element("div").classes("gf-sidebar-foot"):
            with ui.element("a").classes("gf-home-link").on("click", lambda: _go("/")).style("cursor:pointer"):
                ui.html(
                    '<span class="material-icons" style="font-size:18px">galaxy</span>'
                    "<span>Trang chủ · Hero 3D</span>",
                    sanitize=False,
                )
            ui.html(
                '<div class="gf-sidebar-note" style="margin-top:12px">'
                "100% cục bộ · SQLite<br>Khóa Dark Mode · v1.6</div>",
                sanitize=False,
            )


def _mobile_bar(page_title: str) -> None:
    with ui.element("div").classes("gf-mobilebar"):
        with ui.element("div").classes("gf-brand"):
            ui.html(logo_svg(30, "mobile"), sanitize=False)
            ui.html('<div class="gf-brand-name">GradeFlow</div>', sanitize=False)
        ui.html(f'<div class="gf-mobile-page">{esc(page_title)}</div>', sanitize=False)


def _dock(active: str) -> None:
    with ui.element("nav").classes("gf-dock"):
        for key, label, path, icon in NAV_ITEMS:
            active_class = " is-active" if key == active else ""
            with ui.element("a").classes(active_class.strip()).on(
                "click", lambda p=path: _go(p)
            ).style("cursor:pointer"):
                ui.html(
                    f'<span class="material-icons" style="font-size:22px">{esc(icon)}</span>'
                    f"<span>{esc(label)}</span>",
                    sanitize=False,
                )


def page_shell(active: str, page_title: str, builder: Callable[[], None]) -> None:
    """Render the chrome, then call ``builder`` inside the centered page area."""
    apply_theme()
    ui.add_head_html(SPOTLIGHT_JS, shared=True)
    with ui.element("div").classes("gf-app"):
        ui.html('<div class="gf-ambient"></div>', sanitize=False)
        _sidebar(active)
        with ui.element("main").classes("gf-main"):
            _mobile_bar(page_title)
            with ui.element("div").classes("gf-page"):
                builder()
        _dock(active)


def page_heading(
    eyebrow: str,
    title: str,
    subtitle: str = "",
    *,
    actions: Callable[[], None] | None = None,
) -> None:
    with ui.element("div").classes("gf-head"):
        with ui.element("div"):
            ui.html(f'<div class="gf-eyebrow">{esc(eyebrow)}</div>', sanitize=False)
            ui.html(f'<h1 class="gf-h1">{esc(title)}</h1>', sanitize=False)
            if subtitle:
                ui.html(f'<p class="gf-sub">{esc(subtitle)}</p>', sanitize=False)
        if actions is not None:
            with ui.element("div").classes("gf-actions"):
                actions()


# =============================================================================
# Landing galaxy canvas + 3D hero
# =============================================================================
FALLBACK_SVG = """
<svg viewBox="0 0 520 520" width="100%" height="100%" xmlns="http://www.w3.org/2000/svg" aria-label="GradeFlow 3D mark">
  <defs>
    <radialGradient id="fb-core" cx="50%" cy="48%" r="52%">
      <stop offset="0%" stop-color="#BAE6FD" stop-opacity=".95"/>
      <stop offset="35%" stop-color="#38BDF8" stop-opacity=".5"/>
      <stop offset="72%" stop-color="#3B82F6" stop-opacity=".12"/>
      <stop offset="100%" stop-color="#3B82F6" stop-opacity="0"/>
    </radialGradient>
    <linearGradient id="fb-ring" x1="70" y1="120" x2="450" y2="420" gradientUnits="userSpaceOnUse">
      <stop stop-color="#F1F5F9"/><stop offset=".45" stop-color="#94A3B8"/><stop offset=".75" stop-color="#38BDF8"/><stop offset="1" stop-color="#E2E8F0"/>
    </linearGradient>
    <linearGradient id="fb-crystal" x1="200" y1="170" x2="340" y2="360" gradientUnits="userSpaceOnUse">
      <stop stop-color="#E0F2FE" stop-opacity=".92"/><stop offset=".5" stop-color="#7DD3FC" stop-opacity=".42"/><stop offset="1" stop-color="#3B82F6" stop-opacity=".28"/>
    </linearGradient>
    <filter id="fb-glow" x="-60%" y="-60%" width="220%" height="220%">
      <feGaussianBlur stdDeviation="12" result="b"/><feMerge><feMergeNode in="b"/><feMergeNode in="SourceGraphic"/></feMerge>
    </filter>
  </defs>
  <circle cx="260" cy="250" r="210" fill="url(#fb-core)"/>
  <g filter="url(#fb-glow)" opacity=".9">
    <ellipse cx="260" cy="250" rx="200" ry="92" transform="rotate(-18 260 250)" fill="none" stroke="url(#fb-ring)" stroke-width="7" opacity=".82"/>
    <ellipse cx="260" cy="250" rx="162" ry="70" transform="rotate(16 260 250)" fill="none" stroke="url(#fb-ring)" stroke-width="4.5" opacity=".7"/>
  </g>
  <g transform="translate(260 250)">
    <polygon points="0,-98 86,-30 54,82 -54,82 -86,-30" fill="url(#fb-crystal)" stroke="#BAE6FD" stroke-opacity=".75" stroke-width="1.6"/>
    <polygon points="0,-98 0,82 -54,82 -86,-30" fill="#E0F2FE" fill-opacity=".10"/>
    <path d="M0-98 L28-12 L0 82 L-28-12 Z" fill="#FFFFFF" fill-opacity=".10"/>
    <path d="M86-30 L28-12 L0 82 L54 82 Z" fill="#38BDF8" fill-opacity=".12"/>
    <path d="M-86-30 L-28-12 L0 82 L-54 82 Z" fill="#3B82F6" fill-opacity=".10"/>
    <circle cx="0" cy="-6" r="66" fill="#7DD3FC" opacity=".12"/>
  </g>
  <g fill="#E2E8F0">
    <circle cx="120" cy="166" r="4.5"/><circle cx="405" cy="318" r="3.5"/><circle cx="372" cy="142" r="2.8"/>
    <circle cx="140" cy="352" r="3"/><circle cx="446" cy="214" r="2.4"/>
  </g>
</svg>
"""

LANDING_CSS = """
<style>
#galaxy-canvas{position:fixed;inset:0;width:100%;height:100%;z-index:0;pointer-events:none;display:block;}
.gf-landing{position:relative;min-height:100dvh;background:transparent;color:#F4F6FA;overflow-x:hidden;}
.landing-shell{position:relative;z-index:10;max-width:1280px;margin:0 auto;min-height:100dvh;
  display:flex;flex-direction:column;padding:22px clamp(18px,4vw,52px) 20px;background:transparent;}
.landing-head{display:flex;align-items:center;justify-content:space-between;gap:16px;padding:4px 0;}
.landing-brand{display:flex;align-items:center;gap:11px;text-decoration:none;}
.landing-brand svg{width:38px;height:38px;filter:drop-shadow(0 0 18px rgba(56,189,248,.4));}
.lb-name{font-family:'Be Vietnam Pro',sans-serif;font-weight:800;font-size:19px;letter-spacing:-.03em;color:#fff;line-height:1;}
.lb-sub{font-size:10px;letter-spacing:.18em;text-transform:uppercase;color:#5E6776;margin-top:4px;}
.head-cta{display:inline-flex;align-items:center;gap:8px;padding:9px 16px;border-radius:11px;font-size:12.5px;font-weight:600;
  color:#DCE7F5;text-decoration:none;background:rgba(255,255,255,.045);border:1px solid rgba(255,255,255,.11);
  transition:.2s ease;backdrop-filter:blur(12px);}
.head-cta:hover{background:rgba(56,189,248,.10);border-color:rgba(56,189,248,.34);color:#fff;transform:translateY(-1px);}
.landing-main{flex:1;display:flex;align-items:center;padding:30px 0 10px;}
.hero-grid{display:grid;grid-template-columns:1.06fr .94fr;gap:clamp(22px,4vw,66px);align-items:center;width:100%;}
.hero-badge{display:inline-flex;align-items:center;gap:8px;padding:6px 13px 6px 8px;border-radius:999px;font-size:11px;letter-spacing:.04em;
  color:#BAE6FD;background:linear-gradient(100deg,rgba(56,189,248,.13),rgba(59,130,246,.07));border:1px solid rgba(56,189,248,.26);
  box-shadow:inset 0 1px 0 rgba(255,255,255,.10);}
.hero-badge .pulse{width:6px;height:6px;border-radius:99px;background:#38BDF8;box-shadow:0 0 0 0 rgba(56,189,248,.6);animation:gf-pulse 2.4s infinite;}
@keyframes gf-pulse{0%{box-shadow:0 0 0 0 rgba(56,189,248,.55)}70%{box-shadow:0 0 0 9px rgba(56,189,248,0)}100%{box-shadow:0 0 0 0 rgba(56,189,248,0)}}
.hero-title{font-family:'Be Vietnam Pro',sans-serif;font-weight:800;font-size:clamp(38px,5.4vw,72px);line-height:1.01;letter-spacing:-.055em;
  margin:22px 0 0;color:#F8FAFC;text-wrap:balance;}
.hero-title .line2{display:block;background:linear-gradient(100deg,#E7EEF8 0%,#9FB3C8 34%,#7DD3FC 68%,#38BDF8 100%);
  -webkit-background-clip:text;background-clip:text;color:transparent;filter:drop-shadow(0 4px 30px rgba(56,189,248,.12));}
.hero-copy p.lede{margin:22px 0 0;max-width:530px;font-size:clamp(13.5px,1.25vw,15.5px);line-height:1.72;color:#9AA3B2;}
.hero-copy p.lede strong{color:#DDE7F4;font-weight:600;}
.hero-ctas{display:flex;align-items:center;gap:12px;flex-wrap:wrap;margin-top:29px;}
.cta-primary,.cta-secondary{display:inline-flex;align-items:center;gap:9px;padding:13px 22px;border-radius:13px;font-size:13.5px;
  font-weight:700;text-decoration:none;letter-spacing:.01em;transition:transform .18s ease,box-shadow .2s ease,background .2s ease;}
.cta-primary{position:relative;color:#03121C;background:linear-gradient(135deg,#7DD3FC,#38BDF8 42%,#3B82F6 100%);
  box-shadow:0 16px 42px -16px rgba(56,189,248,.8), inset 0 1px 0 rgba(255,255,255,.55);border:1px solid rgba(186,230,253,.55);overflow:hidden;}
.cta-primary::after{content:'';position:absolute;top:0;bottom:0;width:44%;left:-70%;
  background:linear-gradient(100deg,transparent,rgba(255,255,255,.55),transparent);transform:skewX(-18deg);animation:gf-beam 4.4s ease-in-out infinite;}
@keyframes gf-beam{0%,62%{left:-70%}86%,100%{left:130%}}
.cta-primary:hover{transform:translateY(-2px);box-shadow:0 22px 54px -16px rgba(56,189,248,.95), inset 0 1px 0 rgba(255,255,255,.6);}
.cta-secondary{color:#E2E8F0;background:rgba(255,255,255,.045);border:1px solid rgba(255,255,255,.13);backdrop-filter:blur(12px);}
.cta-secondary:hover{background:rgba(255,255,255,.08);border-color:rgba(255,255,255,.22);transform:translateY(-2px);}
.hero-micro{margin-top:20px;font-size:11.5px;color:#5E6776;letter-spacing:.02em;}
.hero-micro span{color:#8A94A3;}
.hero-visual{position:relative;height:min(66vh,610px);min-height:430px;z-index:2;}
#hero3d{position:absolute;inset:0;z-index:10;}
#hero3d canvas{display:block;width:100%!important;height:100%!important;background:transparent!important;}
.hero-fallback{position:absolute;inset:4% 2%;z-index:5;display:grid;place-items:center;opacity:1;transition:opacity .7s ease;}
.hero-fallback.is-hidden{opacity:0;pointer-events:none;}
.float-card{position:absolute;z-index:20;min-width:150px;max-width:230px;padding:13px 15px 12px;border-radius:16px;
  background:linear-gradient(160deg,rgba(17,22,33,.78),rgba(8,10,16,.72));border:1px solid rgba(255,255,255,.12);
  box-shadow:0 26px 60px -22px rgba(0,0,0,.9), inset 0 1px 0 rgba(255,255,255,.10);backdrop-filter:blur(16px);
  animation:gf-float 7s ease-in-out infinite;}
@keyframes gf-float{0%,100%{transform:translateY(0)}50%{transform:translateY(-9px)}}
.float-card .fc-label{font-size:9.5px;letter-spacing:.15em;text-transform:uppercase;color:#7C8798;font-weight:600;display:flex;align-items:center;gap:6px;}
.float-card .fc-label i{width:5px;height:5px;border-radius:99px;background:#38BDF8;box-shadow:0 0 10px #38BDF8;font-style:normal;}
.float-card .fc-value{font-family:'JetBrains Mono',ui-monospace,SFMono-Regular,Consolas,monospace;font-weight:800;font-size:25px;letter-spacing:-.04em;color:#fff;margin-top:7px;
  font-variant-numeric:tabular-nums;line-height:1;}
.float-card .fc-note{font-size:10.5px;color:#8B96A7;margin-top:6px;line-height:1.4;}
.fc-cpa{left:-3%;top:13%;animation-delay:.2s;}
.fc-target{right:-2%;top:37%;animation-delay:1.5s;}
.fc-trend{left:9%;bottom:5%;animation-delay:2.8s;}
.landing-foot{display:flex;justify-content:center;padding:14px 0 4px;}
.landing-foot a{display:inline-flex;flex-direction:column;align-items:center;gap:6px;color:#5E6776;font-size:10.5px;letter-spacing:.16em;
  text-transform:uppercase;text-decoration:none;transition:.2s;}
.landing-foot a:hover{color:#BAE6FD;}
.landing-foot .chev{width:18px;height:18px;border-right:1.5px solid currentColor;border-bottom:1.5px solid currentColor;transform:rotate(45deg);animation:gf-bob 2.1s ease-in-out infinite;margin-top:2px;}
@keyframes gf-bob{0%,100%{transform:rotate(45deg) translate(0,0);opacity:.55}50%{transform:rotate(45deg) translate(3px,3px);opacity:1}}
@media (max-width:900px){
  .landing-shell{padding:16px 16px 18px;}
  .landing-main{padding:14px 0 4px;align-items:flex-start;}
  .hero-grid{grid-template-columns:1fr;gap:12px;}
  .hero-title{font-size:clamp(34px,9.6vw,50px);margin-top:18px;}
  .hero-copy p.lede{margin-top:16px;font-size:13.5px;}
  .hero-ctas{margin-top:22px;}
  .hero-visual{height:390px;min-height:330px;margin-top:4px;}
  .float-card{min-width:120px;max-width:172px;padding:10px 12px;border-radius:13px;}
  .float-card .fc-value{font-size:19px;}
  .float-card .fc-note{font-size:9.5px;}
  .fc-cpa{left:0;top:4%;}
  .fc-target{right:0;top:30%;}
  .fc-trend{left:6%;bottom:0;}
  .landing-foot{padding:10px 0 0;}
  .head-cta{padding:8px 12px;font-size:11.5px;}
}
@media (prefers-reduced-motion: reduce){
  .float-card,.cta-primary::after,.hero-badge .pulse,.landing-foot .chev{animation:none!important;}
}
</style>
"""

GALAXY_JS = r"""
<script>
(function(){
  function initGalaxy(){
    var canvas=document.getElementById('galaxy-canvas');
    if(!canvas){setTimeout(initGalaxy,60);return;}
    if(canvas.dataset.ready==='1')return;
    canvas.dataset.ready='1';
    var ctx=canvas.getContext('2d',{alpha:true});
    if(!ctx)return;
    var reduce=window.matchMedia('(prefers-reduced-motion: reduce)').matches;
    var mobile=window.innerWidth<768;
    var dpr=1,w=0,h=0,cx=0,cy=0,t=0,rot=0;
    var stars=[],bg=[],shooting=[],spawnAt=2.2;
    var mx=0,my=0,px=0,py=0,tmx=0,tmy=0;
    var COLORS=['#FFFFFF','#DBEAFE','#BAE6FD','#7DD3FC','#93C5FD','#E0E7FF'];
    function rand(a,b){return a+Math.random()*(b-a);}
    function build(){
      dpr=Math.min(window.devicePixelRatio||1,2);
      w=window.innerWidth; h=window.innerHeight;
      canvas.width=Math.floor(w*dpr); canvas.height=Math.floor(h*dpr);
      canvas.style.width=w+'px'; canvas.style.height=h+'px';
      ctx.setTransform(dpr,0,0,dpr,0,0);
      cx=w*0.62; cy=h*0.51;
      var maxR=Math.min(w,h)*(mobile?0.62:0.78);
      var n=mobile?460:1050;
      stars=[];
      for(var i=0;i<n;i++){
        var arm=i%3;
        var rr=Math.pow(Math.random(),0.68)*maxR;
        var armAngle=arm*(Math.PI*2/3)+Math.log((rr+60)/60)*2.15;
        var scatter=(Math.random()-0.5)*(0.85-0.42*(rr/maxR));
        stars.push({
          r:rr, a:armAngle+scatter, size:rand(0.5,1.9)*(1.15-rr/maxR*0.5),
          color:COLORS[(Math.random()*COLORS.length)|0],
          alpha:rand(0.28,0.95), tw:rand(0.4,1.7), ph:rand(0,Math.PI*2),
          bright:Math.random()<0.035
        });
      }
      var nb=mobile?130:260;
      bg=[];
      for(var j=0;j<nb;j++){
        bg.push({x:Math.random()*w,y:Math.random()*h,size:rand(0.35,1.25),alpha:rand(.12,.65),tw:rand(.3,1.3),ph:rand(0,6.28),color:COLORS[(Math.random()*COLORS.length)|0]});
      }
      if(reduce) draw();
    }
    var nebula=[
      {x:.73,y:.20,r:.55,c:'rgba(59,130,246,'},
      {x:.47,y:.63,r:.50,c:'rgba(99,102,241,'},
      {x:.88,y:.76,r:.42,c:'rgba(56,189,248,'},
      {x:.34,y:.30,r:.40,c:'rgba(37,99,235,'}
    ];
    function drawNebulae(){
      for(var i=0;i<nebula.length;i++){
        var n=nebula[i];
        var nx=(n.x*w+px*22), ny=(n.y*h+py*16), nr=n.r*Math.max(w,h);
        var g=ctx.createRadialGradient(nx,ny,0,nx,ny,nr);
        g.addColorStop(0,n.c+'0.13)');
        g.addColorStop(0.45,n.c+'0.05)');
        g.addColorStop(1,n.c+'0)');
        ctx.fillStyle=g; ctx.fillRect(0,0,w,h);
      }
    }
    function drawCore(){
      var g=ctx.createRadialGradient(cx+px*10,cy+py*8,0,cx+px*10,cy+py*8,Math.min(w,h)*0.30);
      g.addColorStop(0,'rgba(226,240,255,0.20)');
      g.addColorStop(0.10,'rgba(125,211,252,0.13)');
      g.addColorStop(0.34,'rgba(56,189,248,0.055)');
      g.addColorStop(1,'rgba(56,189,248,0)');
      ctx.fillStyle=g; ctx.fillRect(0,0,w,h);
    }
    function drawStars(){
      for(var i=0;i<stars.length;i++){
        var s=stars[i];
        var ang=s.a+rot;
        var rx=Math.cos(ang)*s.r*1.18;
        var ry=Math.sin(ang)*s.r*0.53;
        var x=cx+rx+px*(8+s.r*0.02);
        var y=cy+ry+py*(6+s.r*0.015);
        if(x<-10||x>w+10||y<-10||y>h+10) continue;
        var tw=reduce?1:(0.72+0.28*Math.sin(t*s.tw+s.ph));
        ctx.globalAlpha=Math.max(0,Math.min(1,s.alpha*tw));
        if(s.bright){
          ctx.shadowBlur=7; ctx.shadowColor=s.color;
          ctx.fillStyle=s.color; ctx.beginPath(); ctx.arc(x,y,s.size*1.7,0,6.2832); ctx.fill();
          ctx.shadowBlur=0;
        }else{
          ctx.fillStyle=s.color;
          ctx.beginPath(); ctx.arc(x,y,s.size,0,6.2832); ctx.fill();
        }
      }
      ctx.globalAlpha=1;
      for(var k=0;k<bg.length;k++){
        var b=bg[k];
        var tw2=reduce?1:(0.55+0.45*Math.sin(t*b.tw+b.ph));
        ctx.globalAlpha=b.alpha*tw2*0.8;
        ctx.fillStyle=b.color;
        ctx.beginPath(); ctx.arc(b.x-px*5,b.y-py*4,b.size,0,6.2832); ctx.fill();
      }
      ctx.globalAlpha=1;
    }
    function spawnShooting(){
      var fromLeft=Math.random()<0.55;
      shooting.push({
        x:fromLeft?rand(-.1,.45)*w:rand(.55,1.1)*w,
        y:rand(.05,.38)*h,
        vx:rand(260,430)*(fromLeft?1:-1), vy:rand(70,150),
        life:1, max:rand(.55,1.0), len:rand(90,190)
      });
    }
    function drawShooting(dt){
      if(!reduce){
        spawnAt-=dt;
        if(spawnAt<=0){ spawnShooting(); spawnAt=rand(4,7); }
      }
      for(var i=shooting.length-1;i>=0;i--){
        var s=shooting[i];
        s.x+=s.vx*dt; s.y+=s.vy*dt; s.life-=dt/s.max;
        if(s.life<=0||s.x<-300||s.x>w+300||s.y>h+300){shooting.splice(i,1);continue;}
        var a=Math.max(0,s.life);
        var tx=s.x-s.vx*0.001*75, ty=s.y-s.vy*0.001*75;
        var g=ctx.createLinearGradient(s.x,s.y,tx,ty);
        g.addColorStop(0,'rgba(226,240,255,'+(a*0.95)+')');
        g.addColorStop(0.4,'rgba(125,211,252,'+(a*0.45)+')');
        g.addColorStop(1,'rgba(56,189,248,0)');
        ctx.strokeStyle=g; ctx.lineWidth=1.6; ctx.lineCap='round';
        ctx.beginPath(); ctx.moveTo(s.x,s.y);
        var ux=s.vx/Math.hypot(s.vx,s.vy), uy=s.vy/Math.hypot(s.vx,s.vy);
        ctx.lineTo(s.x-ux*s.len,s.y-uy*s.len); ctx.stroke();
        ctx.globalAlpha=a; ctx.fillStyle='#EAF6FF';
        ctx.beginPath(); ctx.arc(s.x,s.y,1.6,0,6.2832); ctx.fill(); ctx.globalAlpha=1;
      }
    }
    var last=0;
    function frame(now){
      var dt=Math.min(0.05,last?(now-last)/1000:0.016); last=now;
      if(!reduce){ t+=dt; rot+=dt*0.0075; }
      px+= (tmx-px)*0.035; py+=(tmy-py)*0.035;
      ctx.clearRect(0,0,w,h);
      drawNebulae(); drawCore(); drawStars(); drawShooting(dt);
      requestAnimationFrame(frame);
    }
    function draw(){
      ctx.clearRect(0,0,w,h); drawNebulae(); drawCore(); drawStars();
    }
    window.addEventListener('resize',function(){build();},{passive:true});
    window.addEventListener('pointermove',function(e){
      tmx=(e.clientX/window.innerWidth-0.5)*2;
      tmy=(e.clientY/window.innerHeight-0.5)*2;
    },{passive:true});
    build();
    if(!reduce) requestAnimationFrame(frame);
  }
  if(document.readyState==='loading') document.addEventListener('DOMContentLoaded',initGalaxy);
  else initGalaxy();
})();
</script>
"""

HERO3D_JS = r"""
<script type="module">
(async function(){
  function ready(fn){
    if(document.getElementById('hero3d')) fn();
    else setTimeout(function(){ready(fn);},80);
  }
  ready(async function(){
    var host=document.getElementById('hero3d');
    var fallback=document.querySelector('.hero-fallback');
    if(!host||host.dataset.ready==='1')return;
    host.dataset.ready='1';
    try{
      var THREE=await import('https://cdn.jsdelivr.net/npm/three@0.160.0/build/three.module.js');
    }catch(e){ if(fallback) fallback.classList.remove('is-hidden'); return; }
    var reduce=window.matchMedia('(prefers-reduced-motion: reduce)').matches;
    var scene, camera, renderer, group, shards=[], sparkle, pointer={x:0,y:0}, target={x:0,y:0};
    try{
      renderer=new THREE.WebGLRenderer({antialias:true,alpha:true,powerPreference:'high-performance'});
    }catch(e){ if(fallback) fallback.classList.remove('is-hidden'); return; }
    renderer.setPixelRatio(Math.min(window.devicePixelRatio||1,2));
    renderer.setClearColor(0x000000,0);
    renderer.outputColorSpace=THREE.SRGBColorSpace;
    renderer.toneMapping=THREE.ACESFilmicToneMapping;
    renderer.toneMappingExposure=1.12;
    host.appendChild(renderer.domElement);
    scene=new THREE.Scene();
    camera=new THREE.PerspectiveCamera(36,1,0.1,100);
    camera.position.set(0,0,8);

    // Studio environment built procedurally: metal/glass materials need an
    // env map or they render almost black under punctual lights alone.
    (function buildEnvironment(){
      var envScene=new THREE.Scene();
      envScene.background=new THREE.Color(0x05070d);
      function panel(color,intensity,position,rotation,size){
        var mat=new THREE.MeshBasicMaterial({color:new THREE.Color(color).multiplyScalar(intensity),side:THREE.DoubleSide});
        var mesh=new THREE.Mesh(new THREE.PlaneGeometry(size||10,size||10),mat);
        mesh.position.set(position[0],position[1],position[2]);
        mesh.rotation.set(rotation[0],rotation[1],rotation[2]);
        envScene.add(mesh);
      }
      panel(0xffffff,5.0,[0,0,-8],[0,0,0],14);
      panel(0xbfdbfe,4.0,[8,3,3],[0,-Math.PI/2.4,0],10);
      panel(0x22d3ee,5.0,[-8,-2,3],[0,Math.PI/2.4,0],10);
      panel(0x818cf8,3.0,[0,7,4],[Math.PI/2,0,0],9);
      panel(0x38bdf8,3.0,[0,-7,2],[-Math.PI/2,0,0],9);
      var pmrem=new THREE.PMREMGenerator(renderer);
      scene.environment=pmrem.fromScene(envScene,0.04).texture;
      pmrem.dispose();
    })();

    scene.add(new THREE.AmbientLight(0xffffff,0.55));
    var key=new THREE.DirectionalLight(0xffffff,2.0); key.position.set(5,6,4); scene.add(key);
    var rimL=new THREE.PointLight(0x3b82f6,55,40); rimL.position.set(-7,-2,-3); scene.add(rimL);
    var rimR=new THREE.PointLight(0x22d3ee,48,40); rimR.position.set(7,3,-2); scene.add(rimR);
    var coreLight=new THREE.PointLight(0x93c5fd,18,10); coreLight.position.set(0,0,0); scene.add(coreLight);

    group=new THREE.Group(); scene.add(group);

    function makeRing(radius,tube,rot,color,metalness,roughness){
      var geo=new THREE.TorusGeometry(radius,tube,40,180);
      var mat=new THREE.MeshPhysicalMaterial({color:color,metalness:metalness,roughness:roughness,clearcoat:1,clearcoatRoughness:0.15,envMapIntensity:1.4});
      var m=new THREE.Mesh(geo,mat); m.rotation.set(rot[0],rot[1],rot[2]); group.add(m); return m;
    }
    makeRing(2.25,0.115,[0.34,0,0.18],0x9aa3b2,0.95,0.16);
    makeRing(1.82,0.078,[-0.5,0.42,-0.3],0xdbe4ee,0.96,0.12);
    var cyanRing=makeRing(2.55,0.032,[0.9,-0.5,0.4],0x38bdf8,0.7,0.2);

    var crystalGeo=new THREE.IcosahedronGeometry(1.06,0);
    var crystalMat=new THREE.MeshPhysicalMaterial({
      color:0xcfe8ff,metalness:0.05,roughness:0.06,transmission:0.96,thickness:1.25,ior:1.45,
      clearcoat:1,clearcoatRoughness:0.08,iridescence:0.7,iridescenceIOR:1.35,envMapIntensity:1.6,
      transparent:true,opacity:0.97,attenuationColor:0x7dd3fc,attenuationDistance:2.2
    });
    var crystal=new THREE.Mesh(crystalGeo,crystalMat); group.add(crystal);

    var innerCore=new THREE.Mesh(new THREE.IcosahedronGeometry(0.46,1),new THREE.MeshBasicMaterial({color:0x7dd3fc,transparent:true,opacity:0.16,wireframe:true}));
    crystal.add(innerCore);

    for(var i=0;i<3;i++){
      var a=(i/3)*Math.PI*2;
      var shard=new THREE.Mesh(
        new THREE.OctahedronGeometry(0.16,0),
        new THREE.MeshPhysicalMaterial({color:0xd4dae3,metalness:0.92,roughness:0.12,clearcoat:1,envMapIntensity:1.3})
      );
      shard.position.set(Math.cos(a)*2.75,Math.sin(a)*2.75*0.4,Math.sin(a)*2.75*0.6);
      shard.userData.a=a;
      group.add(shard); shards.push(shard);
    }

    var sparkGeo=new THREE.BufferGeometry();
    var count=90, pos=new Float32Array(count*3);
    for(var s=0;s<count;s++){
      pos[s*3]=(Math.random()-0.5)*9; pos[s*3+1]=(Math.random()-0.5)*7; pos[s*3+2]=(Math.random()-0.5)*6;
    }
    sparkGeo.setAttribute('position',new THREE.BufferAttribute(pos,3));
    sparkle=new THREE.Points(sparkGeo,new THREE.PointsMaterial({color:0xc7e7ff,size:0.035,transparent:true,opacity:0.75,sizeAttenuation:true}));
    scene.add(sparkle);

    function resize(){
      var rect=host.getBoundingClientRect();
      var ww=Math.max(240,rect.width), hh=Math.max(240,rect.height);
      renderer.setSize(ww,hh,false);
      camera.aspect=ww/hh;
      // Narrow screens clamp the hero shorter; pull the camera back so the
      // full sculpture (rings + orbiting shards) stays inside the frame.
      camera.position.z=window.innerWidth<768?9.9:8;
      camera.updateProjectionMatrix();
    }
    window.addEventListener('resize',resize,{passive:true});
    resize();

    host.addEventListener('pointermove',function(e){
      var r=host.getBoundingClientRect();
      target.x=((e.clientX-r.left)/r.width-0.5)*2;
      target.y=((e.clientY-r.top)/r.height-0.5)*2;
    },{passive:true});
    host.addEventListener('pointerleave',function(){target.x=0;target.y=0;});

    var t0=performance.now();
    function animate(now){
      var time=(now-t0)/1000;
      pointer.x+=(target.x-pointer.x)*0.045;
      pointer.y+=(target.y-pointer.y)*0.045;
      if(!reduce){
        group.rotation.y+=0.0032;
        group.rotation.x=Math.sin(time*0.24)*0.09+pointer.y*0.14;
        group.rotation.z=-pointer.x*0.06;
        crystal.rotation.y-=0.0022; crystal.rotation.x+=0.0011;
        innerCore.rotation.y+=0.006; innerCore.rotation.z-=0.004;
        cyanRing.rotation.z+=0.0022;
        for(var i=0;i<shards.length;i++){
          var sh=shards[i], aa=sh.userData.a+time*0.34;
          sh.position.set(Math.cos(aa)*2.75,Math.sin(aa+ i)*1.0,Math.sin(aa)*1.65);
          sh.rotation.x+=0.008; sh.rotation.y+=0.011;
        }
        sparkle.rotation.y+=0.0009;
        camera.position.x=pointer.x*0.8;
        camera.position.y=0.08+pointer.y*0.55;
        camera.lookAt(0,0,0);
      }
      renderer.render(scene,camera);
      requestAnimationFrame(animate);
    }
    requestAnimationFrame(animate);
    if(fallback) fallback.classList.add('is-hidden');
    // Safety: if WebGL context is lost, restore the static mark.
    renderer.domElement.addEventListener('webglcontextlost',function(ev){ev.preventDefault(); if(fallback) fallback.classList.remove('is-hidden');},false);
  });
})();
</script>
"""


def build_landing_html(
    *,
    cpa: str,
    classification: str,
    target_hint: str,
    trend_value: str,
    trend_note: str,
) -> str:
    tone = {
        "Xuất sắc": "#6EE7B7",
        "Giỏi": "#6EE7B7",
        "Khá": "#7DD3FC",
        "Trung bình": "#FCD34D",
        "Yếu": "#FDA4AF",
    }.get(classification, "#94A3B8")
    return f"""
<div class="gf-landing">
  <canvas id="galaxy-canvas" aria-hidden="true"></canvas>
  <div class="landing-shell">
    <header class="landing-head">
      <a class="landing-brand" href="/" aria-label="GradeFlow">
        <svg viewBox="0 0 48 48" fill="none" xmlns="http://www.w3.org/2000/svg">
          <defs>
            <linearGradient id="land-ring" x1="6" y1="4" x2="44" y2="44" gradientUnits="userSpaceOnUse">
              <stop stop-color="#E8EEF7"/><stop offset=".48" stop-color="#9FB3C8"/><stop offset="1" stop-color="#38BDF8"/>
            </linearGradient>
            <linearGradient id="land-wave" x1="8" y1="36" x2="42" y2="12" gradientUnits="userSpaceOnUse">
              <stop stop-color="#3B82F6"/><stop offset=".55" stop-color="#38BDF8"/><stop offset="1" stop-color="#E2E8F0"/>
            </linearGradient>
          </defs>
          <rect x="1" y="1" width="46" height="46" rx="14" fill="#0A0E16" stroke="url(#land-ring)" stroke-opacity=".55"/>
          <path d="M33.5 18.2c-1.9-2.6-5-4.2-8.6-4.2-5.9 0-10.4 4.3-10.4 10.1 0 5.9 4.4 10 10.6 10 5.2 0 8.9-3 9.2-8.1h-8.9v-3.5h12.8v2.1C38.2 31.4 32.7 38 24.9 38 16.2 38 9.3 31.6 9.3 24S16.1 10 24.7 10c4.7 0 8.8 2 11.3 5.4l-2.5 2.8Z" fill="url(#land-ring)"/>
          <path d="M17.5 31.5l5.1-5.3 3.6 2.6 6.6-8.6" stroke="url(#land-wave)" stroke-width="2.4" stroke-linecap="round" stroke-linejoin="round"/>
          <circle cx="32.9" cy="20.1" r="2.3" fill="#BAE6FD"/>
        </svg>
        <span><span class="lb-name">GradeFlow</span><span class="lb-sub" style="display:block">Grade intelligence</span></span>
      </a>
      <a class="head-cta" href="/dashboard">Vào Dashboard <span style="opacity:.7">›</span></a>
    </header>

    <main class="landing-main">
      <div class="hero-grid">
        <section class="hero-copy">
          <div class="hero-badge"><span class="pulse"></span>GradeFlow · Quản lý điểm thông minh</div>
          <h1 class="hero-title">Quản lý điểm theo cách<span class="line2">đẹp &amp; tinh tế.</span></h1>
          <p class="lede">Tính GPA/CPA chuẩn đại học Việt Nam, quy đổi thang 10 → chữ → 4.0 và<br>
          mô phỏng điểm mục tiêu real-time — <strong>tất cả trong một không gian kính tối.</strong></p>
          <div class="hero-ctas">
            <a class="cta-primary" href="/dashboard">Bắt đầu ngay <span>→</span></a>
            <a class="cta-secondary" href="/simulator"><span class="material-icons" style="font-size:17px">insights</span>Thử mô phỏng</a>
          </div>
          <div class="hero-micro">100% cục bộ <span>·</span> Không đăng nhập <span>·</span> Responsive</div>
        </section>

        <section class="hero-visual" aria-label="GradeFlow 3D">
          <div class="hero-fallback">{FALLBACK_SVG}</div>
          <div id="hero3d"></div>
          <div class="float-card fc-cpa">
            <div class="fc-label"><i></i>CPA tích lũy</div>
            <div class="fc-value">{esc(cpa)}<span style="font-size:11px;color:#5E6776;font-weight:600"> / 4.0</span></div>
            <div class="fc-note" style="color:{tone}">{esc(classification)} · xếp loại hiện tại</div>
          </div>
          <div class="float-card fc-target">
            <div class="fc-label"><i style="background:#F59E0B;box-shadow:0 0 10px #F59E0B"></i>Mục tiêu A+</div>
            <div class="fc-value" style="font-size:19px">{esc(target_hint)}</div>
            <div class="fc-note">điểm tối thiểu cho phần còn lại</div>
          </div>
          <div class="float-card fc-trend">
            <div class="fc-label"><i style="background:#10B981;box-shadow:0 0 10px #10B981"></i>Xu hướng GPA</div>
            <div class="fc-value">{esc(trend_value)}</div>
            <div class="fc-note">{esc(trend_note)}</div>
          </div>
        </section>
      </div>
    </main>

    <footer class="landing-foot">
      <a href="/dashboard">Khám phá Dashboard<span class="chev"></span></a>
    </footer>
  </div>
</div>
"""


# =============================================================================
# Route / — landing page
# =============================================================================
def _landing_metrics() -> dict[str, str]:
    storage = Storage()
    settings = storage.get_settings()
    semesters = storage.list_semesters()
    cpa = ge.compute_cpa(semesters, settings)

    cpa_text = ge.fmt(cpa.cpa, 2)
    classification = cpa.classification if cpa.cpa is not None else "Chưa có dữ liệu"

    target_hint = "—"
    for semester in reversed(semesters):
        pending = next((s for s in semester.subjects if s.ungraded_components), None)
        if pending is not None:
            target = ge.compute_what_if_target(pending, settings)
            value = target.targets.get("A+")
            if value is None:
                target_hint = "Không thể"
            elif value <= 0:
                target_hint = "Đã đảm bảo"
            else:
                target_hint = f"{value:.1f} / 10"
            break

    trend = [row for row in ge.gpa_trend(semesters, settings) if row["gpa"] is not None]
    if trend:
        latest = trend[-1]["gpa"]
        trend_value = ge.fmt(latest, 2)
        if len(trend) >= 2:
            delta = latest - trend[-2]["gpa"]
            trend_note = f"{ge.fmt_signed(delta)} so với kỳ trước"
        else:
            trend_note = "Kỳ có điểm hoàn chỉnh đầu tiên"
    else:
        trend_value = "—"
        trend_note = "Chưa có học kỳ hoàn chỉnh"

    return {
        "cpa": cpa_text,
        "classification": classification,
        "target_hint": target_hint,
        "trend_value": trend_value,
        "trend_note": trend_note,
    }


def register_landing() -> None:
    @ui.page("/", title="GradeFlow · Quản lý điểm thông minh")
    def landing_page() -> None:
        apply_theme()
        ui.add_head_html(LANDING_CSS, shared=True)
        ui.add_body_html(GALAXY_JS, shared=True)
        ui.add_body_html(HERO3D_JS, shared=True)

        metrics = _landing_metrics()
        ui.html(
            build_landing_html(
                cpa=metrics["cpa"],
                classification=metrics["classification"],
                target_hint=metrics["target_hint"],
                trend_value=metrics["trend_value"],
                trend_note=metrics["trend_note"],
            ),
            sanitize=False,
        )


# =============================================================================
# Route /dashboard
# =============================================================================
FONT = "'Be Vietnam Pro',ui-sans-serif,system-ui,sans-serif"
MONO_FONT = "'JetBrains Mono',ui-monospace,Consolas,monospace"


def _kpi(label: str, icon: str, value: str, foot: str) -> None:
    with card(pad=False, classes="gf-kpi gf-spotlight"):
        ui.html(
            f"""
<div class="gf-kpi-top">
  <div class="gf-kpi-label">{esc(label)}</div>
  <div class="gf-kpi-icon"><span class="material-icons">{esc(icon)}</span></div>
</div>
<div class="gf-kpi-value gf-num">{value}</div>
<div class="gf-kpi-foot">{foot}</div>
""",
            sanitize=False,
        )


def _gpa_chart(trend: list[dict]) -> None:
    completed = [row for row in trend if row["gpa"] is not None]
    if not completed:
        with card(pad=False, classes="gf-card-pad"):
            ui.html(
                '<div class="gf-eyebrow">Xu hướng</div>'
                '<div style="color:#9AA3B2;font-size:13px;margin-top:8px">'
                "Chưa có học kỳ nào hoàn chỉnh. Nhập đủ điểm để xem biểu đồ GPA.</div>",
                sanitize=False,
            )
        return

    labels = [row["short"] for row in completed]
    values = [round(row["gpa"], 2) for row in completed]
    last_label, last_value = labels[-1], values[-1]

    options = {
        "backgroundColor": "transparent",
        "animationDuration": 900,
        "animationEasing": "cubicOut",
        "grid": {"left": 10, "right": 22, "top": 34, "bottom": 14, "containLabel": True},
        "tooltip": {
            "trigger": "axis",
            "backgroundColor": "rgba(9,12,18,.94)",
            "borderColor": "rgba(255,255,255,.12)",
            "borderWidth": 1,
            "padding": [10, 13],
            "textStyle": {"color": "#E2E8F0", "fontFamily": FONT, "fontSize": 12},
            "axisPointer": {"type": "line", "lineStyle": {"color": "rgba(56,189,248,.35)", "width": 1}},
            "formatter": "{b}  ·  GPA <b>{c}</b> / 4.0",
        },
        "xAxis": {
            "type": "category",
            "data": labels,
            "boundaryGap": ["12%", "12%"],
            "axisLine": {"lineStyle": {"color": "rgba(255,255,255,.08)"}},
            "axisTick": {"show": False},
            "axisLabel": {
                "color": "#8B96A7",
                "fontSize": 11,
                "fontFamily": FONT,
                "margin": 14,
                "hideOverlap": True,
                "overflow": "truncate",
                "width": 96,
            },
        },
        "yAxis": {
            "type": "value",
            "min": 0,
            "max": 4,
            "splitNumber": 4,
            "axisLabel": {
                "color": "#5E6776",
                "fontSize": 11,
                "fontFamily": MONO_FONT,
                "formatter": "{value}",
            },
            "splitLine": {"lineStyle": {"color": "rgba(255,255,255,.055)", "type": "dashed"}},
        },
        "series": [
            {
                "name": "GPA",
                "type": "line",
                "smooth": 0.42,
                "symbol": "circle",
                "symbolSize": 7,
                "showSymbol": True,
                "data": values,
                "lineStyle": {
                    "width": 3,
                    "color": {
                        "type": "linear",
                        "x": 0, "y": 0, "x2": 1, "y2": 0,
                        "colorStops": [
                            {"offset": 0, "color": "#38BDF8"},
                            {"offset": 1, "color": "#818CF8"},
                        ],
                    },
                    "shadowColor": "rgba(56,189,248,.35)",
                    "shadowBlur": 14,
                },
                "itemStyle": {
                    "color": "#0B0E15",
                    "borderColor": "#7DD3FC",
                    "borderWidth": 2,
                },
                "areaStyle": {
                    "color": {
                        "type": "linear",
                        "x": 0, "y": 0, "x2": 0, "y2": 1,
                        "colorStops": [
                            {"offset": 0, "color": "rgba(56,189,248,.30)"},
                            {"offset": 0.55, "color": "rgba(59,130,246,.10)"},
                            {"offset": 1, "color": "rgba(59,130,246,0)"},
                        ],
                    }
                },
                "emphasis": {"focus": "series", "scale": 1.3},
            },
            {
                "name": "Hiện tại",
                "type": "scatter",
                "data": [[last_label, last_value]],
                "symbolSize": 10,
                "itemStyle": {
                    "color": "#E0F2FE",
                    "shadowBlur": 20,
                    "shadowColor": "rgba(56,189,248,.95)",
                    "borderColor": "#38BDF8",
                    "borderWidth": 2,
                },
                "z": 5,
                "silent": True,
            },
        ],
    }

    with card(pad=True):
        ui.html(
            '<div style="display:flex;align-items:flex-start;justify-content:space-between;gap:12px">'
            '<div><div class="gf-eyebrow">Phân tích</div>'
            '<div style="font-family:\'Be Vietnam Pro\',sans-serif;font-weight:800;font-size:17px;'
            'letter-spacing:-.02em;color:#fff;margin-top:5px">Xu hướng GPA theo học kỳ</div></div>'
            '<span class="gf-badge cyan"><span class="dot"></span>4.0 scale</span></div>',
            sanitize=False,
        )
        ui.echart(options).style("height:274px;width:100%;margin-top:8px")


def _credit_ring(pct: float, passed: int, remaining: int, target: int) -> None:
    radius = 54
    circumference = 2 * math.pi * radius
    dash = max(0.0, min(1.0, pct)) * circumference
    with card(pad=True):
        ui.html(
            '<div class="gf-eyebrow">Tiến độ</div>'
            '<div style="font-family:\'Be Vietnam Pro\',sans-serif;font-weight:800;font-size:17px;'
            'letter-spacing:-.02em;color:#fff;margin-top:5px">Tiến độ tín chỉ</div>',
            sanitize=False,
        )
        ui.html(
            f"""
<div style="display:flex;justify-content:center;margin:14px 0 4px">
  <svg width="152" height="152" viewBox="0 0 152 152" role="img" aria-label="{pct*100:.0f}% hoàn thành">
    <defs>
      <linearGradient id="ring-grad" x1="0" y1="0" x2="1" y2="1">
        <stop offset="0" stop-color="{CYAN}"/><stop offset="1" stop-color="#3B82F6"/>
      </linearGradient>
      <filter id="ring-glow"><feGaussianBlur stdDeviation="3" result="b"/>
        <feMerge><feMergeNode in="b"/><feMergeNode in="SourceGraphic"/></feMerge></filter>
    </defs>
    <circle cx="76" cy="76" r="{radius}" fill="none" stroke="rgba(255,255,255,.055)" stroke-width="10"/>
    <circle cx="76" cy="76" r="{radius}" fill="none" stroke="url(#ring-grad)" stroke-width="10"
      stroke-linecap="round" transform="rotate(-90 76 76)"
      stroke-dasharray="{dash:.2f} {circumference:.2f}" filter="url(#ring-glow)"/>
    <text x="76" y="70" text-anchor="middle" fill="#F8FAFC" font-family="JetBrains Mono,monospace"
      font-size="31" font-weight="800" style="font-variant-numeric:tabular-nums">{pct*100:.0f}%</text>
    <text x="76" y="92" text-anchor="middle" fill="#5E6776" font-family="Be Vietnam Pro,sans-serif"
      font-size="10.5" letter-spacing="1.6">HOÀN THÀNH</text>
  </svg>
</div>
<div style="text-align:center;margin-top:2px">
  <div class="gf-num" style="font-size:13px;color:#CBD5E1;font-weight:600">{passed} <span style="color:#5E6776">/ {target} tín chỉ</span></div>
  <div style="font-size:11.5px;color:#8B96A7;margin-top:5px">còn thiếu <b style="color:#7DD3FC">{remaining}</b> tín chỉ</div>
</div>
""",
            sanitize=False,
        )


def _distribution(counts: dict[str, int]) -> None:
    total = sum(counts.values())
    with card(pad=True):
        ui.html(
            '<div style="display:flex;align-items:flex-start;justify-content:space-between;gap:10px">'
            '<div><div class="gf-eyebrow">Kết quả</div>'
            '<div style="font-family:\'Be Vietnam Pro\',sans-serif;font-weight:800;font-size:17px;'
            'letter-spacing:-.02em;color:#fff;margin-top:5px">Phân bố điểm chữ</div></div>'
            f'<span class="gf-badge silver"><span class="dot"></span>{total} môn</span></div>',
            sanitize=False,
        )
        if total == 0:
            ui.html(
                '<div style="color:#9AA3B2;font-size:12.5px;margin-top:16px">'
                "Chưa có môn nào hoàn chỉnh để thống kê.</div>",
                sanitize=False,
            )
            return

        segments = []
        for letter in LETTER_ORDER:
            count = counts.get(letter, 0)
            if count <= 0:
                continue
            width = count / total * 100
            segments.append(
                f'<div title="{letter}: {count} môn" style="width:{width:.4f}%;'
                f"background:{LETTER_COLORS.get(letter, '#94A3B8')};"
                f'box-shadow:0 0 16px -2px {LETTER_COLORS.get(letter, "#94A3B8")}66"></div>'
            )
        chips = []
        for letter in LETTER_ORDER:
            count = counts.get(letter, 0)
            color = LETTER_COLORS.get(letter, "#94A3B8")
            opacity = "1" if count else ".38"
            chips.append(
                f'<span style="display:inline-flex;align-items:center;gap:5px;padding:3px 8px;'
                f'border-radius:999px;font-size:10.5px;font-weight:700;color:{color};opacity:{opacity};'
                f'background:{color}14;border:1px solid {color}33">{letter}'
                f'<b style="font-family:JetBrains Mono,monospace;font-variant-numeric:tabular-nums">{count}</b></span>'
            )
        ui.html(
            f'<div style="display:flex;height:11px;border-radius:999px;overflow:hidden;'
            f'gap:2px;background:rgba(255,255,255,.05);margin-top:17px">{"".join(segments)}</div>'
            f'<div style="display:flex;flex-wrap:wrap;gap:6px;margin-top:13px">{"".join(chips)}</div>',
            sanitize=False,
        )


def _demo_bar(storage: Storage) -> None:
    with ui.element("div").classes("gf-card").style(
        "display:flex;align-items:center;gap:12px;flex-wrap:wrap;"
        "padding:11px 14px;margin-bottom:16px;border-color:rgba(56,189,248,.20);"
        "background:linear-gradient(100deg,rgba(56,189,248,.075),rgba(59,130,246,.03))"
    ):
        ui.html(
            '<div style="display:flex;align-items:center;gap:9px;min-width:0">'
            '<span class="material-icons" style="font-size:17px;color:#7DD3FC">auto_awesome</span>'
            '<span style="font-size:12.5px;color:#BAE6FD">Đang xem <b>dữ liệu mẫu</b> — 3 học kỳ, '
            'môn học lại &amp; môn đang học để thử What-If.</span></div>'
            '<div style="display:flex;gap:8px;margin-left:auto;flex-wrap:wrap">',
            sanitize=False,
        )
        button(
            "Xem môn học",
            lambda: ui.navigate.to("/subjects"),
            variant="ghost",
            icon="school",
            small=True,
        )
        button(
            "Xóa dữ liệu mẫu & bắt đầu",
            lambda: _clear_demo(storage),
            variant="danger",
            icon="delete_sweep",
            small=True,
        )
        ui.html("</div>", sanitize=False)


def _clear_demo(storage: Storage) -> None:
    storage.clear_all()
    ui.notify("Đã xóa dữ liệu mẫu. Bắt đầu hành trình của bạn!", type="positive")
    ui.navigate.to("/dashboard")


def _render_dashboard() -> None:
    storage = Storage()
    settings = storage.get_settings()
    semesters = storage.list_semesters()
    cpa = ge.compute_cpa(semesters, settings)
    trend = ge.gpa_trend(semesters, settings)

    latest_gpa = None
    latest_name = "—"
    for semester in reversed(semesters):
        result = ge.compute_semester_gpa(semester, settings)
        if result.gpa is not None:
            latest_gpa, latest_name = result.gpa, semester.name
            break

    counts = ge.letter_distribution(semesters, settings)
    pct = ge.credits_progress(settings, cpa)
    remaining = ge.credits_remaining(settings, cpa)
    tone = ge.classification_tone(cpa.classification)
    latest_tone = ge.classification_tone(ge.classify_gpa(latest_gpa))

    def actions() -> None:
        button(
            "Thêm môn học",
            lambda: ui.navigate.to("/subjects"),
            variant="primary",
            icon="add",
            small=True,
        )

    page_heading(
        "GradeFlow · Dashboard",
        "Tổng quan học tập",
        "Toàn cảnh CPA, GPA, tín chỉ và phân bố điểm — cập nhật trực tiếp từ SQLite.",
        actions=actions,
    )

    if settings.is_demo:
        _demo_bar(storage)

    total_subjects = sum(len(s.subjects) for s in semesters)
    tone_hex = {
        "emerald": "#6EE7B7", "cyan": "#7DD3FC",
        "amber": "#FCD34D", "rose": "#FDA4AF",
    }.get(tone, "#94A3B8")
    with ui.element("div").classes("gf-grid gf-grid-4").style("margin-bottom:16px"):
        _kpi(
            "CPA tích lũy",
            "workspace_premium",
            f'{ge.fmt(cpa.cpa, 2)}<span class="unit">/ 4.0</span>',
            f'<span class="gf-badge {tone}"><span class="dot"></span>{esc(cpa.classification)}</span>'
            f'<span class="gf-num">{cpa.gpa_credits} tín chỉ tính GPA</span>',
        )
        _kpi(
            "GPA học kỳ gần nhất",
            "trending_up",
            f'{ge.fmt(latest_gpa, 2)}<span class="unit">/ 4.0</span>',
            f'<span class="gf-badge {latest_tone}"><span class="dot"></span>{esc(ge.classify_gpa(latest_gpa))}</span>'
            f'<span style="white-space:nowrap;overflow:hidden;text-overflow:ellipsis">{esc(latest_name)}</span>',
        )
        _kpi(
            "Tín chỉ tích lũy",
            "verified",
            f'{cpa.passed_credits}<span class="unit">/ {settings.target_credits}</span>',
            f'<span class="gf-num" style="color:#7DD3FC">{pct*100:.0f}%</span>'
            f'<span>mục tiêu tốt nghiệp · còn {remaining}</span>',
        )
        _kpi(
            "Xếp loại học lực",
            "military_tech",
            f'<span style="font-family:Be Vietnam Pro,sans-serif;font-size:26px;'
            f'letter-spacing:-.02em;color:{tone_hex}">{esc(cpa.classification)}</span>',
            f'<span class="gf-num">{len(semesters)} kỳ</span>'
            f'<span>· {total_subjects} môn · {cpa.gpa_credits} TC tính GPA</span>',
        )

    with ui.element("div").classes("gf-dash-main"):
        with ui.element("div").style("min-width:0;display:flex;flex-direction:column;gap:16px"):
            _gpa_chart(trend)
            with card(pad=True):
                pending = [
                    (semester, subject)
                    for semester in semesters
                    for subject in semester.subjects
                    if subject.ungraded_components
                ]
                header = (
                    '<div style="display:flex;align-items:center;justify-content:space-between;gap:10px">'
                    '<div><div class="gf-eyebrow">Đang học</div>'
                    '<div style="font-family:\'Be Vietnam Pro\',sans-serif;font-weight:800;font-size:17px;'
                    'letter-spacing:-.02em;color:#fff;margin-top:5px">Môn chờ chốt điểm</div></div>'
                    f'<span class="gf-badge amber"><span class="dot"></span>{len(pending)} môn</span></div>'
                )
                ui.html(header, sanitize=False)
                if not pending:
                    ui.html(
                        '<div style="color:#9AA3B2;font-size:12.5px;margin-top:14px">'
                        "Mọi môn đã có điểm. Tuyệt vời! 🎉</div>",
                        sanitize=False,
                    )
                else:
                    rows = []
                    for semester, subject in pending[:4]:
                        target = ge.compute_what_if_target(subject, settings)
                        hint = target.targets.get("A+")
                        hint_text = (
                            "Không thể đạt A+" if hint is None
                            else ("Đã đảm bảo A+" if hint <= 0 else f"Cần {hint:.1f} điểm cuối kỳ để đạt A+")
                        )
                        color = {
                            "indigo": "#818CF8", "violet": "#A78BFA", "blue": "#60A5FA",
                            "cyan": "#38BDF8", "emerald": "#10B981", "amber": "#F59E0B",
                            "rose": "#F43F5E", "slate": "#94A3B8",
                        }.get(subject.color, "#818CF8")
                        rows.append(
                            f'<div style="display:flex;align-items:center;gap:12px;padding:11px 0;'
                            f'border-top:1px solid rgba(255,255,255,.055)">'
                            f'<span style="width:7px;height:7px;border-radius:99px;background:{color};'
                            f'box-shadow:0 0 10px {color}"></span>'
                            f'<div style="min-width:0;flex:1"><div style="font-size:12.5px;color:#E2E8F0;'
                            f'font-weight:600;white-space:nowrap;overflow:hidden;text-overflow:ellipsis">'
                            f'{esc(subject.name)}</div>'
                            f'<div style="font-size:10.5px;color:#5E6776;margin-top:2px">'
                            f'{esc(subject.code or "—")} · {subject.credits} TC · {esc(semester.name)}</div></div>'
                            f'<div style="text-align:right;flex:0 0 auto"><div class="gf-num" '
                            f'style="font-size:13px;font-weight:700;color:#7DD3FC">'
                            f'{ge.fmt(ge.weighted_average(subject), 1)}</div>'
                            f'<div style="font-size:9.5px;color:#5E6776;margin-top:2px">{esc(hint_text)}</div></div>'
                            f"</div>"
                        )
                    ui.html("".join(rows), sanitize=False)

        with ui.element("div").classes("gf-dash-side"):
            _credit_ring(pct, cpa.passed_credits, remaining, settings.target_credits)
            _distribution(counts)


def register_dashboard() -> None:
    @ui.page("/dashboard", title="Tổng quan · GradeFlow")
    def dashboard_page() -> None:
        page_shell("dashboard", "Tổng quan", _render_dashboard)


# =============================================================================
# Route /subjects
# =============================================================================
COLOR_OPTIONS = {
    "indigo": "Indigo",
    "violet": "Violet",
    "blue": "Blue",
    "cyan": "Cyan",
    "emerald": "Emerald",
    "amber": "Amber",
    "rose": "Rose",
    "slate": "Slate",
}


def _status_badge(subject: Subject, settings) -> str:
    if subject.exclude_gpa:
        return '<span class="gf-badge silver"><span class="dot"></span>Không tính GPA</span>'
    if subject.is_fully_graded:
        return '<span class="gf-badge emerald"><span class="dot"></span>Đã chốt</span>'
    if subject.is_partially_graded:
        return '<span class="gf-badge amber"><span class="dot"></span>Đang học</span>'
    return '<span class="gf-badge slate"><span class="dot"></span>Chưa nhập điểm</span>'


def _subject_header_html(subject: Subject, settings) -> str:
    avg = ge.weighted_average(subject)
    color = COLOR_HEX.get(subject.color, COLOR_HEX["indigo"])
    letter = ge.to_letter(avg, settings) if avg is not None else None
    point = ge.to_grade_point(avg, settings) if avg is not None else None
    badge = letter_badge(letter) if letter else '<span class="gf-badge slate">—</span>'
    width = 0 if avg is None else max(2.0, min(100.0, avg * 10))
    weight_ok = ge.weights_valid(subject)
    weight_note = "" if weight_ok else (
        f'<span class="gf-badge rose" style="margin-left:6px"><span class="dot"></span>'
        f"Tổng trọng số {subject.total_weight*100:.0f}%</span>"
    )
    unit = "TC" if subject.credits != 1 else "TC"
    return f"""
<div style="display:flex;align-items:center;gap:14px;flex-wrap:wrap">
  <span style="width:9px;height:9px;border-radius:99px;background:{color};
    box-shadow:0 0 12px {color}aa;flex:0 0 auto"></span>
  <div style="min-width:0;flex:1">
    <div style="display:flex;align-items:center;gap:9px;flex-wrap:wrap">
      <span style="font-family:'Be Vietnam Pro',sans-serif;font-weight:700;font-size:14.5px;
        letter-spacing:-.015em;color:#F4F6FA">{esc(subject.name)}</span>
      {_status_badge(subject, settings)}{weight_note}
    </div>
    <div style="font-size:11px;color:#5E6776;margin-top:4px">
      {esc(subject.code or "—")} · {subject.credits} {unit} · {len(subject.components)} đầu điểm
    </div>
  </div>
  <div style="display:flex;align-items:center;gap:12px;flex:0 0 auto">
    <div style="text-align:right">
      <div class="gf-num" style="font-family:'JetBrains Mono',ui-monospace,Consolas,monospace;font-weight:800;
        font-size:19px;letter-spacing:-.03em;color:#fff;line-height:1">{ge.fmt(avg, 1)}
        <span style="font-size:10px;color:#5E6776;font-weight:600">/10</span></div>
      <div style="font-size:9.5px;color:#5E6776;margin-top:3px">
        {('<span class="gf-num">4.0 · ' + ge.fmt(point, 2) + "</span>") if point is not None else "chưa có điểm"}</div>
    </div>
    {badge}
    <span class="material-icons gf-chevron" style="font-size:18px;color:#5E6776;transition:transform .2s ease">expand_more</span>
  </div>
</div>
<div style="margin-top:12px;height:4px;border-radius:99px;background:rgba(255,255,255,.055);overflow:hidden">
  <div style="height:100%;width:{width:.2f}%;border-radius:99px;
    background:linear-gradient(90deg,{color},{color}66);box-shadow:0 0 12px {color}66"></div>
</div>
"""


def _component_editor(storage: Storage, subject: Subject, component: GradeComponent, header_el) -> None:
    def on_change(event) -> None:
        fresh = storage.get_subject(subject.id)
        if fresh is None:
            return
        value = event.value
        if value is not None and (value < 0 or value > 10):
            ui.notify("Điểm phải nằm trong 0 – 10", type="warning")
            return
        for item in fresh.components:
            if item.id == component.id:
                item.score = None if value is None else round(float(value), 1)
                break
        storage.update_subject(fresh)
        header_el.set_content(_subject_header_html(fresh, storage.get_settings()))
        ui.notify("Đã lưu điểm thành phần", type="positive")

    with ui.element("div").style(
        "display:grid;grid-template-columns:minmax(0,1fr) 104px;gap:10px;"
        "align-items:center;padding:9px 0;border-top:1px solid rgba(255,255,255,.05)"
    ):
        ui.html(
            f'<div style="min-width:0"><div style="font-size:12.5px;color:#CBD5E1;font-weight:500;'
            f'white-space:nowrap;overflow:hidden;text-overflow:ellipsis">{esc(component.name)}</div>'
            f'<div style="font-size:10px;color:#5E6776;margin-top:2px">'
            f"Trọng số {component.weight*100:.0f}%</div></div>",
            sanitize=False,
        )
        ui.number(
            value=component.score,
            min=0,
            max=10,
            step=0.1,
            precision=1,
            on_change=on_change,
        ).props("dense outlined clearable").classes("gf-input").style("width:104px")


def _subject_card(storage: Storage, settings, subject: Subject, state: dict, refresh) -> None:
    expanded = {"value": False}
    with card(pad=False) as container:
        container.style("padding:16px 17px 14px;margin-bottom:11px")
        header = ui.html(_subject_header_html(subject, settings), sanitize=False)
        header.style("cursor:pointer;user-select:none")

        detail = ui.element("div").style("display:none")

        def toggle():
            expanded["value"] = not expanded["value"]
            detail.style("display:block" if expanded["value"] else "display:none")

        header.on("click", lambda: toggle())

        with detail:
            fresh = storage.get_subject(subject.id) or subject
            ui.html(
                '<div style="display:flex;align-items:center;justify-content:space-between;'
                'gap:10px;flex-wrap:wrap;margin:6px 0 2px">'
                '<span style="font-size:10px;letter-spacing:.15em;text-transform:uppercase;'
                'color:#5E6776;font-weight:600">Đầu điểm thành phần</span></div>',
                sanitize=False,
            )
            if not fresh.components:
                ui.html(
                    '<div style="font-size:12px;color:#8B96A7;padding:8px 0">'
                    "Môn này chưa có đầu điểm. Bấm “Sửa môn” để thêm.</div>",
                    sanitize=False,
                )
            for component in fresh.components:
                _component_editor(storage, fresh, component, header)

            sum_weight = sum(c.weight for c in fresh.components)
            if abs(sum_weight - 1.0) > 1e-6:
                ui.html(
                    f'<div style="margin-top:10px"><span class="gf-badge rose">'
                    f'<span class="dot"></span>Tổng trọng số {sum_weight*100:.0f}% ≠ 100%</span></div>',
                    sanitize=False,
                )

            with ui.element("div").style("display:flex;gap:8px;margin-top:14px;flex-wrap:wrap"):
                button("Sửa môn", lambda: open_subject_dialog(storage, state, fresh, refresh), variant="ghost", icon="edit", small=True)
                button("Xóa môn", lambda: confirm_delete_subject(storage, subject, state, refresh), variant="danger", icon="delete_outline", small=True)


def open_semester_dialog(storage: Storage, state: dict, refresh) -> None:
    dialog = ui.dialog()
    with dialog, ui.card().style("padding:22px;width:min(94vw,430px)"):
        ui.html('<div class="gf-dialog-title">Tạo học kỳ mới</div>'
                '<div class="gf-dialog-sub">Ví dụ: HK2 2026–2027</div>', sanitize=False)
        name = ui.input("Tên học kỳ", value="").props("dense outlined").classes("gf-input").style("width:100%;margin-top:16px")

        def save():
            value = (name.value or "").strip()
            if not value:
                ui.notify("Vui lòng nhập tên học kỳ", type="warning")
                return
            semester = storage.add_semester(value)
            state["semester_id"] = semester.id
            dialog.close()
            ui.notify("Đã tạo học kỳ", type="positive")
            refresh()

        with ui.element("div").style("display:flex;justify-content:flex-end;gap:8px;margin-top:20px"):
            button("Hủy", dialog.close, variant="quiet")
            button("Tạo học kỳ", save, variant="primary", icon="add")
    dialog.open()


def confirm_delete_semester(storage: Storage, semester, state: dict, refresh) -> None:
    dialog = ui.dialog()
    with dialog, ui.card().style("padding:22px;width:min(94vw,430px)"):
        ui.html('<div class="gf-dialog-title">Xóa học kỳ?</div>'
                f'<div class="gf-dialog-sub">Toàn bộ môn trong “{esc(semester.name)}” sẽ bị xóa vĩnh viễn.</div>',
                sanitize=False)

        def remove():
            storage.delete_semester(semester.id)
            state["semester_id"] = None
            dialog.close()
            ui.notify("Đã xóa học kỳ", type="positive")
            refresh()

        with ui.element("div").style("display:flex;justify-content:flex-end;gap:8px;margin-top:20px"):
            button("Hủy", dialog.close, variant="quiet")
            button("Xóa học kỳ", remove, variant="danger", icon="delete")
    dialog.open()


def confirm_delete_subject(storage: Storage, subject: Subject, state: dict, refresh) -> None:
    dialog = ui.dialog()
    with dialog, ui.card().style("padding:22px;width:min(94vw,430px)"):
        ui.html('<div class="gf-dialog-title">Xóa môn học?</div>'
                f'<div class="gf-dialog-sub">“{esc(subject.name)}” và toàn bộ đầu điểm sẽ bị xóa.</div>',
                sanitize=False)

        def remove():
            storage.delete_subject(subject.id)
            dialog.close()
            ui.notify("Đã xóa môn học", type="positive")
            refresh()

        with ui.element("div").style("display:flex;justify-content:flex-end;gap:8px;margin-top:20px"):
            button("Hủy", dialog.close, variant="quiet")
            button("Xóa môn", remove, variant="danger", icon="delete")
    dialog.open()


def open_subject_dialog(
    storage: Storage,
    state: dict,
    subject: Subject | None = None,
    refresh=None,
    semester_id: str | None = None,
) -> None:
    semester_id = subject.semester_id if subject else (semester_id or state.get("semester_id"))
    if not semester_id:
        ui.notify("Hãy tạo hoặc chọn một học kỳ trước", type="warning")
        return

    items: list[dict] = [
        {
            "id": c.id,
            "name": c.name,
            "weight": c.weight * 100,
            "score": c.score,
        }
        for c in (subject.components if subject else [
            GradeComponent(id="c-cc", name="Chuyên cần", weight=0.1, score=None),
            GradeComponent(id="c-gk", name="Giữa kỳ", weight=0.3, score=None),
            GradeComponent(id="c-ck", name="Cuối kỳ", weight=0.6, score=None),
        ])
    ]

    dialog = ui.dialog()
    with dialog, ui.card().style("padding:22px 22px 18px;width:min(94vw,640px);max-height:90vh;overflow:auto"):
        ui.html(
            f'<div class="gf-dialog-title">{esc("Sửa môn học" if subject else "Thêm môn học")}</div>'
            '<div class="gf-dialog-sub">Điểm hệ 10 · tổng trọng số phải bằng 100%</div>',
            sanitize=False,
        )
        with ui.element("div").style(
            "display:grid;grid-template-columns:1.5fr 1fr .7fr;gap:10px;margin-top:16px"
        ):
            name_input = ui.input("Tên môn học", value=subject.name if subject else "").props("dense outlined").classes("gf-input")
            code_input = ui.input("Mã môn", value=subject.code if subject else "").props("dense outlined").classes("gf-input")
            credits_input = ui.number("Tín chỉ", value=subject.credits if subject else 3, min=1, max=30, step=1, precision=0).props("dense outlined").classes("gf-input")
        with ui.element("div").style(
            "display:grid;grid-template-columns:1fr 1fr;gap:10px;margin-top:10px"
        ):
            color_select = ui.select(COLOR_OPTIONS, value=subject.color if subject else "indigo", label="Màu nhãn").props("dense outlined").classes("gf-input gf-select")
            exclude_switch = ui.switch("Không tính GPA (GDTC, GDQP…)", value=bool(subject.exclude_gpa) if subject else False)
            exclude_switch.style("margin-top:8px")

        ui.html(
            '<div style="display:flex;align-items:center;justify-content:space-between;'
            'gap:10px;margin:18px 0 4px">'
            '<span style="font-size:10px;letter-spacing:.16em;text-transform:uppercase;'
            'color:#8B96A7;font-weight:600">Đầu điểm &amp; trọng số</span>'
            '<span class="material-icons" style="font-size:15px;color:#5E6776">tune</span></div>',
            sanitize=False,
        )
        rows = ui.column().style("width:100%;gap:0")
        total_label = ui.html("", sanitize=False)

        def total_weight_pct() -> float:
            return sum(max(0.0, float(it["weight"] or 0)) for it in items)

        def update_total() -> None:
            total = total_weight_pct()
            ok = abs(total - 100.0) < 0.05
            tone = "emerald" if ok else "rose"
            icon = "check_circle" if ok else "error_outline"
            total_label.set_content(
                f'<div style="margin-top:8px"><span class="gf-badge {tone}">'
                f'<span class="material-icons" style="font-size:13px">{icon}</span>'
                f"Tổng trọng số: {total:.0f}%</span>"
                + ("" if ok else '<span style="font-size:10.5px;color:#8B96A7;margin-left:8px">'
                   "Cần đúng 100% để lưu</span>")
                + "</div>"
            )

        def render_rows() -> None:
            rows.clear()
            with rows:
                for index, item in enumerate(items):
                    with ui.element("div").style(
                        "display:grid;grid-template-columns:minmax(0,1fr) 92px 84px 34px;"
                        "gap:8px;align-items:center;padding:7px 0;"
                        "border-top:1px solid rgba(255,255,255,.055)"
                    ):
                        ui.input(
                            placeholder="Tên đầu điểm",
                            value=item["name"],
                            on_change=lambda e, it=item: it.__setitem__("name", e.value or ""),
                        ).props("dense outlined").classes("gf-input")
                        ui.number(
                            value=item["weight"],
                            min=0,
                            max=100,
                            step=5,
                            precision=0,
                            suffix="%",
                            on_change=lambda e, it=item: (
                                it.__setitem__("weight", e.value or 0.0),
                                update_total(),
                            ),
                        ).props("dense outlined").classes("gf-input")
                        ui.number(
                            value=item["score"],
                            min=0,
                            max=10,
                            step=0.1,
                            precision=1,
                            placeholder="Điểm",
                            on_change=lambda e, it=item: it.__setitem__("score", e.value),
                        ).props("dense outlined clearable").classes("gf-input")
                        ui.button(
                            icon="remove_circle_outline",
                            color=None,
                            on_click=lambda it=item, idx=index: (items.remove(it), render_rows(), update_total()),
                        ).props("flat round dense color=grey").style("color:#F43F5E")

        def add_row() -> None:
            items.append({"id": GradeComponent(name="Đầu điểm", weight=0.0).id, "name": "", "weight": 0, "score": None})
            render_rows()
            update_total()

        render_rows()
        update_total()
        with ui.element("div").style("margin-top:10px"):
            button("+ Thêm đầu điểm", add_row, variant="quiet", icon="add", small=True)

        def save() -> None:
            name = (name_input.value or "").strip()
            if not name:
                ui.notify("Vui lòng nhập tên môn học", type="warning")
                return
            total = total_weight_pct()
            if abs(total - 100.0) > 0.05:
                ui.notify(f"Tổng trọng số đang là {total:.0f}%, cần đúng 100%", type="negative")
                return
            if not items:
                ui.notify("Cần ít nhất một đầu điểm", type="warning")
                return
            components: list[GradeComponent] = []
            for item in items:
                if not (item["name"] or "").strip():
                    ui.notify("Tên đầu điểm không được để trống", type="warning")
                    return
                score = item["score"]
                if score is not None and (score < 0 or score > 10):
                    ui.notify("Điểm phải nằm trong 0 – 10", type="warning")
                    return
                components.append(
                    GradeComponent(
                        id=item["id"],
                        name=item["name"].strip(),
                        weight=round(float(item["weight"]) / 100.0, 6),
                        score=None if score is None else round(float(score), 1),
                    )
                )
            try:
                if subject is None:
                    storage.add_subject(
                        semester_id,
                        Subject(
                            semester_id=semester_id,
                            code=code_input.value or "",
                            name=name,
                            credits=int(credits_input.value or 3),
                            exclude_gpa=bool(exclude_switch.value),
                            color=color_select.value or "indigo",
                            components=components,
                        ),
                    )
                    message = "Đã thêm môn học"
                else:
                    subject.name = name
                    subject.code = code_input.value or ""
                    subject.credits = int(credits_input.value or 3)
                    subject.exclude_gpa = bool(exclude_switch.value)
                    subject.color = color_select.value or "indigo"
                    subject.components = components
                    storage.update_subject(subject)
                    message = "Đã cập nhật môn học"
            except Exception as exc:  # noqa: BLE001 - surfaced to the user
                ui.notify(f"Không lưu được: {exc}", type="negative")
                return
            dialog.close()
            ui.notify(message, type="positive")
            if refresh is not None:
                refresh()

        with ui.element("div").style(
            "display:flex;justify-content:flex-end;gap:8px;margin-top:20px;"
            "padding-top:16px;border-top:1px solid rgba(255,255,255,.06)"
        ):
            button("Hủy", dialog.close, variant="quiet")
            button("Lưu môn học", save, variant="primary", icon="check")

    dialog.open()


def _norm_text(value: str) -> str:
    """Accent-insensitive lowercase search key (Vietnamese-friendly)."""
    text = unicodedata.normalize("NFD", value or "")
    text = "".join(ch for ch in text if unicodedata.category(ch) != "Mn")
    return text.replace("đ", "d").replace("Đ", "D").lower().strip()


def _render_subject_results(storage: Storage, state: dict, refresh) -> None:
    semesters = storage.list_semesters()
    if not semesters:
        return
    settings = storage.get_settings()

    query = (state.get("query") or "").strip()
    q = _norm_text(query)
    filter_id = state.get("semester_filter") or "all"
    ids = [s.id for s in semesters]
    if filter_id != "all" and filter_id not in ids:
        filter_id = state["semester_filter"] = "all"
    selected = semesters if filter_id == "all" else [s for s in semesters if s.id == filter_id]

    shown = 0
    for semester in selected:
        sem_match = bool(q) and q in _norm_text(semester.name)
        if not q:
            subjects = semester.subjects
        elif sem_match:
            subjects = semester.subjects
        else:
            subjects = [
                sub for sub in semester.subjects
                if q in _norm_text(sub.name) or q in _norm_text(sub.code)
            ]
        if q and not subjects:
            continue
        shown += 1

        gpa = ge.compute_semester_gpa(semester, settings).gpa
        credits = sum(sub.credits for sub in semester.subjects)
        gpa_badge = (
            f'<span class="gf-badge cyan" style="font-family:JetBrains Mono,monospace">GPA {gpa:.2f}</span>'
            if gpa is not None else ""
        )
        with ui.element("div").style(
            "display:flex;align-items:center;gap:10px;flex-wrap:wrap;padding:4px 2px 10px"
        ):
            ui.html(
                '<span class="material-icons" style="font-size:19px;color:#7DD3FC">folder_open</span>'
                f'<span style="font-family:Be Vietnam Pro,sans-serif;font-weight:800;font-size:17px;'
                f'letter-spacing:-.02em;color:#fff">{esc(semester.name)}</span>'
                f'<span class="gf-badge silver">{len(semester.subjects)} môn</span>'
                f'<span class="gf-badge silver">{credits} tín chỉ</span>{gpa_badge}',
                sanitize=False,
            )
            with ui.element("div").style("display:flex;gap:7px;margin-left:auto;flex-wrap:wrap"):
                button(
                    "Thêm môn",
                    lambda sid=semester.id: open_subject_dialog(storage, state, None, refresh, sid),
                    variant="primary",
                    icon="add",
                    small=True,
                )
                button(
                    "Xóa học kỳ",
                    lambda sem=semester: confirm_delete_semester(storage, sem, state, refresh),
                    variant="danger",
                    icon="delete_outline",
                    small=True,
                )

        if not subjects:
            with card(pad=True) as empty:
                empty.style("text-align:center;padding:30px 20px;margin-bottom:12px")
                ui.html(
                    '<div style="color:#9AA3B2;font-size:13px">Học kỳ này chưa có môn học nào.</div>',
                    sanitize=False,
                )
            continue
        for subject in subjects:
            _subject_card(storage, settings, subject, state, refresh)

    if shown == 0:
        with card(pad=True) as empty:
            empty.style("text-align:center;padding:36px 20px")
            ui.html(
                '<div style="font-size:13px;color:#9AA3B2">'
                "Không tìm thấy môn học hoặc học kỳ phù hợp.</div>",
                sanitize=False,
            )
            with ui.element("div").style("display:flex;justify-content:center;margin-top:14px"):
                def clear_filters() -> None:
                    state["query"] = ""
                    state["semester_filter"] = "all"
                    refresh()

                button("Xóa bộ lọc", clear_filters, variant="ghost", icon="filter_alt_off", small=True)


def _render_subjects_page() -> None:
    storage = Storage()
    state: dict = {"semester_id": None, "query": "", "semester_filter": "all"}
    holder: dict = {"container": None}

    def full_refresh() -> None:
        body.refresh()

    def render_results() -> None:
        container = holder.get("container")
        if container is None:
            return
        container.clear()
        with container:
            _render_subject_results(storage, state, full_refresh)

    @ui.refreshable
    def body() -> None:
        semesters = storage.list_semesters()

        def actions() -> None:
            button(
                "Tạo học kỳ",
                lambda: open_semester_dialog(storage, state, full_refresh),
                variant="ghost",
                icon="calendar_add",
                small=True,
            )

        page_heading(
            "GradeFlow · Học vụ",
            "Học kỳ & môn học",
            "Quản lý đầu điểm theo trọng số, tìm kiếm theo tên môn hoặc học kỳ, theo dõi điểm chữ và trạng thái hoàn thành.",
            actions=actions,
        )

        if not semesters:
            holder["container"] = None
            with card(pad=True) as empty:
                empty.style("text-align:center;padding:52px 24px")
                ui.html(
                    '<div style="width:58px;height:58px;margin:0 auto 18px;border-radius:18px;'
                    'display:grid;place-items:center;background:rgba(56,189,248,.08);'
                    'border:1px solid rgba(56,189,248,.2)">'
                    '<span class="material-icons" style="font-size:28px;color:#7DD3FC">school</span></div>'
                    '<div style="font-family:Be Vietnam Pro,sans-serif;font-weight:800;font-size:20px;'
                    'letter-spacing:-.02em;color:#fff">Chưa có học kỳ nào</div>'
                    '<div style="color:#9AA3B2;font-size:13px;margin-top:8px">Tạo học kỳ đầu tiên để bắt đầu '
                    "nhập điểm, hoặc nạp lại dữ liệu mẫu để khám phá.</div>",
                    sanitize=False,
                )
                with ui.element("div").style("display:flex;justify-content:center;gap:9px;margin-top:20px;flex-wrap:wrap"):
                    button(
                        "Tạo học kỳ",
                        lambda: open_semester_dialog(storage, state, full_refresh),
                        variant="primary",
                        icon="add",
                    )

                    def restore() -> None:
                        storage.load_demo()
                        state["semester_id"] = None
                        state["query"] = ""
                        state["semester_filter"] = "all"
                        ui.notify("Đã nạp dữ liệu mẫu", type="positive")
                        full_refresh()

                    button("Nạp dữ liệu mẫu", restore, variant="ghost", icon="auto_awesome")
            return

        ids = [s.id for s in semesters]
        if state.get("semester_filter") not in (["all"] + ids):
            state["semester_filter"] = "all"
        if state.get("semester_id") not in ids:
            state["semester_id"] = ids[0]

        def on_query(event) -> None:
            state["query"] = event.value or ""
            render_results()

        def on_filter(event) -> None:
            state["semester_filter"] = event.value or "all"
            if state["semester_filter"] != "all":
                state["semester_id"] = state["semester_filter"]
            render_results()

        with card(pad=False) as bar:
            bar.style(
                "display:flex;align-items:center;gap:10px;flex-wrap:wrap;"
                "padding:12px 14px;margin-bottom:16px"
            )
            ui.html(
                '<span class="material-icons" style="font-size:18px;color:#7DD3FC">search</span>',
                sanitize=False,
            )
            ui.input(
                placeholder="Tìm môn học, mã môn hoặc học kỳ…",
                value=state.get("query", ""),
                on_change=on_query,
            ).props("dense outlined clearable").classes("gf-input").style(
                "min-width:220px;flex:1;max-width:360px"
            )
            ui.select(
                {"all": "Tất cả học kỳ", **{s.id: s.name for s in semesters}},
                value=state["semester_filter"],
                on_change=on_filter,
            ).props("dense outlined").classes("gf-input gf-select").style(
                "min-width:210px;flex:1;max-width:330px"
            )

        container = ui.element("div")
        holder["container"] = container
        render_results()

    body()


def register_subjects() -> None:
    @ui.page("/subjects", title="Môn học · GradeFlow")
    def subjects_page() -> None:
        page_shell("subjects", "Môn học", _render_subjects_page)


# =============================================================================
# Route /simulator
# =============================================================================
TARGET_TONES = {
    "A+": EMERALD,
    "A": "#34D399",
    "B+": CYAN,
    "B": "#60A5FA",
    "D": AMBER,
}


def _pill(letter: str, value: float | None) -> str:
    color = TARGET_TONES.get(letter, "#94A3B8")
    if value is None:
        return (
            f'<span title="Không thể đạt {letter} dù phần còn lại đạt 10.0" '
            f'style="display:inline-flex;align-items:center;gap:5px;padding:4px 8px;border-radius:8px;'
            f'font-size:10.5px;font-weight:600;color:#64748B;background:rgba(255,255,255,.03);'
            f'border:1px solid rgba(255,255,255,.07);opacity:.6">{letter} · không thể</span>'
        )
    if value <= 0:
        return (
            f'<span title="Đã chắc chắn đạt {letter} với các điểm đã có" '
            f'style="display:inline-flex;gap:5px;padding:4px 8px;border-radius:8px;font-size:10.5px;'
            f'font-weight:700;color:{color};background:{color}16;border:1px solid {color}38">'
            f"{letter} · đã chắc</span>"
        )
    full = f"Cần tối thiểu {value:.1f} điểm phần còn lại để đạt {letter}"
    return (
        f'<span title="{full}" style="display:inline-flex;align-items:center;gap:5px;'
        f'padding:4px 8px;border-radius:8px;font-size:10.5px;font-weight:600;color:{color};'
        f"background:{color}12;border:1px solid {color}2e;font-variant-numeric:tabular-nums\">"
        f'{letter} <b style="font-family:JetBrains Mono,monospace;font-weight:800">{value:.1f}</b></span>'
    )


def _header_html(
    projected_cpa: float | None,
    projected_gpa: float | None,
    actual_cpa: float | None,
    actual_gpa: float | None,
    semester_name: str,
) -> str:
    def delta(cur: float | None, base: float | None) -> str:
        if cur is None:
            return '<span style="color:#5E6776">chưa đủ dữ liệu dự kiến</span>'
        if base is None:
            return '<span style="color:#7DD3FC">mô phỏng mới</span>'
        diff = cur - base
        color = EMERALD if diff > 0.0005 else (ROSE if diff < -0.0005 else "#8B96A7")
        sign = "+" if diff > 0 else ""
        return f'<span style="color:{color};font-weight:700">{sign}{diff:.2f}</span>' \
               f'<span style="color:#5E6776"> so với hiện tại</span>'

    return f"""
<div style="display:flex;align-items:center;gap:clamp(16px,3vw,34px);flex-wrap:wrap;flex:1;min-width:0">
  <div style="min-width:0">
    <div style="font-size:9.5px;letter-spacing:.17em;text-transform:uppercase;color:#8B96A7;font-weight:600">CPA dự kiến</div>
    <div class="gf-num" style="font-family:'JetBrains Mono',ui-monospace,Consolas,monospace;font-weight:800;
      font-size:clamp(30px,4vw,40px);letter-spacing:-.05em;line-height:1;color:#fff;margin-top:6px">
      {ge.fmt(projected_cpa, 2)}<span style="font-size:12px;color:#5E6776;font-weight:600"> / 4.0</span></div>
    <div style="font-size:11px;margin-top:5px">{delta(projected_cpa, actual_cpa)}</div>
  </div>
  <div style="width:1px;align-self:stretch;background:linear-gradient(transparent,rgba(255,255,255,.10),transparent)"></div>
  <div style="min-width:0">
    <div style="font-size:9.5px;letter-spacing:.17em;text-transform:uppercase;color:#8B96A7;font-weight:600">
      GPA kỳ dự kiến <span style="color:#405063;text-transform:none;letter-spacing:0">· {esc(semester_name)}</span></div>
    <div class="gf-num" style="font-family:'JetBrains Mono',ui-monospace,Consolas,monospace;font-weight:800;
      font-size:clamp(23px,3vw,29px);letter-spacing:-.04em;line-height:1;color:#E8F4FF;margin-top:7px">
      {ge.fmt(projected_gpa, 2)}<span style="font-size:11px;color:#5E6776;font-weight:600"> / 4.0</span></div>
    <div style="font-size:11px;margin-top:5px">{delta(projected_gpa, actual_gpa)}</div>
  </div>
  <div style="display:flex;align-items:center;gap:7px;flex-wrap:wrap">
    <span class="gf-badge sapphire"><span class="dot"></span>What-If real-time</span>
    <span class="gf-badge silver">Không ghi vào dữ liệu</span>
  </div>
</div>
"""


def _subject_row(storage: Storage, settings, subject: Subject, overrides: dict, refresh_header) -> None:
    current = ge.weighted_average(subject)
    letter = ge.to_letter(current, settings) if current is not None else None
    target = ge.compute_what_if_target(subject, settings)
    color = {
        "indigo": "#818CF8", "violet": "#A78BFA", "blue": "#60A5FA",
        "cyan": CYAN, "emerald": EMERALD, "amber": AMBER, "rose": ROSE, "slate": "#94A3B8",
    }.get(subject.color, "#818CF8")

    with card(pad=False) as row:
        row.style("padding:15px 17px 14px;margin-bottom:10px")
        if subject.is_fully_graded:
            status = (
                f'<span class="gf-badge emerald"><span class="dot"></span>Đã chốt</span>'
            )
            pills = (
                f'<span style="font-size:11px;color:#8B96A7">Điểm hiện tại '
                f'<b class="gf-num" style="color:#E2E8F0">{ge.fmt(current, 1)}</b> · '
                f"mô phỏng cải thiện bằng slider</span>"
            )
        else:
            pending_count = len(subject.ungraded_components)
            status = f'<span class="gf-badge amber"><span class="dot"></span>{pending_count} đầu điểm chờ</span>'
            pills = "".join(
                _pill(letter_, target.targets.get(letter_)) for letter_ in TARGET_LETTERS
            )

        ui.html(
            f'<div style="display:flex;align-items:center;gap:12px;flex-wrap:wrap">'
            f'<span style="width:8px;height:8px;border-radius:99px;background:{color};'
            f'box-shadow:0 0 10px {color}"></span>'
            f'<div style="min-width:0;flex:1"><div style="font-size:13.5px;color:#F1F5F9;font-weight:600;'
            f'white-space:nowrap;overflow:hidden;text-overflow:ellipsis">{esc(subject.name)}</div>'
            f'<div style="font-size:10.5px;color:#5E6776;margin-top:3px">'
            f'{esc(subject.code or "—")} · {subject.credits} TC · hiện tại '
            f'<b class="gf-num" style="color:#BAE6FD">{ge.fmt(current, 1)}</b>/10</div></div>'
            f"{status}{letter_badge(letter) if letter else ''}</div>"
            f'<div style="display:flex;gap:6px;flex-wrap:wrap;margin-top:11px">{pills}</div>',
            sanitize=False,
        )

        value = overrides.get(subject.id, current if current is not None else 7.0)
        value_label = ui.html(
            f'<span class="gf-num" style="font-family:\'JetBrains Mono\',ui-monospace,Consolas,monospace;'
            f'font-weight:800;font-size:17px;color:#7DD3FC">{value:.1f}</span>'
            f'<span style="font-size:10px;color:#5E6776"> /10</span>',
            sanitize=False,
        )

        with ui.element("div").style(
            "display:flex;align-items:center;gap:14px;margin-top:12px"
        ):
            slider = ui.slider(min=0, max=10, step=0.1, value=value).style("flex:1")

            def on_slide(event, sid=subject.id) -> None:
                overrides[sid] = round(float(event.value or 0), 1)
                value_label.set_content(
                    f'<span class="gf-num" style="font-family:\'JetBrains Mono\',ui-monospace,Consolas,monospace;'
                    f'font-weight:800;font-size:17px;color:#7DD3FC">{overrides[sid]:.1f}</span>'
                    f'<span style="font-size:10px;color:#5E6776"> /10</span>'
                )
                refresh_header()

            slider.on_value_change(on_slide)
            value_label.style("min-width:58px;text-align:right")


def _render_simulator() -> None:
    storage = Storage()
    settings = storage.get_settings()
    semesters = storage.list_semesters()
    actual_cpa_result = ge.compute_cpa(semesters, settings)
    actual_cpa = actual_cpa_result.cpa

    sim_semester = next(
        (s for s in reversed(semesters) if any(not sub.is_fully_graded for sub in s.subjects)),
        semesters[-1] if semesters else None,
    )
    actual_sem_gpa = (
        ge.compute_semester_gpa(sim_semester, settings).gpa if sim_semester else None
    )

    overrides: dict[str, float] = {}
    include_all = {"value": False}
    head: dict = {}

    page_heading(
        "GradeFlow · Mô phỏng",
        "What-If Studio",
        "Kéo slider để xem CPA/GPA thay đổi tức thì. Điểm mục tiêu được giải ngược "
        "từ trọng số các đầu điểm còn lại.",
    )

    if not semesters:
        with card(pad=True) as empty:
            empty.style("text-align:center;padding:46px 24px")
            ui.html(
                '<div style="font-size:14px;color:#9AA3B2">Chưa có dữ liệu để mô phỏng.</div>',
                sanitize=False,
            )
            with ui.element("div").style("display:flex;justify-content:center;margin-top:16px"):
                button("Thêm môn học", lambda: ui.navigate.to("/subjects"), variant="primary", icon="add")
        return

    def all_subjects() -> list[Subject]:
        return [subject for semester in semesters for subject in semester.subjects]

    def visible_subjects() -> list[Subject]:
        subjects = all_subjects()
        if include_all["value"]:
            return subjects
        pending = [s for s in subjects if not s.is_fully_graded]
        return pending

    def defaults() -> dict[str, float]:
        values: dict[str, float] = {}
        for subject in visible_subjects():
            score = ge.weighted_average(subject)
            values[subject.id] = round(score, 1) if score is not None else 7.0
        return values

    def refresh_header() -> None:
        cpa = ge.compute_cpa(semesters, settings, overrides)
        sem_gpa = (
            ge.compute_semester_gpa(sim_semester, settings, overrides).gpa
            if sim_semester
            else None
        )
        metrics = head.get("metrics")
        if metrics is not None:
            metrics.set_content(
                _header_html(
                    cpa.cpa,
                    sem_gpa,
                    actual_cpa,
                    actual_sem_gpa,
                    sim_semester.name if sim_semester else "—",
                )
            )
        container = head.get("container")
        if container is not None:
            glow = cpa.cpa is not None and cpa.cpa >= ge.EXCELLENT
            border = "rgba(16,185,129,.55)" if glow else "rgba(255,255,255,.10)"
            shadow = (
                "0 0 0 1px rgba(16,185,129,.18), 0 18px 60px -24px rgba(16,185,129,.55), "
                "inset 0 1px 0 rgba(255,255,255,.08)"
                if glow
                else "inset 0 1px 0 rgba(255,255,255,.08), 0 24px 70px -34px rgba(0,0,0,.9)"
            )
            container.style(
                "position:sticky;top:0;z-index:20;margin-bottom:16px;padding:16px 18px;"
                "display:flex;align-items:center;gap:16px;flex-wrap:wrap;"
                f"border-color:{border};box-shadow:{shadow};"
                "background:linear-gradient(160deg,rgba(13,17,26,.9),rgba(8,10,16,.84));"
                "backdrop-filter:blur(24px);transition:border-color .3s ease,box-shadow .3s ease;"
            )

    overrides.update(defaults())

    with ui.element("div").classes("gf-card gf-sim-sticky") as header_container:
        head["container"] = header_container
        header_container.style("padding:16px 18px")
        metrics_element = ui.html("", sanitize=False).style("flex:1;min-width:0")
        head["metrics"] = metrics_element
        with ui.element("div").style("display:flex;gap:8px;flex-wrap:wrap"):
            def reset() -> None:
                overrides.clear()
                overrides.update(defaults())
                render_list()
                refresh_header()
                ui.notify("Đã đặt lại mô phỏng", type="info")

            button("Đặt lại mô phỏng", reset, variant="ghost", icon="restart_alt", small=True)

    # Toolbar
    with card(pad=False) as toolbar:
        toolbar.style(
            "display:flex;align-items:center;gap:12px;flex-wrap:wrap;padding:11px 14px;margin-bottom:14px"
        )
        ui.html(
            '<span class="material-icons" style="font-size:17px;color:#7DD3FC">tune</span>'
            '<span style="font-size:12.5px;color:#9AA3B2">Danh sách môn mô phỏng</span>',
            sanitize=False,
        )

        def toggle(event) -> None:
            include_all["value"] = bool(event.value)
            overrides.clear()
            overrides.update(defaults())
            render_list()
            refresh_header()

        ui.switch("Bao gồm cả môn đã có điểm", value=False, on_change=toggle).style("margin-left:auto")

    list_container = ui.element("div")

    def render_list() -> None:
        list_container.clear()
        subjects = visible_subjects()
        with list_container:
            if not subjects:
                with card(pad=True) as empty:
                    empty.style("text-align:center;padding:38px 20px")
                    ui.html(
                        '<div style="font-size:13px;color:#9AA3B2">Mọi môn đều đã có điểm. '
                        "Bật “Bao gồm cả môn đã có điểm” để mô phỏng cải thiện.</div>",
                        sanitize=False,
                    )
                return
            for subject in subjects:
                _subject_row(storage, settings, subject, overrides, refresh_header)

    render_list()
    refresh_header()

    ui.html(
        '<div style="text-align:center;font-size:10.5px;color:#405063;margin-top:18px">'
        "Điểm mô phỏng chỉ tồn tại trong phiên xem này · dữ liệu gốc không bị thay đổi</div>",
        sanitize=False,
    )


def register_simulator() -> None:
    @ui.page("/simulator", title="Mô phỏng · GradeFlow")
    def simulator_page() -> None:
        page_shell("simulator", "Mô phỏng", _render_simulator)


# =============================================================================
# Route /settings
# =============================================================================
def _confirm(title: str, message: str, on_confirm, *, danger: bool = True) -> None:
    dialog = ui.dialog()
    with dialog, ui.card().style("padding:22px;width:min(94vw,440px)"):
        tone = ROSE if danger else CYAN
        ui.html(
            f'<div style="display:flex;align-items:center;gap:10px">'
            f'<span class="material-icons" style="font-size:21px;color:{tone}">'
            f'{"warning_amber" if danger else "info"}</span>'
            f'<div class="gf-dialog-title">{esc(title)}</div></div>'
            f'<div class="gf-dialog-sub" style="margin-top:10px;line-height:1.6">{esc(message)}</div>',
            sanitize=False,
        )

        def run() -> None:
            dialog.close()
            on_confirm()

        with ui.element("div").style("display:flex;justify-content:flex-end;gap:8px;margin-top:20px"):
            button("Hủy", dialog.close, variant="quiet")
            button("Xác nhận", run, variant="danger" if danger else "primary")
    dialog.open()


def _render_settings() -> None:
    storage = Storage()
    settings = storage.get_settings()
    semesters = storage.list_semesters()
    total_subjects = sum(len(s.subjects) for s in semesters)
    total_credits = sum(sub.credits for sem in semesters for sub in sem.subjects)

    page_heading(
        "GradeFlow · Cấu hình",
        "Cài đặt",
        "Mục tiêu tốt nghiệp, thang quy đổi điểm và sao lưu dữ liệu — mọi thứ cục bộ trong SQLite.",
    )

    # Compact stats strip -------------------------------------------------- #
    with ui.element("div").classes("gf-grid gf-grid-3").style("margin-bottom:16px"):
        for label, value, unit, icon, tone in [
            ("Dữ liệu hiện tại", str(len(semesters)), "học kỳ", "folder_open", CYAN),
            ("Môn học", str(total_subjects), "môn", "menu_book", "#818CF8"),
            ("Tín chỉ đã đăng ký", str(total_credits), "tín chỉ", "school", EMERALD),
        ]:
            with card(pad=False, classes="gf-kpi"):
                ui.html(
                    f'<div class="gf-kpi-top"><div class="gf-kpi-label">{esc(label)}</div>'
                    f'<div class="gf-kpi-icon"><span class="material-icons" '
                    f'style="color:{tone}">{icon}</span></div></div>'
                    f'<div class="gf-kpi-value gf-num" style="font-size:27px">{value}'
                    f'<span class="unit">{esc(unit)}</span></div>',
                    sanitize=False,
                )

    with ui.element("div").classes("gf-grid gf-grid-2").style("align-items:start"):
        # Left column: goal + backup -------------------------------------- #
        with ui.element("div").style("display:flex;flex-direction:column;gap:16px;min-width:0"):
            with card(pad=True):
                ui.html(
                    '<div class="gf-eyebrow">Mục tiêu</div>'
                    '<div style="font-family:\'Be Vietnam Pro\',sans-serif;font-weight:800;'
                    'font-size:17px;letter-spacing:-.02em;color:#fff;margin-top:5px">'
                    "Tín chỉ tốt nghiệp</div>"
                    '<div style="font-size:12px;color:#8B96A7;margin-top:6px;line-height:1.6">'
                    "Tổng số tín chỉ cần tích lũy cho toàn khóa. Dùng để tính tiến độ "
                    "và số tín chỉ còn thiếu.</div>",
                    sanitize=False,
                )

                goal_input = ui.number(
                    value=settings.target_credits,
                    min=1,
                    max=1000,
                    step=1,
                    precision=0,
                    suffix="tín chỉ",
                ).props("dense outlined").classes("gf-input").style("width:100%;margin-top:14px")

                def save_goal() -> None:
                    value = int(goal_input.value or 0)
                    if value < 1:
                        ui.notify("Mục tiêu phải lớn hơn 0", type="warning")
                        return
                    settings.target_credits = value
                    storage.save_settings(settings)
                    ui.notify(f"Đã đặt mục tiêu {value} tín chỉ", type="positive")

                with ui.element("div").style("display:flex;justify-content:flex-end;margin-top:12px"):
                    button("Lưu mục tiêu", save_goal, variant="primary", icon="check", small=True)

            with card(pad=True):
                ui.html(
                    '<div class="gf-eyebrow">Sao lưu</div>'
                    '<div style="font-family:\'Be Vietnam Pro\',sans-serif;font-weight:800;'
                    'font-size:17px;letter-spacing:-.02em;color:#fff;margin-top:5px">'
                    "Backup dữ liệu</div>"
                    '<div style="font-size:12px;color:#8B96A7;margin-top:6px;line-height:1.6">'
                    "Export JSON để chuyển máy, Import để khôi phục. File được kiểm tra "
                    "bằng Pydantic trước khi ghi.</div>",
                    sanitize=False,
                )

                def export_json() -> None:
                    payload = storage.export_json().encode("utf-8")
                    filename = f"gradeflow-backup-{date.today().isoformat()}.json"
                    ui.download.content(payload, filename, "application/json")
                    ui.notify("Đã tạo file backup", type="positive")

                def handle_upload(event) -> None:
                    try:
                        raw = event.content.read()
                        if isinstance(raw, str):
                            raw = raw.encode("utf-8")
                        export = storage.import_json(raw)
                        ui.notify(
                            f"Đã nhập {len(export.semesters)} học kỳ, "
                            f"{len(export.all_subjects)} môn học",
                            type="positive",
                        )
                        ui.navigate.reload()
                    except (ValidationError, ValueError) as exc:
                        ui.notify(f"File không hợp lệ: {exc}", type="negative", multi_line=True)
                    except Exception as exc:  # noqa: BLE001 - surfaced to user
                        ui.notify(f"Không nhập được file: {exc}", type="negative")

                def restore_demo() -> None:
                    storage.load_demo()
                    ui.notify("Đã nạp lại dữ liệu mẫu", type="positive")
                    ui.navigate.reload()

                def clear_data() -> None:
                    storage.clear_all()
                    ui.notify("Đã xóa sạch dữ liệu điểm", type="positive")
                    ui.navigate.reload()

                with ui.element("div").style(
                    "display:flex;flex-direction:column;gap:9px;margin-top:15px"
                ):
                    button("Export JSON", export_json, variant="primary", icon="download")
                    with ui.element("div").style(
                        "border:1px dashed rgba(255,255,255,.13);border-radius:12px;padding:10px 12px"
                    ):
                        ui.html(
                            '<div style="font-size:11px;color:#8B96A7;margin-bottom:2px">'
                            "Import JSON (tối đa 5 MB)</div>",
                            sanitize=False,
                        )
                        ui.upload(
                            on_upload=handle_upload,
                            auto_upload=True,
                            max_file_size=5_000_000,
                            label="Chọn file backup",
                        ).props("accept=.json flat dense").classes("gf-input").style("width:100%")
                    with ui.element("div").style("display:flex;gap:9px;flex-wrap:wrap;margin-top:2px"):
                        button(
                            "Nạp dữ liệu mẫu",
                            lambda: _confirm(
                                "Nạp lại dữ liệu mẫu?",
                                "Dữ liệu điểm hiện tại sẽ bị thay thế bằng 3 học kỳ mẫu.",
                                restore_demo,
                                danger=False,
                            ),
                            variant="ghost",
                            icon="auto_awesome",
                            small=True,
                        )
                        button(
                            "Xóa sạch dữ liệu",
                            lambda: _confirm(
                                "Xóa sạch dữ liệu?",
                                "Toàn bộ học kỳ và điểm số sẽ bị xóa vĩnh viễn. "
                                "Thang điểm và mục tiêu tín chỉ vẫn được giữ.",
                                clear_data,
                            ),
                            variant="danger",
                            icon="delete_forever",
                            small=True,
                        )

        # Right column: editable grade scale ------------------------------ #
        rows_state: list[dict] = [
            {"letter": row.letter, "min": row.min_score, "point": row.grade_point}
            for row in settings.grade_scale
        ]
        scale_box = {"container": None}

        def render_rows() -> None:
            container = scale_box["container"]
            if container is None:
                return
            container.clear()
            with container:
                with ui.element("div").style(
                    "display:grid;grid-template-columns:64px 1fr 1fr;gap:8px;"
                    "padding:0 4px 8px;font-size:9.5px;letter-spacing:.13em;"
                    "text-transform:uppercase;color:#5E6776;font-weight:600"
                ):
                    ui.html("<span>Hạng</span>", sanitize=False)
                    ui.html("<span>Điểm tối thiểu</span>", sanitize=False)
                    ui.html("<span>Điểm 4.0</span>", sanitize=False)
                for item in rows_state:
                    with ui.element("div").style(
                        "display:grid;grid-template-columns:64px 1fr 1fr;gap:8px;"
                        "align-items:center;padding:5px 0;"
                        "border-top:1px solid rgba(255,255,255,.045)"
                    ):
                        ui.html(letter_badge(item["letter"]), sanitize=False)
                        ui.number(
                            value=item["min"],
                            min=0,
                            max=10,
                            step=0.1,
                            precision=1,
                            on_change=lambda e, it=item: it.__setitem__(
                                "min", round(float(e.value or 0), 1)
                            ),
                        ).props("dense outlined").classes("gf-input")
                        ui.number(
                            value=item["point"],
                            min=0,
                            max=4,
                            step=0.1,
                            precision=1,
                            on_change=lambda e, it=item: it.__setitem__(
                                "point", round(float(e.value or 0), 1)
                            ),
                        ).props("dense outlined").classes("gf-input")

        def save_scale() -> None:
            try:
                rules = [
                    GradeScaleRule(
                        letter=item["letter"],
                        min_score=float(item["min"]),
                        grade_point=float(item["point"]),
                    )
                    for item in rows_state
                ]
            except ValidationError as exc:
                ui.notify(f"Thang điểm không hợp lệ: {exc}", type="negative", multi_line=True)
                return
            mins = [rule.min_score for rule in rules]
            if any(mins[i] <= mins[i + 1] for i in range(len(mins) - 1)):
                ui.notify("Điểm tối thiểu phải giảm dần từ A+ xuống F", type="negative")
                return
            new_settings = AppSettings(
                target_credits=settings.target_credits,
                is_demo=settings.is_demo,
                passing_score=settings.passing_score,
                grade_scale=rules,
            )
            storage.save_settings(new_settings)
            ui.notify("Đã lưu thang quy đổi", type="positive")

        def restore_scale() -> None:
            rows_state[:] = [
                {"letter": row.letter, "min": row.min_score, "point": row.grade_point}
                for row in default_grade_scale()
            ]
            render_rows()
            new_settings = AppSettings(
                target_credits=settings.target_credits,
                is_demo=settings.is_demo,
                passing_score=settings.passing_score,
                grade_scale=default_grade_scale(),
            )
            storage.save_settings(new_settings)
            ui.notify("Đã khôi phục thang chuẩn ĐH Việt Nam", type="info")

        with card(pad=True):
            ui.html(
                '<div style="display:flex;align-items:flex-start;justify-content:space-between;'
                'gap:10px;flex-wrap:wrap">'
                '<div><div class="gf-eyebrow">Quy đổi</div>'
                '<div style="font-family:\'Be Vietnam Pro\',sans-serif;font-weight:800;'
                'font-size:17px;letter-spacing:-.02em;color:#fff;margin-top:5px">'
                "Thang điểm chữ ↔ 4.0</div>"
                '<div style="font-size:12px;color:#8B96A7;margin-top:6px;line-height:1.6">'
                "Tùy chỉnh theo trường của bạn. Ngưỡng phải giảm dần từ A+ đến F.</div></div>"
                '<span class="gf-badge cyan"><span class="dot"></span>Editable</span></div>',
                sanitize=False,
            )
            container = ui.element("div").style("margin-top:14px")
            scale_box["container"] = container
            render_rows()
            with ui.element("div").style(
                "display:flex;gap:8px;justify-content:flex-end;flex-wrap:wrap;"
                "margin-top:16px;padding-top:14px;border-top:1px solid rgba(255,255,255,.06)"
            ):
                button("Khôi phục thang chuẩn", restore_scale, variant="ghost", icon="restart_alt", small=True)
                button("Lưu thang điểm", save_scale, variant="primary", icon="check", small=True)

    # Footer note ---------------------------------------------------------- #
    with ui.element("div").style(
        "display:flex;align-items:center;justify-content:center;gap:8px;"
        "margin-top:22px;font-size:10.5px;color:#405063;flex-wrap:wrap"
    ):
        ui.html(
            '<span class="material-icons" style="font-size:14px">lock</span>'
            "<span>SQLite cục bộ · gradeflow.db · Dark Mode khóa cứng · Không đăng nhập</span>",
            sanitize=False,
        )


def register_settings() -> None:
    @ui.page("/settings", title="Cài đặt · GradeFlow")
    def settings_page() -> None:
        page_shell("settings", "Cài đặt", _render_settings)


# Alias used throughout the page modules (previously `from app.services import gpa_engine as ge`).
ge = sys.modules[__name__]


# =============================================================================
# Entry point
# =============================================================================
register_landing()
register_dashboard()
register_subjects()
register_simulator()
register_settings()

if __name__ in {"__main__", "__mp_main__"}:
    ui.run(
        host="0.0.0.0",
        port=int(os.environ.get("PORT", "8080")),
        title="GradeFlow · Quản lý điểm thông minh",
        favicon="🎓",
        dark=True,
        language="vi",
        reload=os.environ.get("GRADEFLOW_RELOAD", "0") == "1",
        show=False,
        uvicorn_logging_level="info",
    )