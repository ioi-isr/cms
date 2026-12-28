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

"""Admin handlers for Students in Training Programs.

Students are users enrolled in a training program with additional metadata
like student tags and task assignments.

This module contains core student management handlers. Task-related handlers
are in studenttask.py.
"""

from datetime import datetime as dt
import math

import tornado.web

from cms.db import (
    TrainingProgram,
    Participation,
    User,
    Student,
    Team,
    Submission,
)
from cms.server.admin.handlers.utils import (
    get_all_student_tags,
    get_all_training_day_types,
    parse_tags,
    parse_usernames_from_file,
)
from cms.server.util import apply_coach_status
from cmscommon.datetime import make_datetime

from .base import BaseHandler, StudentBaseHandler, require_permission
from .training_analytics import get_student_training_overview

from .studenttask import (
    StudentTasksHandler,
    StudentTaskSubmissionsHandler,
    AddStudentTaskHandler,
    RemoveStudentTaskHandler,
    BulkAssignTaskHandler,
)

__all__ = [
    "AddStudentTaskHandler",
    "AddTrainingProgramStudentHandler",
    "BulkAddTrainingProgramStudentsHandler",
    "BulkAssignTaskHandler",
    "RemoveStudentTaskHandler",
    "RemoveTrainingProgramStudentHandler",
    "StudentHandler",
    "StudentTagsHandler",
    "StudentTaskSubmissionsHandler",
    "StudentTasksHandler",
    "TrainingProgramStudentsHandler",
]


class TrainingProgramStudentsHandler(BaseHandler):
    """List and manage students in a training program."""
    REMOVE_FROM_PROGRAM = "Remove from training program"

    @require_permission(BaseHandler.AUTHENTICATED)
    def get(self, training_program_id: str):
        training_program = self.safe_get_item(TrainingProgram, training_program_id)

        self.render_params_for_training_program(training_program)
        self.render_params_for_students_page(training_program)
        self.r_params["bulk_add_results"] = None

        self.render("training_program_students.html", **self.r_params)

    @require_permission(BaseHandler.PERMISSION_ALL)
    def post(self, training_program_id: str):
        fallback_page = self.url("training_program", training_program_id, "students")

        self.safe_get_item(TrainingProgram, training_program_id)

        try:
            operation = self.get_argument("operation")
            # Support both old format (radio button + "Remove from training program")
            # and new format (button with value "remove_<user_id>")
            if operation == self.REMOVE_FROM_PROGRAM:
                user_id = self.get_argument("user_id")
            elif operation.startswith("remove_"):
                user_id = operation.replace("remove_", "")
            else:
                raise ValueError("Please select a valid operation")
        except Exception as error:
            self.service.add_notification(
                make_datetime(), "Invalid field(s)", repr(error))
            self.redirect(fallback_page)
            return

        # Redirect to confirmation page
        asking_page = \
            self.url("training_program", training_program_id, "student", user_id, "remove")
        self.redirect(asking_page)


class AddTrainingProgramStudentHandler(BaseHandler):
    """Add a student to a training program."""

    @require_permission(BaseHandler.PERMISSION_ALL)
    def post(self, training_program_id: str):
        fallback_page = self.url("training_program", training_program_id, "students")

        training_program = self.safe_get_item(TrainingProgram, training_program_id)
        managing_contest = training_program.managing_contest

        try:
            user_id: str = self.get_argument("user_id")
            if not user_id or user_id.strip() == "":
                raise ValueError("Please select a valid user")
        except Exception as error:
            self.service.add_notification(
                make_datetime(), "Invalid field(s)", repr(error))
            self.redirect(fallback_page)
            return

        is_coach = self.get_argument("is_coach", None) is not None
        user = self.safe_get_item(User, user_id)

        # Set starting_time to now so the student can see everything immediately
        # (training programs don't have a start button)
        participation = Participation(
            contest=managing_contest,
            user=user,
            starting_time=make_datetime()
        )
        self.sql_session.add(participation)
        self.sql_session.flush()

        student = Student(
            training_program=training_program,
            participation=participation,
            student_tags=[]
        )
        self.sql_session.add(student)

        # Also add the student to all existing training days
        for training_day in training_program.training_days:
            # Skip training days that don't have a contest yet
            if training_day.contest is None:
                continue

            # Check if participation already exists for this contest and user
            existing_participation = (
                self.sql_session.query(Participation)
                .filter(Participation.contest == training_day.contest)
                .filter(Participation.user == user)
                .first()
            )

            if existing_participation is None:
                td_participation = Participation(
                    contest=training_day.contest, user=user
                )
                self.sql_session.add(td_participation)

        if is_coach:
            self.sql_session.flush()
            apply_coach_status(self.sql_session, student, True)

        if self.try_commit():
            self.service.proxy_service.reinitialize()

        self.redirect(fallback_page)


