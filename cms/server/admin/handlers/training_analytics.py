#!/usr/bin/env python3

# Contest Management System - http://cms-dev.github.io/
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU Affero General Public License as
# published by the Free Software Foundation, either version 3 of the
# License, or (at your option) any later version.
#
# This program is distributed in the hope that it will be useful,
# but WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
# GNU Affero General Public License for more details.
#
# You should have received a copy of the GNU Affero General Public License
# along with this program.  If not, see <http://www.gnu.org/licenses/>.

"""Admin handlers for Training Program Analytics.

This module contains handlers for displaying attendance and combined ranking
analytics across archived training days.

"""

import json
import logging
import math
from dataclasses import dataclass
from datetime import datetime as dt, timedelta
from typing import Optional, Literal
from urllib.parse import urlencode

import tornado.web
from sqlalchemy.orm import selectinload

from cms.db import (
    TrainingProgram,
    Student,
    TrainingDay,
    ArchivedAttendance,
    ArchivedStudentRanking,
)
from cms.server.admin.handlers.utils import (
    get_all_student_tags,
    get_all_training_day_types,
    parse_tags,
)
from .base import BaseHandler, require_permission

logger = logging.getLogger(__name__)


@dataclass
class FilterContext:
    """Encapsulates all filter criteria and pre-fetched DB objects."""

    start_date: Optional[dt]
    end_date: Optional[dt]
    training_day_types: list[str]
    student_tags: list[str]
    student_tags_mode: Literal["current", "historical"]

    # Pre-fetched data
    archived_training_days: list[TrainingDay]
    # IDs of students who currently possess the tags (used in 'current' mode)
    current_tag_student_ids: set[int]

    def is_visible(
        self, student_id: int, historical_tags: list[str] | None = None
    ) -> bool:
        """Determine if a student/record is visible based on filter mode."""
        if not self.student_tags:
            return True

        if self.student_tags_mode == "current":
            return student_id in self.current_tag_student_ids

        if historical_tags is None:
            return False

        return all(tag in historical_tags for tag in self.student_tags)


def _sort_students(students: dict[int, Student]) -> list[Student]:
    """Sort students by username safely."""
    return sorted(
        students.values(),
        key=lambda s: s.participation.user.username if s.participation else "",
    )


def get_attendance_view_data(ctx: FilterContext):
    """Build data structures for the Attendance view."""
    attendance_data: dict[int, dict[int, ArchivedAttendance]] = {}
    all_students: dict[int, Student] = {}

    for td in ctx.archived_training_days:
        td_rank_tags: dict[int, list[str] | None] = {}
        if ctx.student_tags and ctx.student_tags_mode == "historical":
            for rank in td.archived_student_rankings:
                if rank.student.participation and rank.student.participation.hidden:
                    continue
                td_rank_tags[rank.student_id] = rank.student_tags

        for att in td.archived_attendances:
            if att.student.participation and att.student.participation.hidden:
                continue

            if ctx.student_tags:
                if not ctx.is_visible(att.student_id, td_rank_tags.get(att.student_id)):
                    continue

            if att.student_id not in attendance_data:
                attendance_data[att.student_id] = {}
                all_students[att.student_id] = att.student

            attendance_data[att.student_id][td.id] = att

    return {
        "attendance_data": attendance_data,
        "sorted_students": _sort_students(all_students),
    }


def get_ranking_view_data(ctx: FilterContext):
    """Build data structures for the Combined Ranking view."""
    ranking_data: dict[int, dict[int, ArchivedStudentRanking]] = {}
    all_students: dict[int, Student] = {}
    training_day_tasks: dict[int, list[dict]] = {}
    filtered_training_days: list[TrainingDay] = []
    active_students_per_td: dict[int, set[int]] = {}

    for td in ctx.archived_training_days:
        active_in_td = set()
        visible_tasks_by_id = {}

        for rank in td.archived_student_rankings:
            if rank.student.participation and rank.student.participation.hidden:
                continue

            if not ctx.is_visible(rank.student_id, rank.student_tags):
                continue

            active_in_td.add(rank.student_id)

            if rank.student_id not in ranking_data:
                ranking_data[rank.student_id] = {}
                all_students[rank.student_id] = rank.student
            ranking_data[rank.student_id][td.id] = rank

            # Collect Task Metadata
            if rank.task_scores:
                archived_tasks = td.archived_tasks_data or {}
                for task_id_str in rank.task_scores.keys():
                    if task_id_str not in archived_tasks:
                        logger.warning(
                            "Missing archived task data: training_day_id=%s, task_id_str=%s, student_id=%s",
                            td.id,
                            task_id_str,
                            rank.student_id,
                        )
                        continue

                    task_id = int(task_id_str)
                    if task_id not in visible_tasks_by_id:
                        t_info = archived_tasks[task_id_str]
                        visible_tasks_by_id[task_id] = {
                            "id": task_id,
                            "name": t_info.get("short_name", ""),
                            "title": t_info.get("name", ""),
                            "training_day_num": t_info.get("training_day_num", 0),
                        }

        if active_in_td:
            active_students_per_td[td.id] = active_in_td
            filtered_training_days.append(td)
            training_day_tasks[td.id] = sorted(
                visible_tasks_by_id.values(),
                key=lambda t: (t.get("training_day_num", 0), t["id"]),
            )

    return {
        "ranking_data": ranking_data,
        "training_day_tasks": training_day_tasks,
        "filtered_training_days": filtered_training_days,
        "active_students_per_td": active_students_per_td,
        "sorted_students": _sort_students(all_students),
    }


