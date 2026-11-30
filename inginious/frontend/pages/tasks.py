# -*- coding: utf-8 -*-
#
# This file is part of INGInious. See the LICENSE and the COPYRIGHTS files for
# more information about the licensing of this file.

""" Task page """
import json
import mimetypes
import posixpath
import urllib.error
import urllib.parse
import urllib.request
import random
import time
import flask

from flask import current_app, session, redirect, Response, render_template
from werkzeug.exceptions import NotFound, HTTPException, Forbidden

from inginious.frontend.models import Submission
from inginious.common.exceptions import TaskNotFoundException, CourseNotFoundException
from inginious.frontend.pages.course import handle_course_unavailable
from inginious.frontend.pages.utils import INGIniousPage, INGIniousAuthPage
from inginious.frontend.plugins import plugin_manager
from inginious.frontend.courses import Course
from inginious.frontend.models import UserTask, Group, LaunchData


def _get_lti_launch(lti_version, courseid, taskid, launch_id):
    """ Returns the LTI launch if it is still valid and was issued for this task, None otherwise """
    if not session.loggedin or not (launch := LaunchData.objects(launch_id=launch_id, username=session.username,
                                                                 lti__version=lti_version).first()):
        return None

    same_courseid = launch.lti.task[0] == courseid
    same_taskid =  launch.lti.task[1] == taskid if taskid != "$common" else True
    return launch if same_courseid and same_taskid else None