class BulkAddTrainingProgramStudentsHandler(BaseHandler):
    """Bulk add students to a training program from a file."""

    @require_permission(BaseHandler.PERMISSION_ALL)
    def post(self, training_program_id: str):
        training_program = self.safe_get_item(TrainingProgram, training_program_id)
        managing_contest = training_program.managing_contest

        try:
            if "students_file" not in self.request.files:
                raise ValueError("No file uploaded")

            file_data = self.request.files["students_file"][0]
            file_content = file_data["body"].decode("utf-8")

            usernames = parse_usernames_from_file(file_content)

            if not usernames:
                raise ValueError("File is empty or contains no usernames")

            results = []
            students_added = 0

            for username in usernames:
                user = self.sql_session.query(User).filter(
                    User.username == username).first()

                if user is None:
                    results.append({
                        "username": username,
                        "status": "not_found",
                        "message": "Username does not exist in the system"
                    })
                else:
                    existing_participation = (
                        self.sql_session.query(Participation)
                        .filter(Participation.contest == managing_contest)
                        .filter(Participation.user == user)
                        .first()
                    )

                    if existing_participation is not None:
                        results.append({
                            "username": username,
                            "status": "already_exists",
                            "message": "User is already a student in this program"
                        })
                    else:
                        participation = Participation(
                            contest=managing_contest,
                            user=user,
                            starting_time=make_datetime()
                        )
                        self.sql_session.add(participation)
                        self.sql_session.flush()

                        student = Student(
                            training_program=training_program,
                            participation=participation,
                            student_tags=[]
                        )
                        self.sql_session.add(student)

                        for training_day in training_program.training_days:
                            if training_day.contest is None:
                                continue

                            # Check if participation already exists for this contest and user
                            existing_participation = (
                                self.sql_session.query(Participation)
                                .filter(Participation.contest == training_day.contest)
                                .filter(Participation.user == user)
                                .first()
                            )

                            if existing_participation is None:
                                td_participation = Participation(
                                    contest=training_day.contest, user=user
                                )
                                self.sql_session.add(td_participation)

                        results.append({
                            "username": username,
                            "status": "success",
                            "message": "Successfully added to training program"
                        })
                        students_added += 1

            if self.try_commit():
                if students_added > 0:
                    self.service.proxy_service.reinitialize()
            else:
                # Commit failed - redirect to avoid showing misleading results
                self.redirect(
                    self.url("training_program", training_program_id, "students")
                )
                return

            self.render_params_for_training_program(training_program)
            self.render_params_for_students_page(training_program)
            self.r_params["bulk_add_results"] = results
            self.r_params["students_added"] = students_added
            self.render("training_program_students.html", **self.r_params)

        except Exception as error:
            self.service.add_notification(
                make_datetime(), "Error processing file", repr(error))
            self.redirect(self.url("training_program", training_program_id, "students"))