def get_history_json_data(ctx: FilterContext) -> list[list]:
    """Build the JSON structure for the ranking history graph."""
    result = []
    for td in ctx.archived_training_days:
        for rank in td.archived_student_rankings:
            if ctx.is_visible(rank.student_id, rank.student_tags):
                if rank.history:
                    for entry in rank.history:
                        # [user_id, task_id, time, score]
                        result.append(
                            [str(entry[0]), str(entry[1]), int(entry[2]), entry[3]]
                        )
    return result


def get_student_detail_data(
    ctx: FilterContext, training_program: TrainingProgram, student: Student
):
    """Build data for the detailed student view (graphs and tables)."""

    # 1. Build User List (Left sidebar)
    # This logic is slightly complex: in historical mode, we show students
    # if they were active in ANY of the filtered training days.
    active_students_any_day = set()
    if ctx.student_tags_mode == "historical":
        for td in ctx.archived_training_days:
            for rank in td.archived_student_rankings:
                if ctx.is_visible(rank.student_id, rank.student_tags):
                    active_students_any_day.add(rank.student_id)

    users_data = {}
    for s in training_program.students:
        if not s.participation or s.participation.hidden or s.is_coach:
            continue

        if ctx.student_tags:
            if ctx.student_tags_mode == "current":
                if s.id not in ctx.current_tag_student_ids:
                    continue
            elif s.id not in active_students_any_day:
                continue

        users_data[str(s.participation.user_id)] = {
            "f_name": s.participation.user.first_name or "",
            "l_name": s.participation.user.last_name or "",
        }

    # 2. Build Contest/Task Graph Data
    # Pre-fetch this student's specific rankings to avoid O(N^2) lookups
    student_rankings_map = {
        r.training_day_id: r
        for td in ctx.archived_training_days
        for r in td.archived_student_rankings
        if r.student_id == student.id
    }

    graph_data = _build_contest_graph_data(ctx, student_rankings_map)

    return {
        "users_data": users_data,
        "user_count": len(users_data),
        "contests_data": graph_data["contests"],
        "tasks_data": graph_data["tasks"],
        "submissions_data": graph_data["submissions"],
        "total_max_score": graph_data["total_max"],
        "contest_list": graph_data["contest_list"],
    }


def _build_contest_graph_data(
    ctx: FilterContext, student_rankings_map: dict[int, ArchivedStudentRanking]
) -> dict:
    """Helper to construct the complex contest/task dictionaries for frontend graphs."""
    contests_data = {}
    tasks_data = {}
    submissions_data = {}
    contest_list = []
    total_max_score = 0.0

    for td in ctx.archived_training_days:
        contest_key = f"td_{td.id}"
        visible_task_ids = set()

        # Find all tasks active for *any* visible student in this TD
        for rank in td.archived_student_rankings:
            if ctx.is_visible(rank.student_id, rank.student_tags):
                if rank.task_scores:
                    visible_task_ids.update(int(k) for k in rank.task_scores.keys())

        if not visible_task_ids:
            continue

        archived_tasks = td.archived_tasks_data or {}

        # Sort tasks by training_day_num
        def _get_sort_key(t_id, archived_tasks=archived_tasks):
            return (archived_tasks.get(str(t_id), {}).get("training_day_num", 0), t_id)

        sorted_ids = sorted(visible_task_ids, key=_get_sort_key)

        contest_tasks = []
        contest_max = 0.0

        for t_id in sorted_ids:
            t_key = str(t_id)
            if t_key not in archived_tasks:
                continue

            t_info = archived_tasks[t_key]
            tasks_data[t_key] = {
                **t_info,
                "key": t_key,
                "contest": contest_key,
            }
            contest_tasks.append(tasks_data[t_key])
            contest_max += t_info.get("max_score", 0)

            # Get student specific submissions
            rank = student_rankings_map.get(td.id)
            if rank and rank.submissions:
                submissions_data[t_key] = rank.submissions.get(t_key, [])

        duration = int(td.duration.total_seconds()) if td.duration else 18000
        td_name = td.description or td.name or "Training Day"
        if td.start_time:
            td_name += f" ({td.start_time.strftime('%Y-%m-%d')})"

        c_data = {
            "key": contest_key,
            "name": td_name,
            "begin": 0,
            "end": duration,
            "max_score": contest_max,
            "score_precision": 2,
            "tasks": contest_tasks,
        }
        contests_data[contest_key] = c_data
        contest_list.append(c_data)
        total_max_score += contest_max

    return {
        "contests": contests_data,
        "tasks": tasks_data,
        "submissions": submissions_data,
        "contest_list": contest_list,
        "total_max": total_max_score,
    }


