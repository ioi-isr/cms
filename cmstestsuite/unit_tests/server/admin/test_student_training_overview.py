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

"""Tests for the single-student attendance and performance overview."""

import unittest
from datetime import datetime, timedelta
from pathlib import Path

from jinja2 import Environment, FileSystemLoader, StrictUndefined

from cms.db import (
    ArchivedAttendance,
    ArchivedStudentRanking,
    Student,
    TrainingDay,
    TrainingProgram,
)
from cms.server.admin.handlers.training_analytics import (
    _compute_score_stats,
    get_student_training_overview,
)
from cmstestsuite.unit_tests.databasemixin import DatabaseMixin


class TestComputeScoreStats(unittest.TestCase):
    """Unit tests for _compute_score_stats."""

    def test_empty_peers_returns_none(self):
        self.assertIsNone(_compute_score_stats(50.0, []))

    def test_competition_rank_and_ties(self):
        # Scores: 100, 80, 80, 50 -> student scored 80
        stats = _compute_score_stats(80.0, [100.0, 80.0, 80.0, 50.0], True)
        self.assertIsNotNone(stats)
        self.assertEqual(stats["rank"], 2)
        self.assertEqual(stats["cohort_size"], 4)
        self.assertEqual(stats["strictly_higher"], 1)
        self.assertEqual(stats["higher_or_equal"], 3)
        self.assertAlmostEqual(stats["higher_or_equal_pct"], 75.0)
        self.assertEqual(stats["tied_count"], 2)
        self.assertAlmostEqual(stats["top_pct"], 50.0)
        self.assertAlmostEqual(stats["median"], 80.0)
        self.assertAlmostEqual(stats["mean"], 77.5)
        self.assertAlmostEqual(stats["max"], 100.0)
        self.assertAlmostEqual(stats["diff_from_median"], 0.0)
        self.assertGreater(stats["z_score"], 0.0)

    def test_single_student_cohort(self):
        stats = _compute_score_stats(75.0, [75.0], True)
        self.assertEqual(stats["rank"], 1)
        self.assertEqual(stats["higher_or_equal"], 1)
        self.assertAlmostEqual(stats["bar_pct"], 100.0)
        self.assertIsNone(stats["z_score"])

    def test_student_outside_cohort(self):
        # Student scored 90, compared against peers [100, 80, 60]
        stats = _compute_score_stats(90.0, [100.0, 80.0, 60.0], False)
        self.assertFalse(stats["student_in_cohort"])
        self.assertEqual(stats["rank"], 2)
        self.assertEqual(stats["cohort_size"], 3)
        self.assertEqual(stats["strictly_higher"], 1)
        self.assertEqual(stats["higher_or_equal"], 1)
        self.assertAlmostEqual(stats["top_pct"], 50.0)

    def test_float_epsilon_tie(self):
        stats = _compute_score_stats(
            100.0, [33.333333333333336 + 66.66666666666667, 50.0], True
        )
        self.assertEqual(stats["rank"], 1)
        self.assertEqual(stats["higher_or_equal"], 1)


