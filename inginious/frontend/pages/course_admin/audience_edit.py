# -*- coding: utf-8 -*-
#
# This file is part of INGInious. See the LICENSE and the COPYRIGHTS files for
# more information about the licensing of this file.

""" Course administration page to edit an audience """

import json

from flask import request, redirect, render_template, url_for
from werkzeug.exceptions import NotFound

from inginious.frontend.pages.course_admin.utils import INGIniousAdminPage
from inginious.frontend.controllers.audiences import get_audience, update_audience, delete_audience, \
    AudienceNotFound, UsersNotFound, DuplicateDescription, EmptyDescription


class CourseEditAudience(INGIniousAdminPage):
    """ Course administration page: edition of an audience """

    def display_page(self, course, audienceid, msg='', error=False):
        try:
            audience = get_audience(course.get_id(), audienceid)
        except AudienceNotFound:
            raise NotFound(description=_("This audience doesn't exist."))

        students = self.user_manager.get_course_registered_users(course, False)
        tutor_list = course.get_staff()
        users_info = self.user_manager.get_users_info(students + tutor_list)
        return render_template("course_admin/audience_edit.html", course=course, tutor_list=tutor_list,
                               users_info=users_info, audience=audience, msg=msg, error=error)

    def GET_AUTH(self, courseid, audienceid):  # pylint: disable=arguments-differ
        """ Displays the audience """
        course, __ = self.get_course_and_check_rights(courseid, allow_all_staff=True)

        return self.display_page(course, audienceid)

    def POST_AUTH(self, courseid, audienceid=''):  # pylint: disable=arguments-differ
        """ Updates the audience, or deletes it """
        course, __ = self.get_course_and_check_rights(courseid, allow_all_staff=True)
        try:
            if "delete" in request.form:
                delete_audience(courseid, audienceid)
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
            msg, error = _("Audience with id {} not found.").format(e.args[0]), True
        except UsersNotFound as e:
            msg, error = _("User not found : {}").format(", ".join(e.args[0])), True
        except DuplicateDescription as e:
            msg, error = _("An audience named {} already exists.").format(e.args[0]), True
        except EmptyDescription:
            msg, error = _("The audience description can not be empty."), True
        return self.display_page(course, audienceid, msg, error)