SCORE_EPS = 1e-9


def _median(values: list[float]) -> float:
    """Compute the median of a non-empty list of floats."""
    s = sorted(values)
    n = len(s)
    mid = n // 2
    if n % 2 == 1:
        return s[mid]
    return (s[mid - 1] + s[mid]) / 2.0


def _compute_score_stats(
    student_score: float,
    peer_scores: list[float],
    student_in_cohort: bool = True,
    benchmark_scores: list[float] | None = None,
) -> dict | None:
    """Compute relative placement and distribution stats for a score against peers.

    Placement metrics (rank, >= score, top %) always use ``peer_scores``.
    Distribution/benchmark metrics (mean, median, min/cutoff, max, std_dev,
    diff_from_median, z_score) use ``benchmark_scores`` when provided and
    non-empty, falling back to ``peer_scores``.

    Returns None when peer_scores is empty.
    """
    if not peer_scores:
        return None

    cohort_size = len(peer_scores)
    strictly_higher = sum(1 for s in peer_scores if s > student_score + SCORE_EPS)
    higher_or_equal = sum(1 for s in peer_scores if s >= student_score - SCORE_EPS)
    rank = strictly_higher + 1
    tied_count = higher_or_equal - strictly_higher

    denom = cohort_size if student_in_cohort else cohort_size + 1
    top_pct = min(100.0, (rank / denom) * 100.0)
    if denom <= 1:
        bar_pct = 100.0
    else:
        bar_pct = max(5.0, ((denom - rank) / (denom - 1)) * 100.0)

    using_benchmark = bool(benchmark_scores)
    bench = benchmark_scores if using_benchmark else peer_scores
    bench_size = len(bench)
    mean_val = sum(bench) / bench_size
    median_val = _median(bench)
    max_val = max(bench)
    min_val = min(bench)
    variance = sum((s - mean_val) ** 2 for s in bench) / bench_size
    std_dev = math.sqrt(variance)
    z_score = (student_score - mean_val) / std_dev if std_dev > SCORE_EPS else None

    return {
        "rank": rank,
        "rank_denom": denom,
        "cohort_size": cohort_size,
        "benchmark_size": bench_size,
        "using_benchmark": using_benchmark,
        "student_in_cohort": student_in_cohort,
        "strictly_higher": strictly_higher,
        "higher_or_equal": higher_or_equal,
        "higher_or_equal_pct": (higher_or_equal / cohort_size) * 100.0,
        "tied_count": tied_count,
        "top_pct": top_pct,
        "bar_pct": bar_pct,
        "mean": mean_val,
        "median": median_val,
        "max": max_val,
        "min": min_val,
        "std_dev": std_dev,
        "diff_from_median": student_score - median_val,
        "diff_from_mean": student_score - mean_val,
        "diff_from_cutoff": student_score - min_val,
        "z_score": z_score,
    }


def _is_peer_eligible(
    rank: ArchivedStudentRanking,
    participated_ids: set[int],
    peer_tags: list[str],
    peer_tags_mode: str,
    current_peer_ids: set[int],
) -> bool:
    """Return True if a ranking entry belongs to the active comparison cohort."""
    if rank.student_id not in participated_ids:
        return False
    peer = rank.student
    if peer is None or peer.is_coach:
        return False
    if peer.participation and peer.participation.hidden:
        return False
    if not peer_tags:
        return True
    if peer_tags_mode == "current":
        return rank.student_id in current_peer_ids
    historical = rank.student_tags or []
    return all(tag in historical for tag in peer_tags)


def _sum_task_scores(task_scores: dict | None) -> float:
    """Sum all non-None scores in a task_scores dict."""
    if not task_scores:
        return 0.0
    return sum(float(v) for v in task_scores.values() if v is not None)


