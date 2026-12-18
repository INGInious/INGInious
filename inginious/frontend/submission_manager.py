# -*- coding: utf-8 -*-
#
# This file is part of INGInious. See the LICENSE and the COPYRIGHTS files for
# more information about the licensing of this file.

""" Manages submissions """
import io
import logging
import os.path
import tarfile
import tempfile
import time
import flask

from flask import session
from typing import Dict, List, Optional
from datetime import datetime, timezone
from pymongo.errors import DocumentTooLarge
from werkzeug.exceptions import Forbidden
from bson.objectid import ObjectId

from inginious.common import custom_yaml
from inginious.common.base import id_checker
from inginious.frontend.parsable_text import ParsableText
from inginious.frontend.plugins import plugin_manager
from inginious.frontend.models import UserTask, User, Submission, Group, Audience
from inginious.frontend.task_dispensers.null import NullTaskDispenser


def _validate_list(list_of_ids):
    """ Prevent MongoDB injections by verifying arrays sent to it """
    for i in list_of_ids:
        if not id_checker(i):
            raise Forbidden(description=_("List not valid."))


class WebAppSubmissionManager:
    """ Manages submissions. Communicates with the database and the client. """

    def __init__(self, client, user_manager, lti_score_publishers):
        """
        :type client: inginious.client.client.AbstractClient
        :type user_manager: inginious.frontend.user_manager.UserManager
        :return:
        """
        self._client = client
        self._user_manager = user_manager
        self._logger = logging.getLogger("inginious.webapp.submissions")
        self._lti_score_publishers = lti_score_publishers

        # Updates the submissions that are waiting with the status error, as the server restarted
        Submission.objects(status="waiting").update(
            status='error', grade=0.0, text='Internal error. Server restarted', unset__jobid=True
        )

    def _job_done_callback(self, submissionid, course, task, result, grade, problems, tests, custom, state, archive, stdout,
                           stderr, task_dispenser, newsub=True):
        """ Callback called by Client when a job is done. Updates the submission in the database with the data returned after the completion of the
        job """
        submission = self.get_submission(submissionid)

        if archive:
            submission.archive.put(archive)
            submission.save()

        update_query = {
            "status": ("done" if result[0] == "success" or result[0] == "failed" else "error"),
            # error only if error was made by INGInious
            "result": result[0],
            "grade": grade,
            "text": result[1],
            "tests": tests,
            "problems": problems,
            "custom": custom,
            "state": state,
            "stdout": stdout,
            "stderr": stderr
        }

        unset_obj = {
            "unset__jobid": "",  "unset__ssh_host": "", "unset__ssh_port": "",
            "unset__ssh_user": "", "unset__ssh_password": ""
        }

        update_query.update(unset_obj)

        # Save submission to database
        try:
            submission = Submission.objects(id=submissionid).modify(**update_query, new=True)
            for username in submission["username"]:
                self._user_manager.update_user_stats(username, task, submission, result[0], grade, state, newsub, task_dispenser)
        # Check for size as it also takes the MongoDB command into consideration
        except DocumentTooLarge:
            update_query = {"status": "error", "text": _("Maximum submission size exceeded. Check feedback, stdout, stderr and state."), "grade": 0.0}
            update_query.update(unset_obj)
            submission = Submission.objects(id=submissionid).modify(**update_query, new=True)

        plugin_manager.call_hook("submission_done", submission=submission, archive=archive, newsub=newsub)

        if "lti_version" in submission:
            lti_score_publisher = self._lti_score_publishers.get(submission["lti_version"], None)
            if lti_score_publisher:
                lti_score_publisher.add(submission)

    def _before_submission_insertion(self, course, task, inputdata, debug, obj, username, lti_info=None):
        """
        Called before any new submission is inserted into the database. Allows you to modify obj, the new document that will be inserted into the
        database. Should be overridden in subclasses.

        :param task: Task related to the submission
        :param inputdata: input of the student
        :param debug: True, False or "ssh". See add_job.
        :param obj: the new document that will be inserted
        :param lti_info: dict with the LTI "version" and "message_launch_id" of the submission, or None
        """
        is_group_task =course.get_task_dispenser().get_group_submission(task.get_id())

        if is_group_task and not self._user_manager.has_staff_rights_on_course(course, username):
            group = Group.objects.get(courseid=course.get_id(), students=username)
            obj.update({"username": group["students"]})
        else:
            obj.update({"username": [username]})

        if lti_info is not None and course.lti_send_back_grade():
            lti_score_publisher = self._lti_score_publishers.get(lti_info["version"], None)
            if lti_score_publisher:
                obj.update({"lti_version": lti_info["version"]})
                lti_score_publisher.tag_submission(obj, lti_info)

        # If we are submitting for a group, send the group (user list joined with ",") as username
        if "group" not in [p.get_id() for p in task.get_problems()]:  # do not overwrite
            if is_group_task and not self._user_manager.has_staff_rights_on_course(course, username):
                group = Group.objects.get(courseid=course.get_id(), students=username)
                users = User.objects(username__in=group["students"])
                inputdata["@username"] = ','.join(group["students"])
                inputdata["@email"] = ','.join([user["email"] for user in users])

    def _after_submission_insertion(self, course, task, inputdata, debug, submission, submissionid, task_dispenser, username):
        """
                Called after any new submission is inserted into the database, but before starting the job.  Should be overridden in subclasses.
                :param task: Task related to the submission
                :param inputdata: input of the student
                :param debug: True, False or "ssh". See add_job.
                :param submission: the new document that was inserted (do not contain _id)
                :param submissionid: submission id of the submission
                """

        return self._delete_exceeding_submissions(username, course, task, task_dispenser)

    def replay_job(self, course, task, submission, task_dispenser, copy=False, debug=False):
        """
        Replay a submission: add the same job in the queue, keeping submission id, submission date and input data
        :param submission: Submission to replay
        :param copy: If copy is true, the submission will be copied to admin submissions before replay
        :param debug: If debug is true, more debug data will be saved
        """
        if not session.loggedin:
            raise Exception("A user must be logged in to submit an object")

        # Replaying in place would recompute student grades with the null dispenser settings
        if not copy and isinstance(task_dispenser, NullTaskDispenser):
            raise Exception(_("Submissions cannot be replayed while the task dispenser of this course cannot be loaded."))

        inputdata = submission.get_input()
        username = session.username

        if not copy:
            submissionid = submission.id

            # Clean the submission document in db
            unset_query = {
                "unset__result": True, "unset__grade": True, "unset__text": True, "unset__tests": True,
                "unset__problems": True, "unset__archive": True, "unset__state": True, "unset__custom": True
            }

            Submission.objects(id=submissionid).update(status="waiting", **unset_query)

            # Delete the archive file only once it is no longer referenced. The update above only modifies the
            # database: the in-memory submission.archive still holds the GridFS id of the file to delete.
            if submission.archive:
                submission.archive.delete()

        else:
            submission = Submission(username=[username], courseid=course.get_id(), taskid=task.get_id(),
                                    submitted_on=datetime.now().astimezone(), status="waiting",
                                    user_ip=flask.request.remote_addr)

            # Update metadata
            my_user_task = UserTask.objects(courseid=course.get_id(), taskid=task.get_id(), username=username).only("tried").get()
            tried_count = my_user_task.tried
            inputdata["@attempts"] = str(tried_count + 1)
            inputdata["@username"] = username
            inputdata["@email"] = session.email
            inputdata["@lang"] = session.language

            submission.set_input(inputdata)
            submissionid = submission.save().id

        # Don't enable ssh debug
        ssh_callback = lambda host, port, user, password: self._handle_ssh_callback(submissionid, host, port, user, password)
        job_info = {"course": course, "task": task, "environment_type": task.get_environment_type(), "environment": task.get_environment_id()}

        jobid = self._client.new_job(1, job_info, inputdata,
                                     (lambda result, grade, problems, tests, custom, state, archive, stdout, stderr:
                                      self._job_done_callback(submissionid, course, task, result, grade, problems, tests,
                                                              custom, state, archive, stdout, stderr, task_dispenser, copy)),
                                     "Frontend - {}".format(submission["username"]), debug, ssh_callback)

        # Callback may have been received, perform atomic operation
        Submission.objects(id=submissionid).update(jobid=jobid, last_replay=datetime.now().astimezone())

        if not copy:
            self._logger.info("Replaying submission %s - %s - %s - %s", submission["username"], submission["courseid"],
                              submission["taskid"], submissionid)
        else:
            self._logger.info("Copying submission %s - %s - %s - %s as %s", submission["username"],
                              submission["courseid"],
                              submission["taskid"], submissionid, session.username)

    def get_available_environments(self) -> Dict[str, List[str]]:
        """:return a list of available environments """
        return self._client.get_available_environments()

    def get_submissions_mongo_filter(self, course,
                               only_tasks=None, only_tasks_with_categories=None,
                               only_users=None, only_audiences=None,
                               with_tags=None,
                               grade_between=None, submit_time_between=None,
                               keep_only_evaluation_submissions=False,
                               keep_only_crashes=False):
        """
        All the parameters (excluding course, sort_by and keep_only_evaluation_submissions) can be None.
        If that is the case, they are ignored.

        :param course: the course
        :param only_tasks: a list of task ids. Only submissions on these tasks will be loaded.
        :param only_tasks_with_categories: keep only tasks that have a least one category in common with this list
        :param only_users: a list of usernames. Only submissions from these users will be loaded.
        :param only_audiences: a list of audience ids. Only submissions from users in these will be loaded
        :param with_tags: a list of tags in the form [(tagid, present)], where present is a boolean indicating
               whether the tag MUST be present or MUST NOT be present. If you don't mind if a tag is present or not,
               just do not put it in the list.
        :param grade_between: a tuple of two floating point number or None ([0.0, None], [None, 0.0] or [None, None])
               that indicates bounds on the grade of the retrieved submissions
        :param submit_time_between: a tuple of two dates or None ([datetime, None], [None, datetime] or [None, None])
               that indicates bounds on the submission time of the submission. Format: "%Y-%m-%d %H:%M:%S"
        :param keep_only_evaluation_submissions: True to keep only submissions that are counting for the evaluation
        :param keep_only_crashes: True to keep only submissions that timed out or crashed
        :param sort_by: a tuple (sort_column, ascending) where sort_column is in ["submitted_on", "username", "grade", "taskid"]
               and ascending is either True or False.
        :param limit: an integer representing the maximum number of submission to list.
        :return: the filter for the mongoDB search.
        """

        # Create the filter for the query. base_filter is used to also filter the collection user_tasks.
        base_filter = {"courseid": course.get_id()}
        filter = {}

        # Tasks (with categories)
        if only_tasks and not only_tasks_with_categories:
            _validate_list(only_tasks)
            base_filter["taskid__in"] = only_tasks
        elif only_tasks_with_categories:
            only_tasks_with_categories = set(only_tasks_with_categories)
            more_tasks = {taskid for taskid, task in course.get_tasks().items() if
                          only_tasks_with_categories.intersection(course.get_task_dispenser().get_categories(taskid))}
            if only_tasks:
                _validate_list(only_tasks)
                more_tasks.intersection_update(only_tasks)
            base_filter["taskid__in"] = list(more_tasks)

        # Users/audiences
        if only_users and not only_audiences:
            _validate_list(only_users)
            base_filter["username__in"] = only_users
        elif only_audiences:
            list_audience_id = [ObjectId(o) for o in only_audiences]
            students = set()
            for audience in Audience.objects(id__in=list_audience_id):
                students.update(audience["students"])
            if only_users:  # do the intersection
                _validate_list(only_users)
                students.intersection_update(only_users)
            base_filter["username__in"] = list(students)

        # Tags
        for tag_id, should_be_present in with_tags or []:
            if id_checker(tag_id):
                filter["tests." + tag_id + "__in"] = [None, False] if not should_be_present else [True]

        # Grades
        if grade_between and grade_between[0] is not None:
            filter["grade__gte"] = float(grade_between[0])
        if grade_between and grade_between[1] is not None:
            filter["grade__lte"] = float(grade_between[1])

        # Submit time
        if submit_time_between and submit_time_between[0] is not None:
            filter["submitted_on__gte"] = datetime.fromisoformat(submit_time_between[0])
        if submit_time_between and submit_time_between[1] is not None:
            filter["submitted_on__lte"] = datetime.fromisoformat(submit_time_between[1])

        # Only crashed or timed-out submissions
        if keep_only_crashes:
            filter["result__in"] = ["crash", "timeout"]

        # Only evaluation submissions
        user_tasks = UserTask.objects(**base_filter)
        best_submissions_list = {user_task.submissionid for user_task in user_tasks if
                                 user_task.submissionid is not None}

        if keep_only_evaluation_submissions:
            filter["id__in"] = list(best_submissions_list)

        filter.update(base_filter)

        return filter, best_submissions_list

    def get_selected_submissions_queryset(self, course,
                                          only_tasks=None, only_tasks_with_categories=None,
                                          only_users=None, only_audiences=None,
                                          with_tags=None,
                                          grade_between=None, submit_time_between=None,
                                          keep_only_evaluation_submissions=False,
                                          keep_only_crashes=False,
                                          sort_by=("submitted_on", True)):
        """
        All the parameters (excluding course, sort_by and keep_only_evaluation_submissions) can be None.
        If that is the case, they are ignored.

        :param course: the course
        :param only_tasks: a list of task ids. Only submissions on these tasks will be loaded.
        :param only_tasks_with_categories: keep only tasks that have a least one category in common with this list
        :param only_users: a list of usernames. Only submissions from these users will be loaded.
        :param only_audiences: a list of audience ids. Only submissions from users in these will be loaded
        :param with_tags: a list of tags in the form [(tagid, present)], where present is a boolean indicating
               whether the tag MUST be present or MUST NOT be present. If you don't mind if a tag is present or not,
               just do not put it in the list.
        :param grade_between: a tuple of two floating point number or None ([0.0, None], [None, 0.0] or [None, None])
               that indicates bounds on the grade of the retrieved submissions
        :param submit_time_between: a tuple of two dates or None ([datetime, None], [None, datetime] or [None, None])
               that indicates bounds on the submission time of the submission. Format: "%Y-%m-%d %H:%M:%S"
        :param keep_only_evaluation_submissions: True to keep only submissions that are counting for the evaluation
        :param keep_only_crashes: True to keep only submissions that timed out or crashed
        :param sort_by: a tuple (sort_column, ascending) where sort_column is in ["submitted_on", "username", "grade", "taskid"]
               and ascending is either True or False.
        :return: a tuple (queryset, best_submissions_list), best_submissions_list being a list of submission ids that are the evaluated submissions for each user-task pair.
        """

        filter, best_submissions_list = self.get_submissions_mongo_filter(course, only_tasks=only_tasks,
                                                               only_tasks_with_categories=only_tasks_with_categories,
                                                               only_users=only_users,
                                                               only_audiences=only_audiences, with_tags=with_tags,
                                                               grade_between=grade_between,
                                                               submit_time_between=submit_time_between,
                                                               keep_only_evaluation_submissions=keep_only_evaluation_submissions,
                                                               keep_only_crashes=keep_only_crashes)

        submissions = Submission.objects(**filter)

        if sort_by[0] not in ["submitted_on", "username", "grade", "taskid"]:
            sort_by[0] = "submitted_on"
        submissions = submissions.order_by(("" if sort_by[1] else "-") + sort_by[0])

        return submissions, best_submissions_list

    def get_selected_submissions(self, course,
                                 only_tasks=None, only_tasks_with_categories=None,
                                 only_users=None, only_audiences=None,
                                 with_tags=None,
                                 grade_between=None, submit_time_between=None,
                                 keep_only_evaluation_submissions=False,
                                 keep_only_crashes=False,
                                 sort_by=("submitted_on", True),
                                 limit=None, skip=None):
        """
        Wrapper around get_selected_submissions_queryset that transforms the queryset into a list
        of dicts and marks best (evaluated) submissions. Also handles limit and skip parameters.

        See get_selected_submissions_queryset for parameter descriptions.
        :param limit: an integer representing the maximum number of submission to list.
        :param skip: an integer representing the number of submission to skip.

        :return: a list of submissions (as dicts) filling the criterias given, or a tuple containing that list plus the total
        number of submissions (ignoring limit and skip) if limit is set.
        """

        result = self.get_selected_submissions_queryset(
            course, only_tasks=only_tasks,
            only_tasks_with_categories=only_tasks_with_categories,
            only_users=only_users,
            only_audiences=only_audiences, with_tags=with_tags,
            grade_between=grade_between,
            submit_time_between=submit_time_between,
            keep_only_evaluation_submissions=keep_only_evaluation_submissions,
            keep_only_crashes=keep_only_crashes,
            sort_by=sort_by)

        submissions, best_submissions_list = result

        submissions_count = submissions.count()
        if skip is not None and skip < submissions_count:
            submissions = submissions.skip(skip)
        if limit is not None:
            submissions = submissions.limit(limit)

        out = list(submissions)
        for s in out:
            s.best = s.id in best_submissions_list

        if limit is not None:
            return out, submissions_count
        else:
            return out

    def get_submission(self, submissionid, as_username: Optional[str] = None) -> Optional[Submission]:
        """
        Get a submission from the database.
        :param submissionid: the submission id
        :type submissionid: str
        :param as_username: if not None, check if the user is the owner of the submission or has staff rights on the course
        :type as_username: str or None
        """
        sub = Submission.objects.get(id=submissionid)
        if as_username is not None and not self.user_is_submission_owner(sub, as_username):
            return None
        return sub

    def add_job(self, course, task, inputdata, task_dispenser, username, debug=False, lti_info=None):
        """
        Add a job in the queue and returns a submission id.
        :param task:  Task instance
        :type task: inginious.frontend.tasks.Task
        :param inputdata: the input as a dictionary
        :type inputdata: dict
        :param debug: If debug is true, more debug data will be saved
        :type debug: bool or string
        :param lti_info: dict with the LTI "version" and "message_launch_id" used to tag the submission, or None
        :returns: the new submission id and the removed submission id
        """

        # Prevent student from submitting several submissions together
        waiting_submission = Submission.objects(
            courseid=course.get_id(), taskid=task.get_id(), username=username, status="waiting"
        ).first()
        user = User.objects.get(username=username)

        if waiting_submission:
            raise Exception("A submission is already pending for this task!")

        obj = {
            "courseid": course.get_id(),
            "taskid": task.get_id(),
            "status": "waiting",
            "submitted_on": datetime.now(tz=timezone.utc),
            "username": [username],
            "user_ip": flask.request.remote_addr
        }

        # Send additional data to the client in inputdata. For now, the username and the language. New fields can be added with the
        # new_submission hook
        inputdata["@username"] = username
        inputdata["@email"] = user.email
        inputdata["@lang"] = user.language
        inputdata["@time"] = str(obj["submitted_on"])

        my_user_task = UserTask.objects.get(courseid=course.get_id(), taskid=task.get_id(), username=username)
        inputdata["@attempts"] = str(my_user_task.tried + 1)
        inputdata["@random"] = list(my_user_task.random)
        inputdata["@state"] = my_user_task.state

        plugin_manager.call_hook("new_submission", submission=obj, inputdata=inputdata)

        self._before_submission_insertion(course, task, inputdata, debug, obj, username, lti_info)

        submission = Submission(**obj)
        submission.set_input(inputdata)
        submissionid = submission.save().id
        to_remove = self._after_submission_insertion(course, task, inputdata, debug, obj, submissionid, task_dispenser, username)

        ssh_callback = lambda host, port, user, password: self._handle_ssh_callback(submissionid, host, port, user, password)
        job_info = {"course": course, "task": task, "environment_type": task.get_environment_type(), "environment": task.get_environment_id()}

        jobid = self._client.new_job(0, job_info, inputdata,
                                     (lambda result, grade, problems, tests, custom, state, archive, stdout, stderr:
                                      self._job_done_callback(submissionid, course, task, result, grade, problems, tests,
                                                              custom, state, archive, stdout, stderr, task_dispenser, True)),
                                     "Frontend - {}".format(username), debug, ssh_callback)

        # Submission may already have been modified by callback,
        Submission.objects(id=submissionid).update(jobid=jobid)

        self._logger.info("New submission from %s - %s - %s/%s - %s", username,
                          user.email, course.get_id(), task.get_id(), flask.request.remote_addr)

        return submissionid, to_remove

    def _delete_exceeding_submissions(self, username, course, task, task_dispenser):
        """ Deletes exceeding submissions from the database, to keep the database relatively small """
        max_submissions = task_dispenser.get_no_stored_submissions(task.get_id())
        if max_submissions <= 0:
            return []

        tasks = list(Submission.objects(
            username=username, courseid=course.get_id(), taskid=task.get_id()
        ).only( "id", "status", "result", "grade", "submitted_on").order_by("-submitted_on"))

        # List the entries to keep
        to_keep = set([])

        # Keep the current evaluation submission
        user_task = UserTask.objects.get(courseid=course.get_id(), taskid=task.get_id(), username=username)
        if user_task.submissionid:
            to_keep.add(user_task.submissionid)

        # Keep running submissions
        for val in tasks:
            if val.status == "waiting":
                to_keep.add(val.id)

        # Fill the remaining slots with most recent submissions
        for val in tasks:
            if len(to_keep) < max_submissions:
                to_keep.add(val.id)

        to_delete = {val.id for val in tasks}.difference(to_keep)
        for submission in Submission.objects(id__in=to_delete):
            submission.delete()  # also deletes the GridFS input and archive

        return list(map(str, to_delete))

    def get_input_from_submission(self, submission, only_input=False):
        """
            Get the input of a submission. If only_input is False, returns the full submissions with a dictionnary object at the key "input".
            Else, returns only the dictionnary.
        """
        # do not recharge if not needed
        if isinstance(submission["input"], dict):
            return submission["input"] if only_input else submission

        inp = submission.get_input()
        if only_input:
            return inp
        else:
            submission["input"] = inp
            return submission

    def get_feedback_from_submission(self, submission, show_everything=False):
        """
            Get the input of a submission. If only_input is False, returns the full submissions with a dictionnary object at the key "input".
            Else, returns only the dictionnary.

            If show_everything is True, feedback normally hidden is shown.
        """
        submission.text = ParsableText(submission.text, "rst", show_everything).parse()
        for problem in submission.problems:
            if isinstance(submission.problems[problem], str):  # fallback for old-style submissions
                submission.problems[problem] = (
                    submission.result,
                    ParsableText(submission["problems"][problem], "rst", show_everything).parse()
                )
            else:  # new-style submission
                try:
                    submission.problems[problem] = (
                        submission.problems[problem][0],
                        ParsableText(submission.problems[problem][1],"rst", show_everything).parse()
                    )
                except TypeError:
                    self._logger.error(
                        "Something went wrong with provided feedback for submission %s", str(submission.id)
                        )
                    submission.problems[problem] = (
                        'crash',
                        ParsableText(_("Feedback is badly formatted."),"rst", show_everything).parse()
                    )
        return submission

    def kill_running_submission(self, submissionid, as_username):
        """ Attempt to kill the remote job associated with this submission id.
        :param submissionid:
        :param as_username: username of the user asking to kill the job.
        :return: True if the message asking to kill the job was sent, False if an error occurred
        """
        submission = self.get_submission(submissionid, as_username)
        if not submission:
            self._logger.warning("Was asked to kill submission with id %s, but it cannot be found in the database", str(submissionid))
            return False
        if "jobid" not in submission:
            self._logger.warning("Was asked to kill submission with id %s, but it does not seem to be running", str(submissionid))
            return False

        self._client.kill_job(submission["jobid"])
        return True

    def user_is_submission_owner(self, submission, username):
        """ Returns true if the current user is the owner of this jobid, false else """
        return username in submission["username"]

    def get_user_submissions(self, course, task, username):
        """ Get all the user's submissions for a given task """
        cursor = Submission.objects(
            username=username, taskid=task.get_id(), courseid=course.get_id()
        ).order_by("-submitted_on")

        return list(cursor)

    def get_user_last_submissions(self, limit=5, query=None):
        """ Get last submissions of a user """
        if query is None:
            query = {}

        query.update({"username": session.username})

        # Before, submissions were first sorted by submission date, then grouped
        # and then resorted by submission date before limiting. Actually, grouping
        # and pushing, keeping the max date, followed by result filtering is much more
        # efficient
        user_submissions = Submission.objects(**query)

        data = user_submissions.aggregate([
            {"$group": {"_id": {"courseid": "$courseid", "taskid": "$taskid"},
                        "submitted_on": {"$max": "$submitted_on"},
                        "submissions": {"$push": {
                            "_id": "$_id",
                            "result": "$result",
                            "status": "$status",
                            "courseid": "$courseid",
                            "taskid": "$taskid",
                            "submitted_on": "$submitted_on"
                        }},
                        }},
            {"$project": {
                "submitted_on": 1,
                "submissions": {
                    # This could be replaced by $filter if mongo v3.2 is set as dependency
                    "$setDifference": [
                        {"$map": {
                            "input": "$submissions",
                            "as": "submission",
                            "in": {
                                "$cond": [{"$eq": ["$submitted_on", "$$submission.submitted_on"]}, "$$submission",
                                          False]
                            }
                        }},
                        [False]
                    ]
                }
            }},
            {"$sort": {"submitted_on": -1}},
            {"$limit": limit}
        ])

        return [item["submissions"][0] for item in data]

    def get_submission_archive(self, course, submissions, sub_folders, archive_file=None, simplify=False):
        """
        :param course: the course object linked to the submission
        :param submissions: a list of submissions
        :param sub_folders: a list of folders in which to place the submission. For example,
            ["taskid", "submissionid"] place each submission inside a folder taskid/submissionid/ (with taskid replaced
            with the actual task id, the same being true for submissionid). The possible values are:
            - "taskid": replaced by the task id
            - "submissionid": replaced by the submission id
            - "audience": replaced by the name of the audience "audiencedesc_(audienceid)"
            - "group": replaced by the list of username who submitted
            - "username": replaced by the username
            Some of these (like "username" and "audience") are not unique for a submission. If they are multiple answers
            possible, the files are duplicated at multiple locations.

            For example: given a submission #9083081 by the group ["a", "b"], and a sub_folders value of
            ["username", "submissionid"], the archive will contain two folders:
            - a/9083081/
            - b/9083081/
        :return: a file-like object containing a tgz archive of all the submissions
        """

        if "audience" in sub_folders:
            student_audiences = self._user_manager.get_course_audiences_per_student(course)

        def generate_paths(sub, path, remaining_sub_folders):
            if len(remaining_sub_folders) == 0:
                yield path
            elif remaining_sub_folders[0] == "taskid":
                yield from generate_paths(sub, path + [sub['taskid']], remaining_sub_folders[1:])
            elif remaining_sub_folders[0] == "username":
                for username in sub["username"]:
                    yield from generate_paths(sub, path + [username], remaining_sub_folders[1:])
            elif remaining_sub_folders[0] == "audience":
                for username in sub["username"]:
                    if username in student_audiences:
                        for audience in student_audiences[username]:
                            yield from generate_paths(sub, path +
                                                      [(audience["description"] +" (" + str(audience["id"]) + ")").replace(" ", "_")],
                                                      remaining_sub_folders[1:])
                    else:
                        yield from generate_paths(sub, path + ['-'.join(sorted(sub['username']))], remaining_sub_folders[1:])
            elif remaining_sub_folders[0] == "group":
                yield from generate_paths(sub, path + ['-'.join(sorted(sub['username']))], remaining_sub_folders[1:])
            elif remaining_sub_folders[0] == "submissionid":
                yield from generate_paths(sub, path + [str(sub['id'])], remaining_sub_folders[1:])
            elif remaining_sub_folders[0] == "submissiondateid":
                yield from generate_paths(sub, path + [(sub['submitted_on']).isoformat()], remaining_sub_folders[1:])
            else:
                yield from generate_paths(sub, path + [remaining_sub_folders[0]], remaining_sub_folders[1:])

        file_to_put = {}
        for submission in submissions:
            # generate all paths where the submission must belong
            for base_path in generate_paths(submission, [], sub_folders):
                base_path = "/".join(base_path)
                path, i = base_path, 1
                while path in file_to_put:
                    path = base_path + "-" + str(i)
                    i += 1
                file_to_put[path] = submission

        tmpfile = archive_file if archive_file is not None else tempfile.TemporaryFile()
        tar = tarfile.open(fileobj=tmpfile, mode='w:gz')
        error = ""

        # NOTE there is a bit of redundancy here: if a submission is in multiple folder, the file will be reprocessed
        # each time. Not sure optimizing this is necessary.
        for base_path, submission in file_to_put.items():
            try:
                submission_dict = submission.to_mongo().to_dict()
                submission_dict["input"] = self.get_input_from_submission(submission, only_input=True)
                submission_yaml = io.BytesIO(custom_yaml.dump(submission_dict).encode('utf-8'))
                submission_yaml_fname = base_path + '/submission.test'

                # Avoid putting two times the same submission on the same place
                if submission_yaml_fname not in tar.getnames():

                    info = tarfile.TarInfo(name=submission_yaml_fname)
                    info.size = submission_yaml.getbuffer().nbytes
                    info.mtime = time.mktime(submission["submitted_on"].timetuple())

                    # Add file in tar archive
                    tar.addfile(info, fileobj=submission_yaml)

                    # If there is an archive, add it too
                    if submission.archive:
                        subfile = submission['archive']
                        subfile.seek(0)  # the GridFS proxy is cached: rewind if the submission is exported twice
                        subtar = tarfile.open(fileobj=subfile, mode="r:gz")

                        for member in subtar.getmembers():
                            subtarfile = subtar.extractfile(member)
                            member.name = base_path + "/archive/" + member.name
                            tar.addfile(member, subtarfile)

                        subtar.close()
                        subfile.close()

                    # If there files that were uploaded by the student, add them
                    if submission['input'] is not None:
                        for pid, problem in submission.get_input().items():
                            if isinstance(problem, dict) and "filename" in problem:
                                # Get the extension (match extensions with more than one dot too)
                                DOUBLE_EXTENSIONS = ['.tar.gz', '.tar.bz2', '.tar.bz', '.tar.xz']
                                ext = ""
                                if not problem['filename'].endswith(tuple(DOUBLE_EXTENSIONS)):
                                    _, ext = os.path.splitext(problem['filename'])
                                else:
                                    for t_ext in DOUBLE_EXTENSIONS:
                                        if problem['filename'].endswith(t_ext):
                                            ext = t_ext

                                subfile = io.BytesIO(problem['value'])
                                if simplify and (pid + ext) != "submission.test":
                                    taskfname = base_path + '/' + pid + ext
                                else:
                                    taskfname = base_path + '/uploaded_files/' + pid + ext

                                # Generate file info
                                info = tarfile.TarInfo(name=taskfname)
                                info.size = subfile.getbuffer().nbytes
                                info.mtime = time.mktime(submission["submitted_on"].timetuple())

                                # Add file in tar archive
                                tar.addfile(info, fileobj=subfile)

            except Exception as e:
                error = str(submission.id)
                break

        # Close tarfile and put tempfile cursor at 0
        tar.close()
        tmpfile.seek(0)
        return tmpfile, error

    def _handle_ssh_callback(self, submission_id, host, port, user, password):
        """ Handles the creation of a remote ssh server """
        if host is not None:  # ignore late calls (a bit hacky, but...)
            Submission.objects(id=submission_id).update(
                ssh_host=host, ssh_port=port, ssh_user=user, ssh_password=password
            )

    def get_job_queue_snapshot(self):
        """ Get a snapshot of the remote backend job queue. May be a cached version.
        May not contain recent jobs. May return None if no snapshot is available

        :return: a tuple of two lists (None, None):

        - ``jobs_running`` : a list of tuples in the form
          (job_id, is_current_client_job, info, launcher, started_at, max_time)
          where

            - job_id is a job id. It may be from another client.
            - is_current_client_job is a boolean indicating if the client that asked the request has started the job
            - agent_name is the agent name
            - info is "courseid/taskid"
            - launcher is the name of the launcher, which may be anything
            - started_at the time (in seconds since UNIX epoch) at which the job started
            - max_time the maximum time that can be used, or -1 if no timeout is set

        - ``jobs_waiting`` : a list of tuples in the form
          (job_id, is_current_client_job, info, launcher, max_time)
          where

            - job_id is a job id. It may be from another client.
            - is_current_client_job is a boolean indicating if the client that asked the request has started the job
            - info is "courseid/taskid"
            - launcher is the name of the launcher, which may be anything
            - max_time the maximum time that can be used, or -1 if no timeout is set

        """
        return self._client.get_job_queue_snapshot()

    def get_job_queue_info(self, jobid):
        """Get job queue info
        :param jobid: the JOB id (not the submission id!). You should retrieve it before calling this function by
        calling ``get_submission(...)["job_id"]``.
        :return: If the submission is in the queue, then returns a tuple (nb tasks before running (or ``-1`` if running), approx wait time in seconds)
        Else, returns None
        """
        return self._client.get_job_queue_info(jobid)