class RemoveTrainingProgramStudentHandler(StudentBaseHandler):
    """Confirm and remove a student from a training program."""

    @require_permission(BaseHandler.PERMISSION_ALL)
    def get(self, training_program_id: str, user_id: str):
        self.safe_get_item(TrainingProgram, training_program_id)
        self.safe_get_item(User, user_id)
        self.redirect(
            self.url("training_program", training_program_id, "students")
            + "?open_modal=remove-student-" + user_id
        )

    @require_permission(BaseHandler.PERMISSION_ALL)
    def delete(self, training_program_id: str, user_id: str):
        self.setup_student_context(training_program_id, user_id)
        training_program = self.training_program
        participation = self.participation
        user = participation.user

        # Delete the Student record first (it has a NOT NULL FK to participation)
        self.sql_session.delete(self.student)

        self.sql_session.delete(participation)

        # Also delete participations from all training days
        for training_day in training_program.training_days:
            # Skip training days that don't have a contest yet
            if training_day.contest is None:
                continue
            td_participation: Participation | None = (
                self.sql_session.query(Participation)
                .filter(Participation.contest == training_day.contest)
                .filter(Participation.user == user)
                .first()
            )
            if td_participation is not None:
                self.sql_session.delete(td_participation)

        if not self.try_commit():
            self.set_status(500)
            return

        self.service.proxy_service.reinitialize()
        self.write("../../students")


