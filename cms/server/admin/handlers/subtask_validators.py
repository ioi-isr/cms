#!/usr/bin/env python3

# Contest Management System - http://cms-dev.github.io/
# Copyright © 2024 IOI-ISR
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

"""Subtask validator handlers for AWS.

This module contains the HTTP handlers for subtask validator operations.
The execution logic is in cms/grading/subtask_validation.py.
"""

import json
import logging
import re
from urllib.parse import urlsplit

import tornado.web

from cms.db import Dataset, Session, SubtaskValidationResult, SubtaskValidator
from cms.grading.tasktypes.util import compile_manager_bytes
from cms.grading.languagemanager import filename_to_language
from cms.grading.language import CompiledLanguage
from cms.grading.subtask_validation import (
    is_validator_running,
    cancel_validator,
    run_validator_in_background,
)
from cmscommon.datetime import make_datetime
from .base import BaseHandler, require_permission


logger = logging.getLogger(__name__)


class AddSubtaskValidatorHandler(BaseHandler):
    """Add or replace a subtask validator.

    """
    @require_permission(BaseHandler.PERMISSION_ALL)
    def post(self, dataset_id, subtask_index):
        fallback_page = self.url("task", "0")

        dataset = self.safe_get_item(Dataset, dataset_id)
        task = dataset.task
        fallback_page = self.url("task", task.id)

        subtask_index = int(subtask_index)

        # Validate subtask_index is non-negative
        if subtask_index < 0:
            self.service.add_notification(
                make_datetime(),
                "Invalid subtask index",
                "Subtask index must be non-negative, got %d." % subtask_index,
            )
            self.redirect(fallback_page)
            return

        # For Group score types, validate subtask_index is within range
        from cms.grading.scoretypes import ScoreTypeGroup

        score_type_obj = dataset.score_type_object
        if isinstance(score_type_obj, ScoreTypeGroup):
            targets = score_type_obj.retrieve_target_testcases()
            if subtask_index >= len(targets):
                self.service.add_notification(
                    make_datetime(),
                    "Invalid subtask index",
                    "Subtask index %d is out of range. Task has %d subtasks (0-%d)."
                    % (subtask_index, len(targets), len(targets) - 1),
                )
                self.redirect(fallback_page)
                return

        validator_file = self.request.files.get("validator")
        if not validator_file:
            self.service.add_notification(
                make_datetime(),
                "No validator file provided",
                "Please upload a validator source file.")
            self.redirect(fallback_page)
            return

        validator_file = validator_file[0]
        filename = validator_file["filename"]
        body = validator_file["body"]

        # Get testcases and convert to dict format before closing session
        testcase_data = [
            {"id": tc.id, "input": tc.input, "output": tc.output}
            for tc in dataset.testcases.values()
        ]

        self.sql_session.close()

        language = filename_to_language(filename)

        if language is None or not isinstance(language, CompiledLanguage):
            self.service.add_notification(
                make_datetime(),
                "Invalid validator file",
                "Validator must be a compilable source file.")
            self.redirect(fallback_page)
            return

        def notify(title, text):
            self.service.add_notification(make_datetime(), title, text)

        success, compiled_bytes, _stats = compile_manager_bytes(
            self.service.file_cacher,
            filename,
            body,
            "validator",
            sandbox_name="admin_compile_validator",
            for_evaluation=True,
            notify=notify
        )

        if not success:
            self.redirect(fallback_page)
            return

        try:
            source_digest = self.service.file_cacher.put_file_content(
                body, "Subtask validator source for %s" % task.name)
            executable_digest = None
            if compiled_bytes is not None:
                executable_digest = self.service.file_cacher.put_file_content(
                    compiled_bytes, "Subtask validator executable for %s" % task.name)
        except Exception as error:
            self.service.add_notification(
                make_datetime(),
                "Validator storage failed",
                repr(error))
            self.redirect(fallback_page)
            return

        self.sql_session = Session()
        dataset = self.safe_get_item(Dataset, dataset_id)
        task = dataset.task

        existing_validator = (
            self.sql_session.query(SubtaskValidator)
            .filter_by(dataset_id=dataset.id, subtask_index=subtask_index)
            .with_for_update()
            .one_or_none()
        )
        if existing_validator is not None:
            # Cancel any running validation for this validator
            cancel_validator(existing_validator.id)

            self.sql_session.query(SubtaskValidationResult).filter(
                SubtaskValidationResult.validator_id == existing_validator.id
            ).delete(synchronize_session=False)
            existing_validator.filename = filename
            existing_validator.digest = source_digest
            existing_validator.executable_digest = executable_digest
            validator = existing_validator
        else:
            validator = SubtaskValidator(
                dataset=dataset,
                subtask_index=subtask_index,
                filename=filename,
                digest=source_digest,
                executable_digest=executable_digest
            )
            self.sql_session.add(validator)

        if not self.try_commit():
            self.redirect(fallback_page)
            return

        # Auto-run validation if compilation succeeded
        if executable_digest is None:
            self.service.add_notification(
                make_datetime(),
                "Validator uploaded",
                "Validator for subtask %d uploaded but compilation failed." % subtask_index)
            self.redirect(self.url("task", task.id))
            return

        # Run validation in background (will cancel any existing run)
        run_validator_in_background(
            self.service,
            self.service.file_cacher,
            validator.id,
            int(dataset_id),
            filename,
            executable_digest,
            subtask_index,
            testcase_data
        )

        self.service.add_notification(
            make_datetime(),
            "Validator uploaded",
            "Validator for subtask %d uploaded. Running validation on %d testcases "
            "in background." % (subtask_index, len(testcase_data)))
        self.redirect(self.url("task", task.id))


