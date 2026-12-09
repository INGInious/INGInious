# -*- coding: utf-8 -*-
#
# This file is part of INGInious. See the LICENSE and the COPYRIGHTS files for
# more information about the licensing of this file.

""" Pages that allow editing of tasks """

import json

from flask import request, redirect, render_template, url_for
from werkzeug.exceptions import NotFound
from bson.objectid import ObjectId

from inginious.frontend.pages.course_admin.utils import INGIniousAdminPage
from inginious.frontend.models import Audience
from inginious.frontend.controllers.audiences import get_audience, update_audience, delete_audiences, \
    AudienceNotFound, UsersNotFound


class CourseEditAudience(INGIniousAdminPage):
    """ Edit a task """

    def get_user_lists(self, course, audienceid=''):
        """ Get the available student and tutor lists for audience edition"""
        tutor_list = course.get_staff()
        student_list = self.user_manager.get_course_registered_users(course, False)
        users_info = self.user_manager.get_users_info(student_list + tutor_list)

        audiences_list = list(Audience.objects(courseid=course.get_id()).aggregate([
            {"$unwind": "$students"},
            {"$project": {
                "audience": "$_id",
                "students": 1
            }}
        ]))
        audiences_list = {d["students"]: d["audience"] for d in audiences_list}

        if audienceid:
            # Order the non-registered students
            other_students = [entry for entry in student_list if not audiences_list.get(entry, {}) == ObjectId(audienceid)]
            other_students = sorted(other_students, key=lambda val: (("0"+users_info[val].realname) if users_info[val] else ("1"+val)))

            return student_list, tutor_list, other_students, users_info
        else:
            return student_list, tutor_list, users_info

    def display_page(self, course, audienceid, msg='', error=False):
        try:
            audience = get_audience(course.get_id(), audienceid)
        except AudienceNotFound:
            raise NotFound(description=_("This audience doesn't exist."))

        student_list, tutor_list, other_students, users_info = self.get_user_lists(course, audienceid)
        return render_template("course_admin/audience_edit.html", course=course, student_list=student_list,
                                           tutor_list=tutor_list,other_students=other_students, users_info=users_info,
                                           audience=audience, msg=msg, error=error)

    def GET_AUTH(self, courseid, audienceid):  # pylint: disable=arguments-differ
        """ Edit a audience """
        course, __ = self.get_course_and_check_rights(courseid, allow_all_staff=True)

        return self.display_page(course, audienceid)

    def POST_AUTH(self, courseid, audienceid=''):  # pylint: disable=arguments-differ
        """ Edit a audience """
        course, __ = self.get_course_and_check_rights(courseid, allow_all_staff=True)
        delete = request.form.getlist("delete")
        try:
            if delete:
                delete_audiences(courseid, delete)
                if audienceid in delete:
                    return redirect(url_for("coursestudentlistpage", courseid=courseid, audiences=""))
            else:
                try:
                    audience = json.loads(request.form["audiences"])[0]
                    description = str(audience["description"])
                    students = [str(student) for student in audience["students"]]
                    tutors = [str(tutor) for tutor in audience["tutors"]]
                except (ValueError, KeyError, IndexError, TypeError):
                    return self.display_page(course, audienceid, _("User returned an invalid form."), True)
                update_audience(courseid, audienceid, description, students, tutors)
            msg, error = _("Audience updated."), False
        except AudienceNotFound as e:
            msg, error = _("Audience with id {} not found.").format(", ".join(e.args[0])), True
        except UsersNotFound as e:
            msg, error = _("User not found : {}").format(", ".join(e.args[0])), True
        return self.display_page(course, audienceid, msg, error)