def _select_top_x_peers(
    peer_rankings: list[ArchivedStudentRanking],
    peer_top_x: int | None,
) -> list[ArchivedStudentRanking]:
    """Return the top X peers by day total score, including ties at rank X."""
    if peer_top_x is None or peer_top_x <= 0:
        return peer_rankings
    scored = [
        (_sum_task_scores(r.task_scores), r)
        for r in peer_rankings
        if r.task_scores
    ]
    if len(scored) <= peer_top_x:
        return [r for _, r in scored]
    scored.sort(key=lambda item: item[0], reverse=True)
    cutoff = scored[peer_top_x - 1][0]
    return [r for score, r in scored if score >= cutoff - SCORE_EPS]


def _build_student_day_row(
    td: TrainingDay,
    student: Student,
    student_att: ArchivedAttendance | None,
    student_rank: ArchivedStudentRanking | None,
    peer_rankings: list[ArchivedStudentRanking],
    histogram_data: dict,
    peer_top_x: int | None = None,
) -> dict:
    """Build one per-training-day row for the single-student overview."""
    participated = (
        (student_att is not None and student_att.status == "participated")
        or (student_att is None and student_rank is not None)
    )
    archived_tasks = td.archived_tasks_data or {}
    td_name = td.description or td.name or "Session"

    peer_ids = {r.student_id for r in peer_rankings}
    student_in_cohort = student.id in peer_ids
    benchmark_rankings = _select_top_x_peers(peer_rankings, peer_top_x)

    # Record peer metadata for histogram modal tag filtering
    td_hist_tags: dict[int, list[str]] = {}
    td_tags_set: set[str] = set()
    for r in peer_rankings:
        r_tags = list(r.student_tags or [])
        td_hist_tags[r.student_id] = r_tags
        td_tags_set.update(r_tags)
        if r.student_id not in histogram_data["student_data"]:
            u = r.student.participation.user if r.student and r.student.participation else None
            histogram_data["student_data"][r.student_id] = {
                "tags": list(r.student.student_tags or []) if r.student else [],
                "name": f"{u.first_name} {u.last_name}".strip() if u else "(Unknown)",
            }
    histogram_data["historical_student_tags"][td.id] = td_hist_tags
    histogram_data["tags_per_training_day"][td.id] = sorted(td_tags_set)

    # Per-task breakdown for tasks visible to this student
    tasks_list = []
    student_max_score = 0.0
    student_total_score: float | None = None

    if student_rank and student_rank.task_scores:
        student_task_keys = [
            k for k in student_rank.task_scores.keys() if k in archived_tasks
        ]
        student_task_keys.sort(
            key=lambda k: (archived_tasks[k].get("training_day_num", 0), int(k))
        )
        total_acc = 0.0
        has_any_score = False

        for t_key in student_task_keys:
            t_info = archived_tasks[t_key]
            t_id = int(t_key)
            t_max = float(t_info.get("max_score", 100) or 100)
            student_max_score += t_max
            raw_score = student_rank.task_scores.get(t_key)
            s_score = float(raw_score) if raw_score is not None else None
            if s_score is not None:
                total_acc += s_score
                has_any_score = True

            peer_task_scores: list[float] = []
            task_hist_entries: list[dict] = []
            for r in peer_rankings:
                if r.task_scores and t_key in r.task_scores and r.task_scores[t_key] is not None:
                    val = float(r.task_scores[t_key])
                    peer_task_scores.append(val)
                    task_hist_entries.append({"studentId": r.student_id, "score": val})

            benchmark_task_scores: list[float] | None = None
            if peer_top_x is not None:
                benchmark_task_scores = [
                    float(r.task_scores[t_key])
                    for r in benchmark_rankings
                    if r.task_scores and t_key in r.task_scores and r.task_scores[t_key] is not None
                ]

            task_stats = (
                _compute_score_stats(
                    s_score,
                    peer_task_scores,
                    student_in_cohort,
                    benchmark_scores=benchmark_task_scores,
                )
                if participated and s_score is not None
                else None
            )
            score_pct = (s_score / t_max * 100.0) if (s_score is not None and t_max > 0) else 0.0

            hist_key = f"{td.id}_{t_id}"
            histogram_data["task_scores"][hist_key] = {
                "scores": task_hist_entries,
                "max_score": t_max,
                "title": f"{td_name} — {t_info.get('short_name') or t_info.get('name') or t_key}",
                "td_id": td.id,
            }

            tasks_list.append(
                {
                    "id": t_id,
                    "short_name": t_info.get("short_name") or t_info.get("name") or t_key,
                    "name": t_info.get("name") or t_info.get("short_name") or t_key,
                    "score": s_score,
                    "max_score": t_max,
                    "score_pct": score_pct,
                    "stats": task_stats,
                    "hist_key": hist_key,
                }
            )

        if has_any_score:
            student_total_score = total_acc

    # Day total stats against peers
    peer_totals: list[float] = []
    day_hist_entries: list[dict] = []
    max_peer_possible = 0.0
    for r in peer_rankings:
        if r.task_scores:
            val = _sum_task_scores(r.task_scores)
            peer_totals.append(val)
            day_hist_entries.append({"studentId": r.student_id, "score": val})
            peer_possible = sum(
                float(archived_tasks[k].get("max_score", 100) or 100)
                for k in r.task_scores.keys()
                if k in archived_tasks
            )
            if peer_possible > max_peer_possible:
                max_peer_possible = peer_possible

    day_max_for_hist = max(student_max_score, max_peer_possible) or sum(
        float(info.get("max_score", 100) or 100) for info in archived_tasks.values()
    )
    histogram_data["day_scores"][td.id] = {
        "scores": day_hist_entries,
        "max_score": day_max_for_hist,
        "title": td_name,
    }

    benchmark_totals = (
        [_sum_task_scores(r.task_scores) for r in benchmark_rankings if r.task_scores]
        if peer_top_x is not None
        else peer_totals
    )

    total_stats = (
        _compute_score_stats(
            student_total_score,
            peer_totals,
            student_in_cohort,
            benchmark_scores=benchmark_totals,
        )
        if participated and student_total_score is not None
        else None
    )
    cohort_summary = None
    if benchmark_totals:
        cohort_summary = {
            "cohort_size": len(benchmark_totals),
            "mean": sum(benchmark_totals) / len(benchmark_totals),
            "median": _median(benchmark_totals),
            "min": min(benchmark_totals),
            "max": max(benchmark_totals),
        }

    total_score_pct = (
        (student_total_score / student_max_score * 100.0)
        if (student_total_score is not None and student_max_score > 0)
        else 0.0
    )

    return {
        "td": td,
        "td_id": td.id,
        "td_name": td_name,
        "start_time": td.start_time,
        "training_day_types": list(td.training_day_types or []),
        "attendance": student_att,
        "participated": participated,
        "student_tags_at_day": list(student_rank.student_tags or []) if student_rank else [],
        "total_score": student_total_score,
        "max_score": student_max_score,
        "total_score_pct": total_score_pct,
        "total_stats": total_stats,
        "cohort_summary": cohort_summary,
        "tasks": tasks_list,
    }