class DeleteSubtaskValidatorHandler(BaseHandler):
    """Delete a subtask validator.

    """
    @require_permission(BaseHandler.PERMISSION_ALL)
    def delete(self, dataset_id, validator_id):
        validator = self.safe_get_item(SubtaskValidator, validator_id)
        dataset = self.safe_get_item(Dataset, dataset_id)

        if validator.dataset is not dataset:
            raise tornado.web.HTTPError(404)

        # Cancel any running validation for this validator
        cancel_validator(int(validator_id))

        task_id = dataset.task_id
        self.sql_session.delete(validator)

        if self.try_commit():
            self.write("./%d" % task_id)


class SubtaskDetailsHandler(BaseHandler):
    """Show testcase details for a subtask, with optional validation results.

    """
    @require_permission(BaseHandler.AUTHENTICATED)
    def get(self, dataset_id, subtask_index):
        dataset = self.safe_get_item(Dataset, dataset_id)
        subtask_index = int(subtask_index)

        task = dataset.task
        self.contest = task.contest

        from cms.grading.scoretypes import ScoreTypeGroup

        validator = dataset.subtask_validators.get(subtask_index)

        subtask_testcases = []
        other_testcases = []
        subtask_name = None
        subtask_regex = None
        uses_regex = False
        suggested_prefix = None

        try:
            score_type_obj = dataset.score_type_object
            if isinstance(score_type_obj, ScoreTypeGroup):
                targets = score_type_obj.retrieve_target_testcases()
                if subtask_index < len(targets):
                    subtask_tc_codenames = set(targets[subtask_index])
                else:
                    subtask_tc_codenames = set()

                # Get subtask name and regex from score type parameters
                if subtask_index < len(score_type_obj.parameters):
                    param = score_type_obj.parameters[subtask_index]
                    if len(param) >= 2:
                        # Check if the second parameter is a regex (string) or count (int)
                        if isinstance(param[1], str):
                            subtask_regex = param[1]
                            uses_regex = True
                            # Extract suggested prefix from regex patterns like ".*prefix(?#CMS)"
                            # Match anywhere in alternation (followed by | or end of string)
                            match = re.search(
                                r"\.\*(?P<term>[^|)]*?)\(\?#CMS\)(?:\||$)",
                                subtask_regex,
                            )
                            if match:
                                # Unescape the term using JSON decoding (consistent with task page)
                                term = match.group('term')
                                try:
                                    suggested_prefix = json.loads('"%s"' % term)
                                except (json.JSONDecodeError, ValueError):
                                    # If JSON decoding fails, don't suggest a prefix
                                    pass
                    if len(param) >= 3 and param[2]:
                        subtask_name = param[2]
            else:
                subtask_tc_codenames = set()
        except (KeyError, IndexError, TypeError, ValueError, re.error):
            # KeyError: score type doesn't exist
            # IndexError: subtask_index out of range
            # TypeError/ValueError: malformed parameters
            # re.error: invalid regex pattern
            subtask_tc_codenames = set()

        results_by_testcase = {}
        if validator:
            results_by_testcase = {r.testcase_id: r for r in validator.validation_results}

        for codename, testcase in sorted(dataset.testcases.items()):
            result = results_by_testcase.get(testcase.id)
            tc_info = {
                "codename": codename,
                "testcase": testcase,
                "result": result
            }
            if codename in subtask_tc_codenames:
                subtask_testcases.append(tc_info)
            else:
                other_testcases.append(tc_info)

        # Check if validator is currently running
        validator_running = False
        if validator:
            validator_running = is_validator_running(validator.id)

        self.r_params = self.render_params()
        self.r_params["task"] = task
        self.r_params["dataset"] = dataset
        self.r_params["validator"] = validator
        self.r_params["validator_running"] = validator_running
        self.r_params["subtask_index"] = subtask_index
        self.r_params["subtask_name"] = subtask_name
        self.r_params["subtask_regex"] = subtask_regex
        self.r_params["uses_regex"] = uses_regex
        self.r_params["suggested_prefix"] = suggested_prefix
        self.r_params["subtask_testcases"] = subtask_testcases
        self.r_params["other_testcases"] = other_testcases
        self.render("subtask_details.html", **self.r_params)


