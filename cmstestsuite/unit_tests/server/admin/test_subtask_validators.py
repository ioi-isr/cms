"""Exercise validator reruns through the admin routes and result store."""

import unittest
from unittest.mock import Mock, patch
from urllib.parse import urljoin

import gevent
from bs4 import BeautifulSoup
from werkzeug.test import Client
from werkzeug.wrappers import Response

from cms.db import Admin, SubtaskValidationResult, SubtaskValidator
from cms.grading import subtask_validation
from cms.server.admin.handlers import HANDLERS, subtask_validators
from cms.server.admin.jinja2_toolbox import AWS_ENVIRONMENT
from cmstestsuite.unit_tests.databasemixin import DatabaseMixin
from cmstestsuite.unit_tests.testidgenerator import unique_digest, unique_unicode_id
from tornado.wsgi import WSGIApplication


class TestSubtaskValidators(DatabaseMixin, unittest.TestCase):
    def setUp(self):
        super().setUp()
        self.admin = Admin(name="Admin", username=unique_unicode_id(),
                           authentication="", permission_all=True)
        self.session.add(self.admin)
        self.dataset = self.add_dataset(
            task_type="Batch", task_type_parameters=["alone", ["", ""], "diff"],
            score_type="GroupMin", score_type_parameters=[[50, "main.*"], [50, "other"]])
        self.dataset.task.active_dataset = self.dataset
        self.validator, self.other = [
            SubtaskValidator(dataset=self.dataset, subtask_index=i, filename="check.cpp",
                             digest=unique_digest(), executable_digest=unique_digest())
            for i in range(2)]
        for name, status in [("main1", "ok"), ("main2", "nonzero return"),
                             ("main3", "sandbox error"), ("other", "timeout")]:
            tc = self.add_testcase(self.dataset, codename=name)
            SubtaskValidationResult(validator=self.validator, testcase=tc,
                                    passed=status == "ok", exit_status=status)
        SubtaskValidationResult(validator=self.other, testcase=self.dataset.testcases["main3"],
                                passed=False, exit_status="ok", exit_code=1)
        self.add_testcase(self.dataset, codename="main4")
        self.session.commit()

        app = WSGIApplication(HANDLERS)
        app.service = Mock(jinja2_environment=AWS_ENVIRONMENT)
        app.service.auth_handler.admin_id = self.admin.id
        self.client = Client(app, Response)
        self.path = f"/dataset/{self.dataset.id}/validator/{self.validator.id}/rerun"
        self.details = f"/dataset/{self.dataset.id}/subtask/0/details"

    def test_retry_errors_preserves_completed_results(self):
        cases = self.dataset.testcases
        retry_ids = {cases["main3"].id, cases["other"].id}
        kept = {r.id for r in self.validator.validation_results
                if r.testcase_id not in retry_ids}
        other_result_id = self.other.validation_results[0].id
        with patch.object(subtask_validation, "_run_validator") as run:
            run.return_value = [dict(testcase_id=i, passed=True, exit_status="ok", stderr=None)
                                for i in retry_ids]
            response = self.client.post(self.path + "/errors", data={"return_to": "details"})
            gevent.joinall(list(subtask_validation._running_validations.values()),
                           timeout=5, raise_error=True)
            self.assertEqual(urljoin(self.path + "/errors", response.location), self.details)
            run.assert_called_once()
            self.assertEqual({tc["id"] for tc in run.call_args.args[-1]}, retry_ids)

        self.session.expire_all()
        results = self.validator.validation_results
        self.assertEqual(len(results), 4)
        self.assertTrue(kept <= {r.id for r in results})
        self.assertTrue(all(r.passed for r in results if r.testcase_id in retry_ids))
        self.assertEqual(self.other.validation_results[0].id, other_result_id)
        with patch.object(subtask_validators, "run_validator_in_background") as start:
            self.assertEqual(self.client.post(self.path + "/errors").status_code, 302)
            start.assert_not_called()

    @patch.object(subtask_validators, "run_validator_in_background")
    def test_full_rerun_and_dataset_rerun(self, start):
        self.assertEqual(self.client.post(self.path + "/all").status_code, 302)
        start.assert_called_once()
        args = start.call_args.args
        self.assertEqual(args[2], self.validator.id)
        self.assertEqual(args[5], self.validator.executable_digest)
        self.assertEqual({tc["id"] for tc in args[7]},
                         {tc.id for tc in self.dataset.testcases.values()})
        start.reset_mock()
        self.client.post(f"/dataset/{self.dataset.id}/validators/rerun")
        self.assertEqual({c.args[2] for c in start.call_args_list},
                         {self.validator.id, self.other.id})

    @patch.object(subtask_validators, "run_validator_in_background")
    def test_mismatched_dataset_busy_or_uncompiled_validator(self, start):
        other_dataset = self.add_dataset()
        self.session.commit()
        wrong = f"/dataset/{other_dataset.id}/validator/{self.validator.id}/rerun/all"
        self.assertEqual(self.client.post(wrong).status_code, 404)
        with patch.object(subtask_validators, "is_validator_running", return_value=True):
            self.assertEqual(self.client.post(self.path + "/errors").status_code, 302)
        self.validator.executable_digest = None
        self.session.commit()
        self.assertEqual(self.client.post(self.path + "/all").status_code, 302)
        start.assert_not_called()

    def test_controls_and_permissions(self):
        other_path = f"/dataset/{self.dataset.id}/validator/{self.other.id}/rerun"
        for page in (f"/task/{self.dataset.task_id}", self.details):
            html = BeautifulSoup(self.client.get(page).data, "html.parser")
            buttons = html.select('button[formaction*="/rerun/"]')
            actions = {urljoin(page, b["formaction"]) for b in buttons}
            expected = {self.path + "/all", self.path + "/errors"}
            if page != self.details:
                expected.add(other_path + "/all")
            self.assertEqual(actions, expected)

        self.admin.permission_all = False
        self.session.commit()
        self.assertNotIn(b"/rerun/", self.client.get(self.details).data)
        self.assertEqual(self.client.post(self.path + "/errors").status_code, 403)