def _build_student_overview_summary(rows: list[dict]) -> dict:
    """Aggregate KPI summary metrics across all per-training-day rows."""
    total_days = len(rows)
    participated_days = 0
    on_time_days = 0
    delayed_days = 0
    missed_days = 0
    justified_days = 0
    unjustified_missed_days = 0
    home_days = 0
    class_days = 0
    both_days = 0
    bad_day_count = 0
    recorded_count = 0

    for row in rows:
        att = row["attendance"]
        if att is not None:
            if att.status == "missed":
                missed_days += 1
                if att.justified:
                    justified_days += 1
                else:
                    unjustified_missed_days += 1
            else:
                participated_days += 1
                if att.delay_time:
                    delayed_days += 1
                else:
                    on_time_days += 1
                if att.location == "home":
                    home_days += 1
                elif att.location == "class":
                    class_days += 1
                elif att.location == "both":
                    both_days += 1
                if att.declared_bad_day:
                    bad_day_count += 1
                if att.recorded:
                    recorded_count += 1
        elif row["participated"]:
            participated_days += 1
            on_time_days += 1

    scored_rows = [
        r for r in rows if r["participated"] and r["total_score"] is not None
    ]
    ranked_rows = [r for r in scored_rows if r["total_stats"] is not None]
    scored_days = len(scored_rows)
    ranked_days = len(ranked_rows)

    summary = {
        "total_days": total_days,
        "participated_days": participated_days,
        "attendance_pct": (participated_days / total_days * 100.0) if total_days > 0 else None,
        "on_time_days": on_time_days,
        "delayed_days": delayed_days,
        "missed_days": missed_days,
        "justified_days": justified_days,
        "unjustified_missed_days": unjustified_missed_days,
        "home_days": home_days,
        "class_days": class_days,
        "both_days": both_days,
        "bad_day_count": bad_day_count,
        "recorded_count": recorded_count,
        "scored_days": scored_days,
        "avg_rank": None,
        "median_rank": None,
        "avg_cohort_size": None,
        "avg_top_pct": None,
        "best_rank": None,
        "best_rank_cohort": None,
        "best_rank_day": None,
        "avg_score": None,
        "avg_max_score": None,
        "avg_score_pct": None,
        "avg_diff_from_median": None,
        "avg_z_score": None,
        "recent_avg_top_pct": None,
    }

    if scored_days > 0:
        total_earned = sum(r["total_score"] for r in scored_rows)
        total_possible = sum(r["max_score"] for r in scored_rows)
        summary["avg_score"] = total_earned / scored_days
        summary["avg_max_score"] = total_possible / scored_days
        summary["avg_score_pct"] = (
            (total_earned / total_possible * 100.0) if total_possible > 0 else None
        )

    if ranked_days > 0:
        ranks = [float(r["total_stats"]["rank"]) for r in ranked_rows]
        summary["avg_rank"] = sum(ranks) / ranked_days
        summary["median_rank"] = _median(ranks)
        summary["avg_cohort_size"] = (
            sum(r["total_stats"]["rank_denom"] for r in ranked_rows) / ranked_days
        )
        summary["avg_top_pct"] = (
            sum(r["total_stats"]["top_pct"] for r in ranked_rows) / ranked_days
        )
        best_row = min(
            ranked_rows,
            key=lambda r: (r["total_stats"]["rank"], -r["total_stats"]["rank_denom"]),
        )
        summary["best_rank"] = best_row["total_stats"]["rank"]
        summary["best_rank_cohort"] = best_row["total_stats"]["rank_denom"]
        summary["best_rank_day"] = best_row["td_name"]

        summary["avg_diff_from_median"] = (
            sum(r["total_stats"]["diff_from_median"] for r in ranked_rows) / ranked_days
        )
        z_scores = [
            r["total_stats"]["z_score"]
            for r in ranked_rows
            if r["total_stats"]["z_score"] is not None
        ]
        summary["avg_z_score"] = (
            (sum(z_scores) / len(z_scores)) if z_scores else None
        )
        if ranked_days >= 3:
            recent = ranked_rows[-3:]
            summary["recent_avg_top_pct"] = (
                sum(r["total_stats"]["top_pct"] for r in recent) / len(recent)
            )

    return summary