class TaskPage(INGIniousAuthPage):
    """ Display a task (and allow to reload old submission/file uploaded during a submission) """
    _is_lti = False

    def preview_allowed(self, courseid, taskid):
        try:
            course = Course.get(courseid)
        except CourseNotFoundException as ex:
            raise NotFound(description=str(ex))
        return course.get_accessibility().is_open() and course.allow_preview()

    def GET(self, courseid, taskid, launch_id=None):
        """ GET request """
        username = session.username

        if self._is_lti and not _get_lti_launch(self._lti_version, courseid, taskid, launch_id):
            raise Forbidden(description=_("No LTI data available."))

        # Fetch the course
        try:
            course = Course.get(courseid)
        except CourseNotFoundException as ex:
            raise NotFound(description=str(ex))

        if self._is_lti and not self.user_manager.course_is_user_registered(course):
            self.user_manager.course_register_user(course, force=True)

        if not self.user_manager.course_is_open_to_user(course, username, self._is_lti):
            return handle_course_unavailable(self.user_manager, course)

        try:
            task = course.get_task(taskid)
            if not self.user_manager.task_is_visible_by_user(course, task, username, self._is_lti):
                return render_template("task_unavailable.html")
        except TaskNotFoundException:
            raise NotFound()

        task_dispenser = course.get_task_dispenser()
        user_task_list = task_dispenser.get_user_task_list([username])[username]
        ordered_task_list = [taskid for taskid in task_dispenser.get_ordered_tasks() if taskid in user_task_list]

        if taskid not in user_task_list:
            previous_taskid = None
            next_taskid = None
        else:
            # Compute previous and next taskid
            index = ordered_task_list.index(taskid)
            previous_taskid = ordered_task_list[index - 1] if index > 0 else None
            next_taskid = ordered_task_list[index + 1] if index < len(ordered_task_list) - 1 else None

        self.user_manager.user_saw_task(username, courseid, taskid)

        is_staff = self.user_manager.has_staff_rights_on_course(course, username)

        userinput = flask.request.args
        if "submissionid" in userinput and "questionid" in userinput:
            # Download a previously submitted file
            if not username:  # anonymous preview: get_submission would skip the ownership check
                raise Forbidden()
            submission = self.submission_manager.get_submission(userinput["submissionid"], as_username=username if not is_staff else None)
            if submission is None or submission.courseid != courseid or submission.taskid != taskid:
                raise current_app.notfound(message=_("Submission doesn't exist."))
            sinput = self.submission_manager.get_input_from_submission(submission, True)
            if userinput["questionid"] not in sinput:
                raise NotFound()

            file_data = sinput[userinput["questionid"]]
            if isinstance(file_data, dict):
                filename = file_data['filename']
                file_content = file_data['value']
                mimetypes.init()
                mime_type = mimetypes.guess_type(urllib.request.pathname2url(filename))
                
                # Force download for non pdf files
                if not filename.lower().endswith(".pdf"):
                    headers = {
                        'Content-Disposition': f'attachment; filename="{filename}"'
                    }
                    return Response(response=file_content, content_type=mime_type[0], headers=headers)
                
                return Response(response=file_content, content_type=mime_type[0])
            else:
                return Response(response=file_data, content_type='text/plain')
        else:
            # Generate random inputs and save it into db
            rand = random.Random(str(username if username is not None else "") + taskid + courseid + str(
                time.time() if task.regenerate_input_random() else ""))
            random_input_list = [rand.random() for i in range(task.get_number_input_random())]

            # Anonymous users (course preview) have no UserTask
            user_task = UserTask.objects(courseid=course.get_id(), taskid=task.get_id(), username=username).modify(
                set__random=random_input_list,
                new=True
            ) if username else None

            submissionid = user_task.submissionid if user_task else None
            eval_submission = Submission.objects.get(id=submissionid) if submissionid else None

            students = [session.username]
            if course.get_task_dispenser().get_group_submission(taskid) and not self.user_manager.has_admin_rights_on_course(course, username):
                group = Group.objects(courseid=course.get_id(),students=session.username).first()
                if group is not None:
                    students = group["students"]
                # we don't care for the other case, as the student won't be able to submit.

            submissions = self.submission_manager.get_user_submissions(course, task, session.username) if session.loggedin else []
            user_info = self.user_manager.get_user_info(username)

            # Visible tags
            course_tags = course.get_tags()
            visible_tags = [tags for _,tags in course_tags.items() if
                tags.is_visible_for_student() or self.user_manager.has_staff_rights_on_course(course)]

            # Problem dict
            pdict = {problem.get_id(): problem.get_type() for problem in task.get_problems()}
            is_input_list = {problem.get_id():  1 if problem.input_type() == list else 0 for problem in task.get_problems()}

            # Display the task itself
            return render_template("task.html", user_info=user_info, course=course, task=task,
                                   submissions=submissions, students=students,
                                   eval_submission=eval_submission, user_task=user_task,
                                   previous_taskid=previous_taskid, next_taskid=next_taskid,
                                   input_random_list=random_input_list, visible_tags=visible_tags,
                                   pdict=pdict, is_input_list=is_input_list)

    def POST(self, courseid, taskid, launch_id=None):
        """ POST a new submission """
        username = session.username

        lti_info = None
        if self._is_lti:
            if not (launch := _get_lti_launch(self._lti_version, courseid, taskid, launch_id)):
                # the launch may have expired from the database while the page was open
                return Response(content_type='application/json', response=json.dumps({
                    "status": "error", "title": _("Error"),
                    "text": _("Your LTI session has expired. Please relaunch this task from your learning platform.")
                }))
            # tag with the database id: grades are sent back outside of the session
            lti_info = {"version": self._lti_version, "message_launch_id": str(launch.id)}

        course = Course.get(courseid)
        if not self.user_manager.course_is_open_to_user(course, username, self._is_lti):
            return handle_course_unavailable(self.user_manager, course)

        is_staff = self.user_manager.has_staff_rights_on_course(course, username)
        is_admin = self.user_manager.has_admin_rights_on_course(course, username)

        task = course.get_task(taskid)
        if not self.user_manager.task_is_visible_by_user(course, task, username, self._is_lti):
            return render_template("task_unavailable.html")

        # Anonymous preview users cannot submit nor access submissions
        # (get_submission would skip the ownership check)
        if not username:
            raise Forbidden()

        self.user_manager.user_saw_task(username, courseid, taskid)

        userinput = flask.request.form
        if "@action" in userinput and userinput["@action"] == "submit":
            # Verify rights
            if not self.user_manager.task_can_user_submit(course, task, username, lti=self._is_lti):
                return json.dumps({"status": "error", "title": _("Error"), "text": _("You are not allowed to submit for this task.")})

            # Retrieve input random and check still valid
            user_task = UserTask.objects(courseid=course.get_id(), taskid=task.get_id(), username=username).only("random").get()
            random_input = user_task.random
            for i in range(0, len(random_input)):
                s = "@random_" + str(i)
                if s not in userinput or float(userinput[s]) != random_input[i]:
                    return json.dumps({"status": "error", "title": _("Error"), "text": _("Your task has been regenerated. This current task is outdated.")})

            # Reparse user input with array for multiple choices and files
            # TODO: use to_dict(flat=False) produces lists for every key
            # Here we use to_dict() and then fetch list or dicts when needed
            # Ideally, task_input should be {} before doing this but some
            # plugins rely on additional keys that would not be copied.
            task_input = flask.request.form.to_dict()
            for problem in task.get_problems():
                pid = problem.get_id()
                if problem.input_type() == list:
                    task_input[pid] = flask.request.form.getlist(pid)
                elif problem.input_type() == dict:
                    task_input[pid] = flask.request.files.get(pid)
                else:
                    task_input[pid] = flask.request.form.get(pid)

            task_input = task.adapt_input_for_backend(task_input)

            if not task.input_is_consistent(task_input, current_app.config.get('ALLOWED_FILE_EXTENSIONS'),
                                            current_app.config.get('MAX_FILE_SIZE')):
                return Response(content_type='application/json',
                                response=json.dumps({
                                    "status": "error",  "title": _("Error"),
                                    "text": _("Please answer to all the questions and verify the extensions of the files "
                                              "you want to upload. Your responses were not tested.")
                                }))

            del task_input["@action"]

            # Get debug info if the current user is an admin
            debug = is_admin
            if "@debug-mode" in userinput:
                if userinput["@debug-mode"] == "ssh" and debug:
                    debug = "ssh"
                del task_input["@debug-mode"]

            # Start the submission
            try:
                submissionid, oldsubids = self.submission_manager.add_job(course, task, task_input, course.get_task_dispenser(), username, debug, lti_info)
                return Response(content_type='application/json', response=json.dumps({
                    "status": "ok", "submissionid": str(submissionid), "remove": oldsubids,
                    "text": _("<b>Your submission has been sent...</b>")
                }))
            except Exception as ex:
                return Response(content_type='application/json', response=json.dumps({
                    "status": "error", "title": _("Error"), "text": str(ex)
                }))

        elif "@action" in userinput and userinput["@action"] == "check" and "submissionid" in userinput:
            result = self.submission_manager.get_submission(userinput['submissionid'], as_username=username if not is_staff else None)
            if result is None or result.courseid != courseid or result.taskid != taskid:
                return Response(content_type='application/json', response=json.dumps({
                    'status': "error",  "title": _("Error"), "text": _("Internal error")
                }))
            elif result.status in ["done", "error"]:
                result = self.submission_manager.get_feedback_from_submission(result, show_everything=is_staff)

                # user_task always exists as we called user_saw_task before
                # TODO : group submissions are linked to multiple user_tasks
                #        refactor submission_to_json to avoid this code
                user_task = UserTask.objects(courseid=course.get_id(), taskid=task.get_id(), username__in=result["username"]).first()

                default_submissionid = user_task.submissionid
                if default_submissionid is None:
                    # This should never happen, as user_manager.update_user_stats is called whenever a submission is done.
                    return Response(content_type='application/json', response=json.dumps({
                        'status': "error",  "title": _("Error"), "text": _("Internal error")
                    }))

                return Response(content_type='application/json', response=self.submission_to_json(
                    task, result, is_admin, False, default_submissionid == result.id, tags=course.get_tags()
                ))
            else:
                return Response(content_type='application/json', response=self.submission_to_json(
                    task, result, is_admin, False, tags=course.get_tags()
                ))

        elif "@action" in userinput and userinput["@action"] == "load_submission_input" and "submissionid" in userinput:
            submission = self.submission_manager.get_submission(userinput["submissionid"], as_username=username if not is_staff else None)
            if submission is None or submission.courseid != courseid or submission.taskid != taskid:
                raise NotFound(description=_("Submission doesn't exist."))
            submission = self.submission_manager.get_feedback_from_submission(submission, show_everything=is_staff)

            return Response(content_type='application/json', response=self.submission_to_json(
                task, submission, is_admin, True, tags=course.get_tags()
            ))

        elif "@action" in userinput and userinput["@action"] == "kill" and "submissionid" in userinput:
            self.submission_manager.kill_running_submission(userinput["submissionid"], as_username=username)  # ignore return value
            return Response(content_type='application/json', response=json.dumps({'status': 'done'}))
        else:
            raise NotFound()

    def submission_to_json(self, task, data, debug, reloading=False, replace=False, tags=None):
        """ Converts a submission to json (keeps only needed fields) """

        if tags is None:
            tags = []

        if "ssh_host" in data:
            return json.dumps({
                'status': "waiting",
                'text': "<b>SSH server active</b>",
                'ssh_host': data["ssh_host"],
                'ssh_port': data["ssh_port"],
                'ssh_user': data["ssh_user"],
                'ssh_password': data["ssh_password"]
            })

        # Here we are waiting. Let's send some useful information.
        waiting_data = self.submission_manager.get_job_queue_info(data["jobid"]) if "jobid" in data else None
        if waiting_data is not None and not reloading:
            nb_tasks_before, approx_wait_time = waiting_data
            wait_time = round(approx_wait_time)
            if nb_tasks_before == -1 and wait_time <= 0:
                text = _("<b>INGInious is currently grading your answers.</b> (almost done)")
            elif nb_tasks_before == -1:
                text = _("<b>INGInious is currently grading your answers.</b> (Approx. wait time: {} seconds)").format(
                    wait_time)
            elif nb_tasks_before == 0:
                text = _("<b>You are next in the waiting queue!</b>")
            elif nb_tasks_before == 1:
                text = _("<b>There is one task in front of you in the waiting queue.</b>")
            else:
                text = _("<b>There are {} tasks in front of you in the waiting queue.</b>").format(nb_tasks_before)

            return json.dumps({'status': "waiting", 'text': text})

        tojson = {
            'status': data.status,
            'result': data.result,
            'id': str(data.id),
            'submitted_on': data['submitted_on'].isoformat(),
            'grade': str(data.grade),
            'replace': replace and not reloading  # Replace the evaluated submission
        }

        if "text" in data:
            tojson["text"] = data["text"]
        if "problems" in data:
            tojson["problems"] = data["problems"]

        if debug:
            tojson["debug"] = self._cut_long_chains(data.to_mongo())

        if tojson['status'] == 'waiting':
            tojson["title"] = _("<b>Your submission has been sent...</b>")
        elif tojson["result"] == "failed":
            tojson["title"] = _("There are some errors in your answer. Your score is {score}%.").format(score=data["grade"])
        elif tojson["result"] == "success":
            tojson["title"] = _("Your answer passed the tests! Your score is {score}%.").format(score=data["grade"])
        elif tojson["result"] == "timeout":
            tojson["title"] = _("Your submission timed out. Your score is {score}%.").format(score=data["grade"])
        elif tojson["result"] == "overflow":
            tojson["title"] = _("Your submission made an overflow. Your score is {score}%.").format(score=data["grade"])
        elif tojson["result"] == "killed":
            tojson["title"] = _("Your submission was killed.")
        else:
            tojson["title"] = _("An internal error occurred. Please retry later. "
                                "If the error persists, send an email to the course administrator.")

        tojson["title"] += " " + _("[Submission #{submissionid} - <b><time datetime='{submissionDate}'>{submissionDate}</time></b>]").format(submissionid=data.id, submissionDate=data.submitted_on.isoformat())
        tojson["title"] = plugin_manager.call_hook_recursive("feedback_title", task=task, submission=data, title=tojson["title"])["title"]
        
        tojson["text"] = data.text
        tojson["text"] = plugin_manager.call_hook_recursive("feedback_text", task=task, submission=data, text=tojson["text"])["text"]

        if reloading:
            # Set status='ok' because we are reloading an old submission.
            tojson["status"] = 'ok'
            # And also include input
            tojson["input"] = data.get_input()
            # filter-out values for files to avoid useless traffic
            for key, input_data in tojson["input"].items():
                if isinstance(input_data, dict):
                    input_data["value"] = ""

        if "tests" in data:
            tojson["tests"] = {}
            for key, tag in tags.items():  # Tags only visible for admins should not appear in the json for students.
                if tag.get_type() in [0, 1] and (tag.is_visible_for_student() or debug) and key in data["tests"]:
                    tojson["tests"][key] = data["tests"][key]
            if debug: #We add also auto tags when we are admin
                for tag in data["tests"]:
                    if tag.startswith("*auto-tag-"):
                        tojson["tests"][tag] = data["tests"][tag]

        # allow plugins to insert javascript to be run in the browser after the submission is loaded
        tojson["feedback_script"] = "".join(plugin_manager.call_hook("feedback_script", task=task, submission=data))

        return json.dumps(tojson, default=str)

    def _cut_long_chains(self, data, limit=1000):
        """ Cut all strings and byte chains in a dictionary
            if they exceed a limit in characters or bytes """

        if isinstance(data, dict):
            new_data = {}
            for key, value in data.items():
                if isinstance(value, bytes) and len(value) > limit:
                    new_data[key] = value[:limit] + _(" <truncated>").encode("utf-8")
                elif isinstance(value, str) and len(value) > limit:
                    new_data[key] = value[:limit] + _(" <truncated>")
                elif isinstance(value, dict):
                    new_data[key] = self._cut_long_chains(value)
                else:
                    new_data[key] = value
            return new_data
        return data