class UpdateSubtaskRegexHandler(BaseHandler):
    """Update the regex pattern for a subtask in the score type parameters.

    """
    @require_permission(BaseHandler.PERMISSION_ALL)
    def post(self, dataset_id, subtask_index):
        dataset = self.safe_get_item(Dataset, dataset_id)
        subtask_index = int(subtask_index)

        fallback_page = self.url("dataset", dataset_id, "subtask", subtask_index, "details")

        new_regex = self.get_argument("regex", "").strip()
        if not new_regex:
            self.service.add_notification(
                make_datetime(),
                "Invalid regex",
                "Regex pattern cannot be empty.")
            self.redirect(fallback_page)
            return

        # Validate the regex
        try:
            re.compile(new_regex)
        except re.error as e:
            self.service.add_notification(
                make_datetime(),
                "Invalid regex",
                "The regex pattern is invalid: %s" % str(e))
            self.redirect(fallback_page)
            return

        # Update the score type parameters
        params = dataset.score_type_parameters
        if not isinstance(params, list) or subtask_index >= len(params):
            self.service.add_notification(
                make_datetime(),
                "Invalid subtask",
                "Subtask index %d is out of range." % subtask_index)
            self.redirect(fallback_page)
            return

        # Check that the current parameter uses regex (string), not count (int)
        if len(params[subtask_index]) < 2 or not isinstance(params[subtask_index][1], str):
            self.service.add_notification(
                make_datetime(),
                "Cannot update regex",
                "This subtask uses testcase count, not regex pattern.")
            self.redirect(fallback_page)
            return

        # Create a new list to trigger SQLAlchemy change detection
        new_params = [list(p) for p in params]
        new_params[subtask_index][1] = new_regex
        dataset.score_type_parameters = new_params

        if self.try_commit():
            self.service.add_notification(
                make_datetime(),
                "Regex updated",
                "Subtask %d regex updated to: %s" % (subtask_index, new_regex))

            # Check if re-scoring was requested
            rescore = self.get_argument("rescore", "")
            if rescore:
                # Invalidate all submissions (including model solutions)
                self.service.scoring_service.invalidate_submission(
                    dataset_id=dataset.id
                )
                self.service.add_notification(
                    make_datetime(),
                    "Re-scoring triggered",
                    "Re-scoring has been triggered for all submissions.",
                )

        self.redirect(fallback_page)