def get_student_training_overview(
    sql_session,
    training_program: TrainingProgram,
    student: Student,
    start_date: Optional[dt] = None,
    end_date: Optional[dt] = None,
    training_day_types: Optional[list[str]] = None,
    peer_tags: Optional[list[str]] = None,
    peer_tags_mode: Literal["current", "historical"] = "current",
    peer_top_x: Optional[int] = None,
) -> dict:
    """Build combined attendance, score, and relative placement data for one student.

    Returns rows (chronologically ordered archived training days where the student
    has an attendance or ranking record), summary KPIs, and histogram modal data.
    """
    td_types = training_day_types or []
    p_tags = peer_tags or []
    mode = peer_tags_mode if peer_tags_mode in ("current", "historical") else "current"
    top_x = peer_top_x if (peer_top_x is not None and peer_top_x > 0) else None

    base_query = (
        sql_session.query(TrainingDay)
        .filter(TrainingDay.training_program_id == training_program.id)
        .filter(TrainingDay.contest_id.is_(None))
    )
    has_any_archived_days = base_query.first() is not None

    query = base_query.options(
        selectinload(TrainingDay.archived_attendances),
        selectinload(TrainingDay.archived_student_rankings),
    )
    if start_date:
        query = query.filter(TrainingDay.start_time >= start_date)
    if end_date:
        query = query.filter(TrainingDay.start_time < end_date + timedelta(days=1))
    if td_types:
        query = query.filter(TrainingDay.training_day_types.contains(td_types))

    archived_days = query.order_by(TrainingDay.start_time).all()

    current_peer_ids: set[int] = set()
    if p_tags and mode == "current":
        sq = (
            sql_session.query(Student.id)
            .filter(Student.training_program_id == training_program.id)
            .filter(Student.student_tags.contains(p_tags))
        )
        current_peer_ids = {row[0] for row in sq.all()}

    histogram_data = {
        "student_data": {},
        "historical_student_tags": {},
        "tags_per_training_day": {},
        "day_scores": {},
        "task_scores": {},
    }

    rows = []
    for td in archived_days:
        student_att = next(
            (a for a in td.archived_attendances if a.student_id == student.id), None
        )
        student_rank = next(
            (r for r in td.archived_student_rankings if r.student_id == student.id), None
        )
        if student_att is None and student_rank is None:
            continue

        participated_ids = {
            a.student_id
            for a in td.archived_attendances
            if a.status == "participated"
        }
        peer_rankings = [
            r
            for r in td.archived_student_rankings
            if _is_peer_eligible(r, participated_ids, p_tags, mode, current_peer_ids)
        ]

        rows.append(
            _build_student_day_row(
                td,
                student,
                student_att,
                student_rank,
                peer_rankings,
                histogram_data,
                peer_top_x=top_x,
            )
        )

    return {
        "has_any_archived_days": has_any_archived_days,
        "peer_top_x": top_x,
        "rows": rows,
        "summary": _build_student_overview_summary(rows),
        "histogram_data": histogram_data,
    }