class TestStudentTrainingOverview(DatabaseMixin, unittest.TestCase):
    """DB-backed tests for get_student_training_overview."""

    def setUp(self):
        super().setUp()
        contest = self.add_contest(name="tp_contest")
        self.program = TrainingProgram(
            name="ioi_training",
            description="Training program",
            managing_contest=contest,
        )
        self.session.add(self.program)

        self.task1 = self.add_task(contest=contest, name="t1", num=0)
        self.task2 = self.add_task(contest=contest, name="t2", num=1)
        self.task3 = self.add_task(contest=contest, name="t3", num=2)

        self.students = {}
        for username, tags, hidden, is_coach in [
            ("alice", ["advanced"], False, False),
            ("bob", ["advanced"], False, False),
            ("carol", ["beginners"], False, False),
            ("hidden_stu", ["advanced"], True, False),
            ("coach_user", [], True, True),
        ]:
            user = self.add_user(
                username=username, first_name=username.title(), last_name="Test"
            )
            p = self.add_participation(user=user, contest=contest, hidden=hidden)
            s = Student(
                training_program=self.program,
                participation=p,
                student_tags=tags,
                is_coach=is_coach,
            )
            self.session.add(s)
            self.students[username] = s
        self.session.flush()

        t1, t2, t3 = str(self.task1.id), str(self.task2.id), str(self.task3.id)

        self.day1 = TrainingDay(
            training_program=self.program,
            position=0,
            name="day1",
            description="Contest Day 1",
            start_time=datetime(2025, 1, 10, 9, 0),
            training_day_types=["contest"],
            archived_tasks_data={
                t1: {"short_name": "T1", "name": "Task One", "max_score": 100, "training_day_num": 0},
                t2: {"short_name": "T2", "name": "Task Two", "max_score": 100, "training_day_num": 1},
                t3: {"short_name": "T3", "name": "Task Three", "max_score": 50, "training_day_num": 2},
            },
        )
        self.day2 = TrainingDay(
            training_program=self.program,
            position=1,
            name="day2",
            description="Practice Day 2",
            start_time=datetime(2025, 1, 20, 9, 0),
            training_day_types=["practice"],
            archived_tasks_data={
                t1: {"short_name": "T1", "name": "Task One", "max_score": 100, "training_day_num": 0},
            },
        )
        self.day3 = TrainingDay(
            training_program=self.program,
            position=2,
            name="day3",
            description="Contest Day 3",
            start_time=datetime(2025, 2, 1, 9, 0),
            training_day_types=["contest"],
            archived_tasks_data={
                t1: {"short_name": "T1", "name": "Task One", "max_score": 100, "training_day_num": 0},
            },
        )
        # Active day should never be included
        self.active_day = TrainingDay(
            training_program=self.program,
            position=3,
            name="active",
            contest=self.add_contest(name="active_contest"),
            training_day_types=["contest"],
        )
        self.session.add_all([self.day1, self.day2, self.day3, self.active_day])
        self.session.flush()

        alice = self.students["alice"]
        bob = self.students["bob"]
        carol = self.students["carol"]
        hidden_stu = self.students["hidden_stu"]
        coach = self.students["coach_user"]

        # Day 1: alice (160: T1=100, T2=60), bob (120: T1=100, T2=20),
        # carol (80: T1=50, T3=30 -- note carol didn't have T2),
        # hidden_stu (200 -- excluded), coach (200 -- excluded)
        self.session.add_all([
            ArchivedAttendance(
                training_day=self.day1, student=alice, status="participated",
                location="class", recorded=True,
            ),
            ArchivedAttendance(
                training_day=self.day1, student=bob, status="participated",
                location="home", delay_time=timedelta(minutes=15),
            ),
            ArchivedAttendance(
                training_day=self.day1, student=carol, status="participated",
                location="class",
            ),
            ArchivedAttendance(
                training_day=self.day1, student=hidden_stu, status="participated",
                location="class",
            ),
            ArchivedAttendance(
                training_day=self.day1, student=coach, status="participated",
                location="class",
            ),
            ArchivedStudentRanking(
                training_day=self.day1, student=alice,
                student_tags=["advanced"], task_scores={t1: 100.0, t2: 60.0},
            ),
            ArchivedStudentRanking(
                training_day=self.day1, student=bob,
                student_tags=["beginners"], task_scores={t1: 100.0, t2: 20.0},
            ),
            ArchivedStudentRanking(
                training_day=self.day1, student=carol,
                student_tags=["beginners"], task_scores={t1: 50.0, t3: 30.0},
            ),
            ArchivedStudentRanking(
                training_day=self.day1, student=hidden_stu,
                student_tags=["advanced"], task_scores={t1: 100.0, t2: 100.0},
            ),
            ArchivedStudentRanking(
                training_day=self.day1, student=coach,
                student_tags=[], task_scores={t1: 100.0, t2: 100.0},
            ),
        ])

        # Day 2: alice missed (justified), bob participated (90), carol missed (unjustified)
        self.session.add_all([
            ArchivedAttendance(
                training_day=self.day2, student=alice, status="missed",
                justified=True, comment="Sick leave",
            ),
            ArchivedAttendance(
                training_day=self.day2, student=bob, status="participated",
                location="class",
            ),
            ArchivedAttendance(
                training_day=self.day2, student=carol, status="missed",
                justified=False,
            ),
            ArchivedStudentRanking(
                training_day=self.day2, student=alice,
                student_tags=["advanced"], task_scores={t1: 0.0},
            ),
            ArchivedStudentRanking(
                training_day=self.day2, student=bob,
                student_tags=["advanced"], task_scores={t1: 90.0},
            ),
            ArchivedStudentRanking(
                training_day=self.day2, student=carol,
                student_tags=["beginners"], task_scores={t1: 0.0},
            ),
        ])

        # Day 3: alice participated delayed + bad day (40), bob participated (80)
        # Note carol has NO record on Day 3 (should not appear for carol)
        self.session.add_all([
            ArchivedAttendance(
                training_day=self.day3, student=alice, status="participated",
                location="home", delay_time=timedelta(minutes=20),
                declared_bad_day=True,
            ),
            ArchivedAttendance(
                training_day=self.day3, student=bob, status="participated",
                location="class",
            ),
            ArchivedStudentRanking(
                training_day=self.day3, student=alice,
                student_tags=["advanced"], task_scores={t1: 40.0},
            ),
            ArchivedStudentRanking(
                training_day=self.day3, student=bob,
                student_tags=["advanced"], task_scores={t1: 80.0},
            ),
        ])
        self.session.flush()

    def tearDown(self):
        self.session.rollback()
        self.delete_data()
        super().tearDown()

    def test_full_overview_for_alice(self):
        overview = get_student_training_overview(
            self.session, self.program, self.students["alice"]
        )
        self.assertTrue(overview["has_any_archived_days"])
        rows = overview["rows"]
        self.assertEqual(len(rows), 3)

        # Day 1: alice=160 vs peers [160, 120, 80] (hidden & coach excluded)
        d1 = rows[0]
        self.assertEqual(d1["td_name"], "Contest Day 1")
        self.assertTrue(d1["participated"])
        self.assertAlmostEqual(d1["total_score"], 160.0)
        self.assertAlmostEqual(d1["max_score"], 200.0)
        self.assertEqual(d1["total_stats"]["rank"], 1)
        self.assertEqual(d1["total_stats"]["cohort_size"], 3)
        self.assertEqual(d1["total_stats"]["higher_or_equal"], 1)
        self.assertAlmostEqual(d1["total_stats"]["median"], 120.0)
        self.assertAlmostEqual(d1["total_stats"]["diff_from_median"], 40.0)

        # Day 1 per-task stats: T1 had 3 peers [100, 100, 50]; T2 had only 2 peers [60, 20]
        tasks_by_name = {t["short_name"]: t for t in d1["tasks"]}
        self.assertEqual(set(tasks_by_name.keys()), {"T1", "T2"})
        self.assertEqual(tasks_by_name["T1"]["stats"]["cohort_size"], 3)
        self.assertEqual(tasks_by_name["T1"]["stats"]["rank"], 1)
        self.assertEqual(tasks_by_name["T1"]["stats"]["higher_or_equal"], 2)
        self.assertEqual(tasks_by_name["T2"]["stats"]["cohort_size"], 2)
        self.assertEqual(tasks_by_name["T2"]["stats"]["rank"], 1)
        self.assertEqual(tasks_by_name["T2"]["stats"]["higher_or_equal"], 1)

        # Day 2: alice missed (justified) -> no total_stats, but cohort_summary present
        d2 = rows[1]
        self.assertFalse(d2["participated"])
        self.assertIsNone(d2["total_stats"])
        self.assertIsNotNone(d2["cohort_summary"])
        self.assertEqual(d2["cohort_summary"]["cohort_size"], 1)
        self.assertAlmostEqual(d2["cohort_summary"]["median"], 90.0)

        # Day 3: alice=40 vs peers [40, 80] -> rank #2/2, higher_or_equal 2/2
        d3 = rows[2]
        self.assertTrue(d3["participated"])
        self.assertEqual(d3["total_stats"]["rank"], 2)
        self.assertEqual(d3["total_stats"]["cohort_size"], 2)
        self.assertEqual(d3["total_stats"]["higher_or_equal"], 2)

        # Summary KPIs
        s = overview["summary"]
        self.assertEqual(s["total_days"], 3)
        self.assertEqual(s["participated_days"], 2)
        self.assertAlmostEqual(s["attendance_pct"], 200.0 / 3.0)
        self.assertEqual(s["on_time_days"], 1)
        self.assertEqual(s["delayed_days"], 1)
        self.assertEqual(s["missed_days"], 1)
        self.assertEqual(s["justified_days"], 1)
        self.assertEqual(s["unjustified_missed_days"], 0)
        self.assertEqual(s["bad_day_count"], 1)
        self.assertEqual(s["recorded_count"], 1)
        self.assertEqual(s["scored_days"], 2)
        self.assertAlmostEqual(s["avg_rank"], 1.5)
        self.assertEqual(s["best_rank"], 1)
        self.assertEqual(s["best_rank_cohort"], 3)

    def test_excludes_days_without_student_record(self):
        overview = get_student_training_overview(
            self.session, self.program, self.students["carol"]
        )
        # Carol has records on Day 1 and Day 2, not Day 3
        self.assertEqual([r["td_name"] for r in overview["rows"]], [
            "Contest Day 1", "Practice Day 2"
        ])

    def test_date_and_type_filters(self):
        overview = get_student_training_overview(
            self.session,
            self.program,
            self.students["alice"],
            start_date=datetime(2025, 1, 15),
            training_day_types=["contest"],
        )
        self.assertEqual([r["td_name"] for r in overview["rows"]], ["Contest Day 3"])

    def test_peer_tags_current_vs_historical(self):
        # On Day 1: alice has historical tag "advanced", bob has historical tag "beginners"
        # Currently both alice and bob have tag "advanced".
        current = get_student_training_overview(
            self.session,
            self.program,
            self.students["alice"],
            peer_tags=["advanced"],
            peer_tags_mode="current",
        )
        # Current mode: alice + bob = 2 peers on Day 1
        self.assertEqual(current["rows"][0]["total_stats"]["cohort_size"], 2)

        historical = get_student_training_overview(
            self.session,
            self.program,
            self.students["alice"],
            peer_tags=["advanced"],
            peer_tags_mode="historical",
        )
        # Historical mode: only alice had "advanced" on Day 1 -> 1 peer
        self.assertEqual(historical["rows"][0]["total_stats"]["cohort_size"], 1)

    def test_histogram_data_populated(self):
        overview = get_student_training_overview(
            self.session, self.program, self.students["alice"]
        )
        hist = overview["histogram_data"]
        self.assertIn(self.day1.id, hist["day_scores"])
        self.assertEqual(len(hist["day_scores"][self.day1.id]["scores"]), 3)
        t1_key = f"{self.day1.id}_{self.task1.id}"
        self.assertIn(t1_key, hist["task_scores"])
        self.assertEqual(len(hist["task_scores"][t1_key]["scores"]), 3)

    def test_fragment_template_renders_strict_undefined(self):
        templates_dir = (
            Path(__file__).resolve().parents[4] / "cms" / "server" / "admin" / "templates"
        )
        env = Environment(
            loader=FileSystemLoader(str(templates_dir)),
            undefined=StrictUndefined,
        )
        tpl = env.get_template("fragments/student_training_overview.html")
        alice = self.students["alice"]
        overview = get_student_training_overview(self.session, self.program, alice)

        base_ctx = {
            "url": lambda *parts: "/" + "/".join(map(str, parts)),
            "training_program": self.program,
            "student": alice,
            "selected_user": alice.participation.user,
            "participation": alice.participation,
            "overview_start_date": None,
            "overview_end_date": None,
            "overview_td_types": [],
            "overview_peer_tags": [],
            "overview_peer_tags_mode": "current",
            "overview_peer_top_x": None,
            "all_training_day_types": ["contest", "practice"],
            "all_peer_student_tags": ["advanced", "beginners"],
            "student_overview": overview,
        }

        html = tpl.render(**base_ctx)
        self.assertIn("Training Attendance &amp; Performance", html)
        self.assertIn("Contest Day 1", html)
        self.assertIn("Practice Day 2", html)
        self.assertIn("Justified", html)
        self.assertIn("Same tags (advanced)", html)
        self.assertIn("student-stats-toolbar", html)
        self.assertIn("data-so-task-hist=", html)

        # Empty rows case
        empty_ctx = dict(
            base_ctx,
            student_overview=dict(overview, rows=[]),
        )
        empty_html = tpl.render(**empty_ctx)
        self.assertIn("No archived training day records found", empty_html)

        # Peer tags active: progress graph link must NOT pass student_tags
        peer_filtered = get_student_training_overview(
            self.session,
            self.program,
            self.students["carol"],
            peer_tags=["nonexistent_tag"],
        )
        self.assertIsNotNone(peer_filtered["summary"]["avg_score"])
        self.assertIsNone(peer_filtered["summary"]["avg_rank"])
        peer_ctx = dict(
            base_ctx,
            student=self.students["carol"],
            selected_user=self.students["carol"].participation.user,
            participation=self.students["carol"].participation,
            overview_peer_tags=["nonexistent_tag"],
            student_overview=peer_filtered,
        )
        peer_html = tpl.render(**peer_ctx)
        self.assertIn("No peer comparison data", peer_html)
        self.assertNotIn("No scored training days", peer_html)
        self.assertNotIn("student_tags=nonexistent_tag", peer_html)

        # Out-of-cohort rank denominator never smaller than rank
        carol_vs_adv = get_student_training_overview(
            self.session,
            self.program,
            self.students["carol"],
            peer_tags=["advanced"],
            peer_tags_mode="current",
        )
        day1_stats = carol_vs_adv["rows"][0]["total_stats"]
        self.assertFalse(day1_stats["student_in_cohort"])
        self.assertEqual(day1_stats["cohort_size"], 2)
        self.assertEqual(day1_stats["rank"], 3)
        self.assertEqual(day1_stats["rank_denom"], 3)
        self.assertEqual(carol_vs_adv["summary"]["best_rank"], 3)
        self.assertEqual(carol_vs_adv["summary"]["best_rank_cohort"], 3)

        # Top X benchmark rendering
        top2 = get_student_training_overview(
            self.session, self.program, self.students["carol"], peer_top_x=2
        )
        top2_ctx = dict(
            base_ctx,
            student=self.students["carol"],
            selected_user=self.students["carol"].participation.user,
            participation=self.students["carol"].participation,
            overview_peer_top_x=2,
            student_overview=top2,
        )
        top2_html = tpl.render(**top2_ctx)
        self.assertIn("Top 2", top2_html)
        self.assertIn("vs Top 2 med", top2_html)
        self.assertIn("Min 120", top2_html)
        self.assertIn("peer_top_x=2", top2_html)
        self.assertIn("Top 2: Med 100", top2_html)
        self.assertNotIn("Top 2: Med 30", top2_html)

        # Coach case (student_overview=None)
        coach_ctx = dict(base_ctx, student_overview=None)
        self.assertEqual(tpl.render(**coach_ctx).strip(), "")

    def test_peer_top_x_benchmark_keeps_full_rank_and_scopes_cohort_stats(self):
        # Day 1 totals: alice=160, bob=120, carol=80
        carol_top2 = get_student_training_overview(
            self.session, self.program, self.students["carol"], peer_top_x=2
        )
        self.assertEqual(carol_top2["peer_top_x"], 2)
        day1 = carol_top2["rows"][0]
        stats = day1["total_stats"]

        # Placement stays against full cohort (3 peers)
        self.assertEqual(stats["rank"], 3)
        self.assertEqual(stats["rank_denom"], 3)
        self.assertEqual(stats["cohort_size"], 3)
        self.assertEqual(stats["higher_or_equal"], 3)
        self.assertAlmostEqual(stats["top_pct"], 100.0)

        # Cohort benchmark uses Top 2 (alice=160, bob=120)
        self.assertEqual(stats["benchmark_size"], 2)
        self.assertAlmostEqual(stats["median"], 140.0)
        self.assertAlmostEqual(stats["mean"], 140.0)
        self.assertAlmostEqual(stats["min"], 120.0)
        self.assertAlmostEqual(stats["max"], 160.0)
        self.assertAlmostEqual(stats["diff_from_median"], -60.0)
        self.assertAlmostEqual(stats["diff_from_cutoff"], -40.0)

        # Per-task stats use the same day-total Top 2 (alice & bob) for benchmark
        tasks_by_id = {t["id"]: t for t in day1["tasks"]}
        t1_stats = tasks_by_id[self.task1.id]["stats"]
        self.assertEqual(t1_stats["rank"], 3)
        self.assertEqual(t1_stats["cohort_size"], 3)
        self.assertEqual(t1_stats["benchmark_size"], 2)
        self.assertTrue(t1_stats["using_benchmark"])
        self.assertAlmostEqual(t1_stats["median"], 100.0)
        self.assertAlmostEqual(t1_stats["min"], 100.0)

        # Task only attempted by Carol falls back cleanly to available peer task scores
        t3_stats = tasks_by_id[self.task3.id]["stats"]
        self.assertEqual(t3_stats["cohort_size"], 1)
        self.assertFalse(t3_stats["using_benchmark"])
        self.assertAlmostEqual(t3_stats["median"], 30.0)

        # Non-positive peer_top_x is normalized to None (all peers)
        carol_zero = get_student_training_overview(
            self.session, self.program, self.students["carol"], peer_top_x=0
        )
        self.assertIsNone(carol_zero["peer_top_x"])
        self.assertAlmostEqual(carol_zero["rows"][0]["total_stats"]["median"], 120.0)

    def test_peer_top_x_includes_ties_at_cutoff(self):
        # Set Bob's Day 1 score to tie Alice at 160 -> Top 1 should include both
        bob_rank = (
            self.session.query(ArchivedStudentRanking)
            .filter_by(training_day=self.day1, student=self.students["bob"])
            .one()
        )
        bob_rank.task_scores = {str(self.task1.id): 100.0, str(self.task2.id): 60.0}
        self.session.flush()

        carol_top1 = get_student_training_overview(
            self.session, self.program, self.students["carol"], peer_top_x=1
        )
        stats = carol_top1["rows"][0]["total_stats"]
        self.assertEqual(stats["benchmark_size"], 2)
        self.assertAlmostEqual(stats["median"], 160.0)
        self.assertAlmostEqual(stats["min"], 160.0)
        self.assertIsNone(stats["z_score"])
        self.assertIsNone(carol_top1["summary"]["avg_z_score"])

    def test_parse_positive_int(self):
        from cms.server.admin.handlers.student import StudentHandler

        self.assertEqual(StudentHandler._parse_positive_int("8"), 8)
        self.assertEqual(StudentHandler._parse_positive_int(" 10 "), 10)
        self.assertEqual(StudentHandler._parse_positive_int("4.0"), 4)
        self.assertIsNone(StudentHandler._parse_positive_int("4.5"))
        self.assertIsNone(StudentHandler._parse_positive_int("nan"))
        self.assertIsNone(StudentHandler._parse_positive_int("inf"))
        self.assertIsNone(StudentHandler._parse_positive_int(""))
        self.assertIsNone(StudentHandler._parse_positive_int("0"))
        self.assertIsNone(StudentHandler._parse_positive_int("-5"))
        self.assertIsNone(StudentHandler._parse_positive_int("abc"))


if __name__ == "__main__":
    unittest.main()