class UpdateSubtaskNameHandler(BaseHandler):
    """Update the name for a subtask in the score type parameters."""

    @require_permission(BaseHandler.PERMISSION_ALL)
    def post(self, dataset_id, subtask_index):
        dataset = self.safe_get_item(Dataset, dataset_id)
        subtask_index = int(subtask_index)

        # The page that submitted this form (either task page or subtask details).
        referer = self.request.headers.get("Referer")
        if referer:
            parsed = urlsplit(referer)
            # Extract the path component
            path = parsed.path or ""
            # Accept only safe paths: must start with "/" but not "//"
            # to prevent protocol-relative redirects like "//attacker.tld"
            if path.startswith("/") and not path.startswith("//"):
                referer = path
            else:
                referer = None
        fallback_page = referer or self.url(
            "dataset", dataset_id, "subtask", subtask_index, "details"
        )

        new_name = self.get_argument("name", "").strip()
        if not new_name:
            self.service.add_notification(
                make_datetime(),
                "Invalid name",
                "Subtask name cannot be empty.")
            self.redirect(fallback_page)
            return

        params = dataset.score_type_parameters
        if not isinstance(params, list) or subtask_index >= len(params):
            self.service.add_notification(
                make_datetime(),
                "Invalid subtask",
                "Subtask index %d is out of range." % subtask_index)
            self.redirect(fallback_page)
            return

        # Create a new list to trigger SQLAlchemy change detection and ensure space for the name
        new_params = [list(p) for p in params]
        while len(new_params[subtask_index]) < 3:
            new_params[subtask_index].append(None)
        new_params[subtask_index][2] = new_name
        dataset.score_type_parameters = new_params

        if self.try_commit():
            self.service.add_notification(
                make_datetime(),
                "Subtask name updated",
                "Subtask %d name set to: %s" % (subtask_index, new_name))

        self.redirect(fallback_page)


class ReorderSubtasksHandler(BaseHandler):
    """Reorder subtasks by permuting the score_type_parameters list and
    reassigning subtask_validator indices accordingly.

    Expects a JSON body with ``order``: a list of old subtask indices in the
    desired new order.  For example ``[2, 0, 1]`` means the subtask that was
    previously at index 2 should become the first subtask, etc.

    The handler:
    1. Permutes ``score_type_parameters`` (scores + regex) to match the new order.
    2. Reassigns ``subtask_index`` on every ``SubtaskValidator`` so each
       validator keeps following the same score-parameter row.
    """

    def _validate_reorder_request(self, dataset):
        """Parse and validate a reorder request.

        Returns (order, None) on success or (None, error_message) on failure.
        """
        try:
            body = json.loads(self.request.body)
            order = body["order"]
        except (json.JSONDecodeError, KeyError, TypeError):
            return None, "Invalid request body. Expected JSON with 'order' list."

        params = dataset.score_type_parameters
        if not isinstance(params, list):
            return None, "Score type parameters are not a list."

        n = len(params)
        if (not isinstance(order, list)
                or len(order) != n
                or set(order) != set(range(n))):
            return None, "Order must be a permutation of [0..%d]." % (n - 1)

        return order, None

    @require_permission(BaseHandler.PERMISSION_ALL)
    def post(self, dataset_id):
        dataset = self.safe_get_item(Dataset, dataset_id)

        order, error = self._validate_reorder_request(dataset)
        if error:
            self.set_status(400)
            self.write({"error": error})
            return

        n = len(dataset.score_type_parameters)

        # 1. Permute score_type_parameters
        new_params = [list(dataset.score_type_parameters[old_idx]) for old_idx in order]
        dataset.score_type_parameters = new_params

        # 2. Reassign subtask_validator indices.
        # Build a mapping: old_index -> new_index
        old_to_new = {old_idx: new_idx for new_idx, old_idx in enumerate(order)}

        # Cancel only validators whose index will actually change
        for idx, v in dataset.subtask_validators.items():
            if old_to_new.get(idx) != idx:
                cancel_validator(v.id)

        # We need to update subtask_index on each validator.
        # Because of the UNIQUE(dataset_id, subtask_index) constraint,
        # use a two-phase approach: first move to temporary large-positive
        # indices, then to final indices.  We cannot use negative indices
        # because the DB has CheckConstraint("subtask_index >= 0").
        validators_to_move = []
        for old_idx, validator in list(dataset.subtask_validators.items()):
            new_idx = old_to_new.get(old_idx)
            if new_idx is not None and new_idx != old_idx:
                validators_to_move.append((validator, old_idx, new_idx))

        if validators_to_move:
            # Phase 1: Move to temporary large-positive indices
            for validator, old_idx, new_idx in validators_to_move:
                del dataset.subtask_validators[old_idx]
                temp_idx = n + new_idx + 1000  # Large positive to avoid collision
                validator.subtask_index = temp_idx
                dataset.subtask_validators[temp_idx] = validator

            self.sql_session.flush()

            # Phase 2: Move to final indices
            for validator, _old_idx, new_idx in validators_to_move:
                temp_idx = n + new_idx + 1000
                del dataset.subtask_validators[temp_idx]
                validator.subtask_index = new_idx
                dataset.subtask_validators[new_idx] = validator

            self.sql_session.flush()

        if self.try_commit():
            self.write({"success": True})
        else:
            self.set_status(500)
            self.write({"error": "Failed to save changes."})


