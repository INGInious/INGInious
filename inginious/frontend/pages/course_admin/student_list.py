# -*- coding: utf-8 -*-
#
# This file is part of INGInious. See the LICENSE and the COPYRIGHTS files for
# more information about the licensing of this file.
import json
import yaml

from bson import ObjectId
from flask import Response, request, render_template

from natsort import natsorted
from inginious.frontend.models import Group, CourseClass
from inginious.common import custom_yaml
from inginious.frontend.pages.course_admin.utils import make_csv, INGIniousAdminPage
from inginious.frontend.controllers.audiences import get_course_audiences, get_course_audiences_progress, \
    create_audience, empty_course_audiences, replace_course_audiences, audiences_to_csv, audiences_from_csv, \
    CSVField, InvalidCSV, UnknownField, UnknownRole, UsersNotFound, DuplicateDescription, EmptyDescription


class CourseStudentListPage(INGIniousAdminPage):
    """ Course administration page: list of registered students """

    def GET_AUTH(self, courseid):  # pylint: disable=arguments-differ
        """ GET request """
        course, __ = self.get_course_and_check_rights(courseid)
        if request.args.get("preferred_field") in list(CSVField):
            csv_content = audiences_to_csv(courseid, CSVField(request.args["preferred_field"]))
            response = Response(response=csv_content, content_type='text/csv')
            response.headers['Content-Disposition'] = 'attachment; filename="audiences.csv"'
            return response

        if "download_groups" in request.args:
            groups = [{"description": group["description"],
                       "students": list(group["students"]),
                       "size": group["size"],
                       "audiences": [str(c) for c in group["audiences"]]} for group in
                      self.user_manager.get_course_groups(course)]
            response = Response(response=yaml.dump(groups), content_type='text/x-yaml')
            response.headers['Content-Disposition'] = 'attachment; filename="groups.yaml"'
            return response

        return self.page(course, active_tab="tab_audiences" if "audiences" in request.args else "tab_students")

    def POST_AUTH(self, courseid):  # pylint: disable=arguments-differ
        """ POST request """
        course, __ = self.get_course_and_check_rights(courseid, None, True)
        data = request.form.copy()
        data["delete"] = request.form.getlist("delete")
        data["groupfile"] = request.files.get("groupfile")
        data["audiencefile"] = request.files.get("audiencefile")
        error = {}
        msg = {}
        active_tab = "tab_students"

        self.post_student_list(course, data)
        active_tab = self.post_audiences(course, data, active_tab, msg, error)
        active_tab = self.post_groups(course, data, active_tab, msg, error)

        return self.page(course, active_tab, msg, error)

    def page(self, course, active_tab="tab_students", msg=None, error=None):
        """ Get all data and display the page """
        if error is None:
            error = {}
        if msg is None:
            msg = {}

        # Course user infos
        student_list = self.user_manager.get_course_registered_users(course, False)
        staff_list = course.get_staff()
        users_info = self.user_manager.get_users_info(student_list + staff_list)

        # User progress
        user_progress = self.user_manager.get_course_caches(student_list + staff_list, course)

        # Audiences and audience progress
        audiences = get_course_audiences(course.get_id())
        audience_progress = get_course_audiences_progress(course.get_id(), course.get_readable_tasks())

        if "csv_audiences" in request.args:
            retval = {audience.id: audience.to_mongo() for audience in audiences}
            for audience_id in retval:
                retval[audience_id]["tried"] = audience_progress[audience_id]["tried"]
                retval[audience_id]["done"] = audience_progress[audience_id]["succeeded"]
            return make_csv(retval)

        if "csv_student" in request.args:
            for username in user_progress:
                user_progress[username]["username"] = username
                user_progress[username]["realname"] = users_info[username].realname if users_info[username] else ""
                user_progress[username]["email"] = users_info[username].email if users_info[username] else ""
            return make_csv(user_progress)

        # Sort users by realname
        sort_key = lambda x: users_info[x].realname if users_info[x] else x
        sorted_staff_list = natsorted(staff_list, sort_key)
        sorted_student_list = natsorted(student_list, sort_key)

        # Groups
        groups = self.user_manager.get_course_groups(course)
        grouped_students = {username for group in groups for username in group.students}
        ungrouped_students = [username for username in sorted_student_list if username not in grouped_students]

        return render_template("course_admin/student_list.html", course=course,
                               student_list=sorted_student_list, staff_list=sorted_staff_list, users_info=users_info,
                               user_progress=user_progress,
                               audiences={audience.id: audience for audience in audiences},
                               audience_progress=audience_progress,
                               groups=groups, ungrouped_students=ungrouped_students,
                               active_tab=active_tab, error=error, msg=msg)

    def post_student_list(self, course, data):
        if "remove_student" in data:
            try:
                if data["type"] == "all":
                    empty_course_audiences(course.get_id())
                    Group.objects(courseid=course.get_id()).update(students=[])
                    CourseClass.objects(id=course.get_id()).update(students=[])
                else:
                    self.user_manager.course_unregister_user(course.get_id(), data["username"])
            except:
                pass
        elif "register_student" in data:
            try:
                self.user_manager.course_register_user(course, data["username"].strip(), '', True)
            except:
                pass

    def post_audiences(self, course, data, active_tab, msg, error):
        if 'audience' in data:
            try:
                create_audience(course.get_id(), data['audience'])
                msg["audiences"] = _("New audience created.")
            except DuplicateDescription as e:
                msg["audiences"] = _("An audience named {} already exists.").format(e.args[0])
                error["audiences"] = True
            except EmptyDescription:
                msg["audiences"], error["audiences"] = _("The audience description can not be empty."), True
            active_tab = "tab_audiences"

        if data.get("audiencefile") and "upload_audiences_creation" in data:
            active_tab = "tab_audiences"
            courseid = course.get_id()
            try:
                audiences = audiences_from_csv(courseid, data["audiencefile"].read().decode("utf-8-sig"))
                replace_course_audiences(courseid, audiences)
                return active_tab
            except UnicodeDecodeError:
                message = _('An error occurred while parsing the data.')
            except InvalidCSV:
                message = _("File wrongly formatted.")
            except UnknownField as e:
                message = _("Field was not recognized: ") + e.args[0]
            except UnknownRole as e:
                message = _("Unknown role: ") + e.args[0]
            except UsersNotFound as e:
                message = _("User was not found: ") + ", ".join(e.args[0])
            except EmptyDescription:
                message = _("The audience description can not be empty.")
            msg["audiences"], error["audiences"] = message, True
        return active_tab

    def post_groups(self, course, data, active_tab, msg, error):
        if course.is_lti():
            return active_tab

        audience_list = get_course_audiences(course.get_id())
        audience_students = {}
        for audience in audience_list:
            for stud in audience["students"]:
                audience_students.setdefault(stud, []).append(audience.id)

        errored_students = []
        if len(data["delete"]):

            for classid in data["delete"]:
                # Get the group
                group = Group.objects(id=classid, courseid=course.get_id()).first()

                if group is None:
                    msg["groups"] = ("group with id {} not found.").format(classid)
                    error["groups"] = True
                else:
                    Group.objects(id=classid).delete()
                    msg["groups"] = _("Groups updated.")
            active_tab = "tab_groups"

        if "upload_groups" in data or "groups" in data:
            try:
                if "upload_groups" in data:
                    Group.objects(courseid=course.get_id()).delete()
                    groups = custom_yaml.load(data["groupfile"].read())
                else:
                    groups = json.loads(data["groups"])

                for index, new_group in enumerate(groups):
                    # In case of file upload, no id specified
                    new_group['_id'] = new_group['_id'] if '_id' in new_group else 'None'

                    # Update the group
                    errored_students += self.update_group(course, new_group['_id'], new_group, audience_students)

                if len(errored_students) > 0:
                    msg["groups"] = _("Changes couldn't be applied for following students :") + "<ul>"
                    for student in errored_students:
                        msg["groups"] += "<li>" + student + "</li>"

                    msg["groups"] += "</ul>"
                    error["groups"] = True
                elif not error:
                    msg["groups"] = _("Groups updated.")
            except:
                msg["groups"] = _('An error occurred while parsing the data.')
                error["groups"] = True
            active_tab = "tab_groups"
        return active_tab

    def update_group(self, course, groupid, new_data, audience_students):
        """ Update group and returns a list of errored students"""

        student_list = self.user_manager.get_course_registered_users(course, False)

        # If group is new
        if groupid == 'None':
            # Remove _id for correct insertion
            del new_data['_id']
            new_data["courseid"] = course.get_id()

            # Insert the new group and retrieve its id
            groupid = Group(**new_data).save().id
        elif not Group.objects(id=groupid, courseid=course.get_id()):
            return new_data["students"]

        # Convert audience ids to ObjectId
        new_data["audiences"] = [ObjectId(s) for s in new_data["audiences"]]

        students, errored_students = [], []

        if len(new_data["students"]) <= new_data["size"]:
            # Check the students
            for student in new_data["students"]:
                student_allowed_in_group = any(
                    set(audience_students.get(student, [])).intersection(new_data["audiences"]))
                if student in student_list and (student_allowed_in_group or not new_data["audiences"]):
                    # Remove user from the other group
                    Group.objects(courseid=course.get_id(), students=student).update(pull__students=student)
                    students.append(student)
                else:
                    errored_students.append(student)

        new_data["students"] = students

        Group.objects.get(id=groupid, courseid=course.get_id()).modify(
            description=new_data["description"], audiences=new_data["audiences"], size=new_data["size"],
            students=students)

        return errored_students