class TrainingProgramFilterMixin:
    """Mixin for parsing analytics filters and context."""

    def get_filter_context(self, training_program: TrainingProgram) -> FilterContext:
        """Parse request args and build the FilterContext."""

        start_date, end_date = None, None
        if s_str := self.get_argument("start_date", None):
            try:
                start_date = dt.fromisoformat(s_str)
            except ValueError:
                pass
        if e_str := self.get_argument("end_date", None):
            try:
                end_date = dt.fromisoformat(e_str)
            except ValueError:
                pass

        types_str = self.get_argument("training_day_types", "")
        td_types = parse_tags(types_str) if types_str else []

        tags_str = self.get_argument("student_tags", "")
        s_tags = parse_tags(tags_str) if tags_str else []

        mode = self.get_argument("student_tags_mode", "current")
        if mode not in ("current", "historical"):
            mode = "current"

        query = (
            self.sql_session.query(TrainingDay)
            .filter(TrainingDay.training_program_id == training_program.id)
            .filter(TrainingDay.contest_id.is_(None))
        )
        if start_date:
            query = query.filter(TrainingDay.start_time >= start_date)
        if end_date:
            query = query.filter(TrainingDay.start_time < end_date + timedelta(days=1))
        if td_types:
            query = query.filter(TrainingDay.training_day_types.contains(td_types))

        archived_days = query.order_by(TrainingDay.start_time).all()

        current_tag_ids = set()
        if s_tags:
            sq = (
                self.sql_session.query(Student.id)
                .filter(Student.training_program_id == training_program.id)
                .filter(Student.student_tags.contains(s_tags))
            )
            current_tag_ids = {row[0] for row in sq.all()}

        return FilterContext(
            start_date=start_date,
            end_date=end_date,
            training_day_types=td_types,
            student_tags=s_tags,
            student_tags_mode=mode,
            archived_training_days=archived_days,
            current_tag_student_ids=current_tag_ids,
        )

    def set_common_params(
        self,
        training_program: TrainingProgram,
        ctx: FilterContext,
        include_historical_tags: bool = False,
        training_days_override: list[TrainingDay] | None = None,
    ):
        """Set standard render parameters from context."""
        self.render_params_for_training_program(training_program)

        # Mirror context to template
        self.r_params.update(
            {
                "start_date": ctx.start_date,
                "end_date": ctx.end_date,
                "training_day_types": ctx.training_day_types,
                "student_tags": ctx.student_tags,
                "student_tags_mode": ctx.student_tags_mode,
                "archived_training_days": training_days_override
                or ctx.archived_training_days,
                # Helper lists for dropdowns
                "all_training_day_types": get_all_training_day_types(training_program),
                "all_student_tags": get_all_student_tags(
                    self.sql_session,
                    training_program,
                    include_historical=include_historical_tags,
                ),
            }
        )


class TrainingProgramAttendanceHandler(TrainingProgramFilterMixin, BaseHandler):
    """Display attendance data for all archived training days."""

    @require_permission(BaseHandler.AUTHENTICATED)
    def get(self, training_program_id: str):
        tp = self.safe_get_item(TrainingProgram, training_program_id)
        ctx = self.get_filter_context(tp)

        view_data = get_attendance_view_data(ctx)

        self.set_common_params(tp, ctx, include_historical_tags=False)
        self.r_params.update(view_data)

        # Pending delays logic (Notification check)
        # Note: This relies on training_day_notifications set by base/decorators
        pending_list = []
        td_notif = self.r_params.get("training_day_notifications", {})
        for td in tp.training_days:
            if (
                td.contest
                and td_notif.get(td.id, {}).get("pending_delay_requests", 0) > 0
            ):
                pending_list.append(
                    {
                        "contest_id": td.contest_id,
                        "name": td.contest.name,
                        "pending_count": td_notif[td.id]["pending_delay_requests"],
                    }
                )
        self.r_params["training_days_with_pending_delays"] = pending_list

        self.render("training_program_attendance.html", **self.r_params)