class RerunSubtaskValidatorsHandler(BaseHandler):
    """Rerun a dataset's validators or one validator on all tests or just errors."""
    @require_permission(BaseHandler.PERMISSION_ALL)
    def post(self, dataset_id, validator_id=None, scope="all"):
        dataset_id = int(dataset_id)
        dataset = self.safe_get_item(Dataset, dataset_id)
        fallback_page = self.url("task", dataset.task_id)
        testcases = dataset.testcases.values()

        if validator_id is None:
            validators = dataset.subtask_validators.values()
        else:
            validator = self.safe_get_item(SubtaskValidator, validator_id)
            if validator.dataset_id != dataset.id:
                raise tornado.web.HTTPError(404)
            validators = [validator]
            if self.get_argument("return_to", None) == "details":
                fallback_page = self.url(
                    "dataset", dataset_id, "subtask", validator.subtask_index, "details")
            if is_validator_running(validator.id):
                self.redirect(fallback_page)
                return
            if scope == "errors":
                error_ids = validator.error_testcase_ids
                testcases = [tc for tc in testcases if tc.id in error_ids]
                if not testcases:
                    self.service.add_notification(
                        make_datetime(), "No errors to retry",
                        "This validator has no execution errors.")
                    self.redirect(fallback_page)
                    return

        if not validators:
            self.service.add_notification(
                make_datetime(),
                "No validators",
                "No subtask validators found for this dataset.")
            self.redirect(fallback_page)
            return

        # Collect testcase data once (shared by all validators)
        testcase_data = [{"id": tc.id, "input": tc.input, "output": tc.output}
                         for tc in testcases]

        # Run each validator that has an executable
        validators_started = 0
        already_running = False
        for v in validators:
            if v.executable_digest is not None:
                if run_validator_in_background(
                    self.service,
                    self.service.file_cacher,
                    v.id,
                    dataset_id,
                    v.filename,
                    v.executable_digest,
                    v.subtask_index,
                    testcase_data,
                    send_notification=True,
                    cancel_existing=validator_id is None,
                ):
                    validators_started += 1
                else:
                    already_running = True

        if validators_started == 0:
            if not already_running:
                self.service.add_notification(
                    make_datetime(),
                    "No validators to run",
                    "No validators have been compiled successfully.")
            self.redirect(fallback_page)
            return

        self.service.add_notification(
            make_datetime(), "Validation started",
            "Running %d validator%s on %d testcase%s in the background." % (
                validators_started, "" if validators_started == 1 else "s",
                len(testcase_data), "" if len(testcase_data) == 1 else "s"))
        self.redirect(fallback_page)
