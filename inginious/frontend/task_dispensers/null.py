# -*- coding: utf-8 -*-
#
# This file is part of INGInious. See the LICENSE and the COPYRIGHTS files for
# more information about the licensing of this file.
from collections import OrderedDict

from flask import render_template
from inginious.frontend.accessible_time import AccessibleTime
from inginious.frontend.task_dispensers import TaskDispenser
from inginious.frontend.task_dispensers.util import SubmissionStorage, EvaluationMode, GroupSubmission, SubmissionLimit


class NullTaskDispenser(TaskDispenser):
    """ Fallback task dispenser used when the course task dispenser cannot be loaded: no task is accessible """

    def __init__(self, task_list_func, dispenser_data, course_id, error):
        TaskDispenser.__init__(self, task_list_func, dispenser_data, course_id)
        self._error = error

    @classmethod
    def get_id(cls):
        return "null"

    @classmethod
    def get_name(cls, language):
        return _("Invalid task dispenser")

    def get_no_stored_submissions(self, taskid):
        return SubmissionStorage.default

    def get_evaluation_mode(self, taskid):
        return EvaluationMode.default

    def get_group_submission(self, taskid):
        return GroupSubmission.default

    def get_submission_limit(self, taskid):
        return SubmissionLimit.default

    def get_categories(self, taskid):
        return []

    def get_all_categories(self):
        return set()

    def get_course_grades(self, user_tasks, usernames):
        return {username: 0 for username in usernames}

    def get_accessibilities(self, taskids, usernames):
        return {username: {taskid: AccessibleTime(False) for taskid in taskids} for username in usernames}

    def get_dispenser_data(self):
        return self._dispenser_data

    def get_ordered_tasks(self):
        return OrderedDict()

    def check_dispenser_data(self, dispenser_data):
        return None, _("The task dispenser could not be loaded.")

    def render_edit(self, course, task_data, task_errors):
        return render_template("task_dispensers/null.html", error=self._error)

    def render(self, course, tasks_data, tag_list, username):
        return render_template("task_dispensers/null.html", error=None)