class TaskPageStaticDownload(INGIniousPage):
    """ Allow to download files stored in the task folder """
    _is_lti = False

    def GET(self, courseid, taskid, path, launch_id=None):  # pylint: disable=arguments-differ
        """ GET request """
        try:

            if self._is_lti and not _get_lti_launch(self._lti_version, courseid, taskid, launch_id):
                    raise Forbidden(description=_("No LTI data available."))

            course = Course.get(courseid)
            if not self.user_manager.course_is_open_to_user(course, session.username):
                return handle_course_unavailable(self.user_manager, course)

            path_norm = posixpath.normpath(urllib.parse.unquote(path))

            if taskid == "$common":
                public_folder = course.get_fs().from_subfolder("$common").from_subfolder("public")
            else:

                task = course.get_task(taskid)
                if not self.user_manager.task_is_visible_by_user(course, task):  # ignore LTI check here
                    return render_template("task_unavailable.html")

                public_folder = task.get_fs().from_subfolder("public")
            (method, mimetype_or_none, file_or_url) = public_folder.distribute(path_norm, False)

            if method == "local":
                return Response(response=file_or_url, content_type=mimetype_or_none)
            elif method == "url":
                return redirect(file_or_url)
            else:
                raise NotFound()
        except TaskNotFoundException:
            raise NotFound()
        except HTTPException as error_or_redirect:
            raise error_or_redirect