class TrainingProgramCombinedRankingHandler(TrainingProgramFilterMixin, BaseHandler):
    """Display combined ranking data for all archived training days."""

    @require_permission(BaseHandler.AUTHENTICATED)
    def get(self, training_program_id: str):
        tp = self.safe_get_item(TrainingProgram, training_program_id)
        ctx = self.get_filter_context(tp)

        # We need ranking data AND basic attendance data (for student list cross-ref)
        ranking_view = get_ranking_view_data(ctx)
        attendance_view = get_attendance_view_data(ctx)

        self.set_common_params(
            tp,
            ctx,
            include_historical_tags=True,
            training_days_override=ranking_view["filtered_training_days"],
        )
        self.r_params.update(ranking_view)
        # Merge attendance data (overwrite sorted_students with the one from ranking if desired,
        # but usually they should be similar. Ranking view prioritizes ranking students).
        self.r_params["attendance_data"] = attendance_view["attendance_data"]

        self.render("training_program_combined_ranking.html", **self.r_params)


class TrainingProgramCombinedRankingHistoryHandler(
    TrainingProgramFilterMixin, BaseHandler
):
    """Return score history data for combined ranking graph (JSON)."""

    @require_permission(BaseHandler.AUTHENTICATED)
    def get(self, training_program_id: str):
        tp = self.safe_get_item(TrainingProgram, training_program_id)
        ctx = self.get_filter_context(tp)

        data = get_history_json_data(ctx)

        self.set_header("Content-Type", "application/json")
        self.write(json.dumps(data))


class TrainingProgramCombinedRankingDetailHandler(
    TrainingProgramFilterMixin, BaseHandler
):
    """Show detailed score/rank progress for a student."""

    @require_permission(BaseHandler.AUTHENTICATED)
    def get(self, training_program_id: str, student_id: str):
        tp = self.safe_get_item(TrainingProgram, training_program_id)
        student = self.safe_get_item(Student, student_id)

        if student.training_program_id != tp.id or (
            student.participation and student.participation.hidden
        ):
            raise tornado.web.HTTPError(404)

        ctx = self.get_filter_context(tp)
        detail_data = get_student_detail_data(ctx, tp, student)

        # Build History URL
        history_url = self.url("training_program", tp.id, "combined_ranking", "history")
        params = {}
        if ctx.start_date:
            params["start_date"] = ctx.start_date.isoformat()
        if ctx.end_date:
            params["end_date"] = ctx.end_date.isoformat()
        if ctx.training_day_types:
            params["training_day_types"] = ",".join(ctx.training_day_types)
        if ctx.student_tags:
            params["student_tags"] = ",".join(ctx.student_tags)
            params["student_tags_mode"] = ctx.student_tags_mode
        if params:
            history_url += "?" + urlencode(params)

        self.set_common_params(tp, ctx, include_historical_tags=True)
        self.r_params.update(detail_data)
        self.r_params["student"] = student
        self.r_params["user_id"] = (
            str(student.participation.user_id) if student.participation else "0"
        )
        self.r_params["history_url"] = history_url

        self.render("training_program_combined_ranking_detail.html", **self.r_params)


def _apply_attendance_fields(att: ArchivedAttendance, data: dict) -> None:
    """Validate and apply attendance field updates.

    Raises ValueError if validation fails.
    """
    if "justified" in data:
        justified = bool(data["justified"])
        if justified and att.status != "missed":
            raise ValueError("Only missed attendances can be justified")
        att.justified = justified

    if "declared_bad_day" in data:
        declared_bad_day = bool(data["declared_bad_day"])
        if declared_bad_day and att.status == "missed":
            raise ValueError(
                "Only non-missed attendances can be marked as bad day"
            )
        att.declared_bad_day = declared_bad_day

    if "comment" in data:
        comment = data["comment"]
        att.comment = str(comment).strip() if comment else None

    if "recorded" in data:
        recorded = bool(data["recorded"])
        if recorded and att.status == "missed":
            raise ValueError("Only non-missed attendances can be recorded")
        att.recorded = recorded


class UpdateAttendanceHandler(BaseHandler):
    """Update attendance record (justified status, comment, and recorded)."""

    @require_permission(BaseHandler.PERMISSION_ALL)
    def post(self, training_program_id: str, attendance_id: str):
        tp = self.safe_get_item(TrainingProgram, training_program_id)
        att = self.safe_get_item(ArchivedAttendance, attendance_id)

        if att.training_day.training_program_id != tp.id:
            self.write_error_json(403, "Attendance not in this program")
            return

        try:
            data = json.loads(self.request.body)
        except json.JSONDecodeError:
            self.write_error_json(400, "Invalid JSON")
            return

        try:
            _apply_attendance_fields(att, data)
        except ValueError as e:
            self.write_error_json(400, str(e))
            return

        if self.try_commit():
            self.write(
                {
                    "success": True,
                    "justified": att.justified,
                    "declared_bad_day": att.declared_bad_day,
                    "comment": att.comment,
                    "recorded": att.recorded,
                }
            )

    def write_error_json(self, status_code: int, message: str):
        self.set_status(status_code)
        self.write({"success": False, "error": message})