class StudentHandler(StudentBaseHandler):
    """Shows and edits details of a single student in a training program.

    Similar to ParticipationHandler but includes student tags.
    """

    @require_permission(BaseHandler.AUTHENTICATED)
    def get(self, training_program_id: str, user_id: str):
        self.setup_student_context(training_program_id, user_id)

        submission_query = self.sql_session.query(Submission).filter(
            Submission.participation == self.participation
        )
        page = int(self.get_query_argument("page", "0"))

        # render_params_for_training_program sets training_program, contest, unanswered
        self.render_params_for_training_program(self.training_program)

        self.render_params_for_submissions(submission_query, page)

        self.r_params["participation"] = self.participation
        self.r_params["student"] = self.student
        self.r_params["selected_user"] = self.participation.user
        self.r_params["teams"] = self.sql_session.query(Team).all()
        self.r_params["all_student_tags"] = get_all_student_tags(
            self.sql_session, self.training_program
        )

        # Training attendance & performance overview filters
        start_date = self._parse_iso_date(self.get_query_argument("start_date", ""))
        end_date = self._parse_iso_date(self.get_query_argument("end_date", ""))
        td_types_str = self.get_query_argument("training_day_types", "")
        overview_td_types = parse_tags(td_types_str) if td_types_str else []
        peer_tags_str = self.get_query_argument("peer_tags", "")
        overview_peer_tags = parse_tags(peer_tags_str) if peer_tags_str else []
        overview_peer_tags_mode = self.get_query_argument("peer_tags_mode", "current")
        if overview_peer_tags_mode not in ("current", "historical"):
            overview_peer_tags_mode = "current"
        overview_peer_top_x = self._parse_positive_int(
            self.get_query_argument("peer_top_x", "")
        )

        self.r_params["overview_start_date"] = start_date
        self.r_params["overview_end_date"] = end_date
        self.r_params["overview_td_types"] = overview_td_types
        self.r_params["overview_peer_tags"] = overview_peer_tags
        self.r_params["overview_peer_tags_mode"] = overview_peer_tags_mode
        self.r_params["overview_peer_top_x"] = overview_peer_top_x
        self.r_params["all_training_day_types"] = get_all_training_day_types(
            self.training_program
        )
        self.r_params["all_peer_student_tags"] = get_all_student_tags(
            self.sql_session, self.training_program, include_historical=True
        )
        self.r_params["student_overview"] = (
            None
            if self.student.is_coach
            else get_student_training_overview(
                self.sql_session,
                self.training_program,
                self.student,
                start_date=start_date,
                end_date=end_date,
                training_day_types=overview_td_types,
                peer_tags=overview_peer_tags,
                peer_tags_mode=overview_peer_tags_mode,
                peer_top_x=overview_peer_top_x,
            )
        )
        self.render("student.html", **self.r_params)

    @staticmethod
    def _parse_iso_date(value: str):
        if not value:
            return None
        try:
            return dt.fromisoformat(value)
        except ValueError:
            return None

    @staticmethod
    def _parse_positive_int(value: str):
        if not value:
            return None
        cleaned = value.strip()
        try:
            parsed = int(cleaned)
        except ValueError:
            try:
                as_float = float(cleaned)
            except ValueError:
                return None
            if not math.isfinite(as_float) or not as_float.is_integer():
                return None
            parsed = int(as_float)
        return parsed if parsed > 0 else None

    @require_permission(BaseHandler.PERMISSION_ALL)
    def post(self, training_program_id: str, user_id: str):
        fallback_page = self.url(
            "training_program", training_program_id, "student", user_id, "edit"
        )

        self.setup_student_context(training_program_id, user_id)

        try:
            is_coach = self.get_argument("is_coach", None) is not None
            # Done first so that resetting a former coach's flags can be
            # overridden by the submitted hidden/unrestricted values.
            apply_coach_status(self.sql_session, self.student, is_coach)

            attrs = self.participation.get_attrs()
            self.get_password(attrs, self.participation.password, True)
            self.get_ip_networks(attrs, "ip")
            self.get_datetime(attrs, "starting_time")
            self.get_timedelta_sec(attrs, "delay_time")
            self.get_timedelta_sec(attrs, "extra_time")
            self.get_bool(attrs, "hidden")
            self.get_bool(attrs, "unrestricted")

            # Get the new hidden and unrestricted status before applying
            new_hidden = attrs.get("hidden", self.participation.hidden)
            new_unrestricted = attrs.get(
                "unrestricted", self.participation.unrestricted
            )

            self.participation.set_attrs(attrs)

            # Apply status changes to existing training days if requested
            apply_hidden_to_existing = (
                self.get_argument("apply_hidden_to_existing", None) is not None
            )
            apply_unrestricted_to_existing = (
                self.get_argument("apply_unrestricted_to_existing", None) is not None
            )

            if apply_hidden_to_existing or apply_unrestricted_to_existing:
                # Update status in all existing training day participations
                user = self.participation.user
                for training_day in self.training_program.training_days:
                    if training_day.contest is None:
                        continue
                    td_participation = self.sql_session.query(Participation)\
                        .filter(Participation.contest_id == training_day.contest_id)\
                        .filter(Participation.user_id == user.id)\
                        .first()
                    if td_participation:
                        if apply_hidden_to_existing:
                            td_participation.hidden = new_hidden
                        if apply_unrestricted_to_existing:
                            td_participation.unrestricted = new_unrestricted

            self.get_string(attrs, "team")
            team_code = attrs["team"]
            if team_code:
                team: Team | None = (
                    self.sql_session.query(Team).filter(Team.code == team_code).first()
                )
                if team is None:
                    raise ValueError(f"Team with code '{team_code}' does not exist")
                self.participation.team = team
            else:
                self.participation.team = None

            if is_coach:
                # Coaches cannot have tags and are always hidden and
                # unrestricted, whatever was submitted.
                apply_coach_status(self.sql_session, self.student, True)
            else:
                tags_str = self.get_argument("student_tags", "")
                self.student.student_tags = parse_tags(tags_str)

        except Exception as error:
            self.service.add_notification(
                make_datetime(), "Invalid field(s)", repr(error)
            )
            self.redirect(fallback_page)
            return

        if self.try_commit():
            self.service.proxy_service.reinitialize()
        self.redirect(fallback_page)


class StudentTagsHandler(StudentBaseHandler):
    """Handler for updating student tags via AJAX."""

    @require_permission(BaseHandler.PERMISSION_ALL)
    def post(self, training_program_id: str, user_id: str):
        # Set JSON content type for all responses
        self.set_header("Content-Type", "application/json")

        try:
            self.setup_student_context(training_program_id, user_id)
        except tornado.web.HTTPError:
            self.set_status(404)
            self.write({"error": "Student not found"})
            return

        if self.student.is_coach:
            self.set_status(400)
            self.write({"error": "Coaches cannot have tags"})
            return

        try:
            tags_str = self.get_argument("student_tags", "")
            self.student.student_tags = parse_tags(tags_str)

            if self.try_commit():
                self.write({"success": True, "tags": self.student.student_tags})
            else:
                self.set_status(500)
                return

        except Exception as error:
            self.set_status(400)
            self.write({"error": str(error)})
