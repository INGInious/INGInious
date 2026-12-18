# -*- coding: utf-8 -*-
#
# This file is part of INGInious. See the LICENSE and the COPYRIGHTS files for
# more information about the licensing of this file.

""" Audiences: subsets of the students of a course, with their tutors.

    They are imported and exported as CSV, without header, one row per member of an audience:
        user,field,role,description
    - user: the username or the email of the user, as told by field
    - field: username or email
    - role: student or tutor
    - description: the audience, rows with the same description form one audience
    The description identifies an audience in its course: it can not be empty, and two audiences of a course can
    not share it.
    For instance: alice@example.com,email,student,Section A
"""
import csv
from io import StringIO
from enum import StrEnum

from bson import ObjectId
from natsort import natsorted

from inginious.frontend.models import Audience, User, CourseClass, UserTask


class CSVField(StrEnum):
    """ How a user is identified in the CSV """
    USERNAME = "username"
    EMAIL = "email"


class Role(StrEnum):
    STUDENT = "student"
    TUTOR = "tutor"


class AudienceError(Exception):
    """ Base class of the errors raised by the audiences controller. Pages translate them into messages. """


class AudienceNotFound(AudienceError): pass  # args: the audience id, not found in the course
class UsersNotFound(AudienceError): pass  # args: the list of the user ids not found
class DuplicateDescription(AudienceError): pass  # args: the description, already used by an audience of the course
class EmptyDescription(AudienceError): pass
class InvalidCSV(AudienceError): pass
class UnknownField(AudienceError): pass  # args: the field
class UnknownRole(AudienceError): pass  # args: the role


def get_audience(courseid: str, audienceid: str) -> Audience:
    """ Returns the audience, only if it belongs to the course """
    audience = Audience.objects(id=audienceid, courseid=courseid).first() if ObjectId.is_valid(audienceid) else None
    if audience is None:
        raise AudienceNotFound(audienceid)
    return audience


def get_course_audiences(courseid: str) -> list[Audience]:
    """ Returns the audiences of the course, in the natural order of their description """
    return natsorted(Audience.objects(courseid=courseid), key=lambda audience: audience.description)


def get_tutored_audiences(courseid: str, username: str) -> list[Audience]:
    """ Returns the audiences of the course the user is a tutor of """
    return list(Audience.objects(courseid=courseid, tutors=username))


def get_audiences_students(courseid: str, audienceids: list[str]) -> list[str]:
    """ Returns the students of the audiences of the course, without duplicates. Ignores the other ids. """
    valid_ids = [ObjectId(audienceid) for audienceid in audienceids if ObjectId.is_valid(audienceid)]
    return Audience.objects(courseid=courseid, id__in=valid_ids).distinct("students")


def get_course_audiences_per_student(courseid: str) -> dict[str, list[Audience]]:
    """ Returns the audiences of the course each student belongs to """
    audiences_per_student: dict[str, list[Audience]] = {}
    for audience in get_course_audiences(courseid):
        for student in audience.students:
            audiences_per_student.setdefault(student, []).append(audience)
    return audiences_per_student


def get_course_audiences_progress(courseid: str, taskids: list[str]) -> dict[ObjectId, dict[str, int]]:
    """ Returns, for each audience id of the course, the number of tasks among taskids that at least one of its
        students "tried" and "succeeded" """
    progress = {}
    for audience in Audience.objects(courseid=courseid):
        data = UserTask.objects(courseid=courseid, username__in=audience.students, taskid__in=taskids).aggregate([
            {"$group": {
                "_id": "$taskid",
                "task_tried": {"$max": {"$gt": ["$tried", 0]}},
                "task_succeeded": {"$max": "$succeeded"}
            }},
            {"$group": {
                "_id": None,
                "tried": {"$sum": {"$cond": ["$task_tried", 1, 0]}},
                "succeeded": {"$sum": {"$cond": ["$task_succeeded", 1, 0]}}
            }},
            {"$project": {"_id": 0}}
        ])
        progress[audience.id] = next(data, {"tried": 0, "succeeded": 0})
    return progress


def _clean_description(description: str) -> str:
    """ Returns the description without its surrounding spaces. Raises EmptyDescription if nothing remains. """
    description = description.strip()
    if not description:
        raise EmptyDescription()
    return description


def create_audience(courseid: str, description: str) -> Audience:
    """ Creates an empty audience in the course """
    description = _clean_description(description)
    if Audience.objects(courseid=courseid, description=description).count():
        raise DuplicateDescription(description)
    return Audience(courseid=courseid, description=description, students=[], tutors=[]).save()


def update_audience(courseid: str, audienceid: str, description: str, students: list[str], tutors: list[str]) -> None:
    """ Updates an audience of the course and registers its students to the course """
    audience = get_audience(courseid, audienceid)
    description = _clean_description(description)
    if Audience.objects(courseid=courseid, description=description, id__ne=audience.id).count():
        raise DuplicateDescription(description)
    # drop duplicates, keeping the order in which the users are displayed
    students, tutors = list(dict.fromkeys(students)), list(dict.fromkeys(tutors))
    known = set(User.objects(username__in=students + tutors).distinct("username"))
    missing = [username for username in dict.fromkeys(students + tutors) if username not in known]
    if missing:
        raise UsersNotFound(missing)

    audience.description, audience.students, audience.tutors = description, students, tutors
    audience.save()
    CourseClass.objects(id=courseid).update(add_to_set__students=students, upsert=True)


def delete_audience(courseid: str, audienceid: str) -> None:
    """ Deletes an audience of the course """
    get_audience(courseid, audienceid).delete()


def remove_student_from_audiences(courseid: str, username: str) -> None:
    """ Removes the student from the audiences of the course """
    Audience.objects(courseid=courseid, students=username).update(pull__students=username)


def empty_course_audiences(courseid: str) -> None:
    """ Removes all the students from the audiences of the course, keeping the audiences and their tutors """
    Audience.objects(courseid=courseid).update(students=[])


def delete_course_audiences(courseid: str) -> None:
    """ Deletes all the audiences of the course """
    Audience.objects(courseid=courseid).delete()


def move_course_audiences(courseid: str, new_courseid: str) -> None:
    """ Moves all the audiences of the course to another course, keeping their ids """
    Audience.objects(courseid=courseid).update(set__courseid=new_courseid)


def audiences_to_csv(courseid: str, field: CSVField) -> str:
    """ Returns the audiences of the course as CSV, users identified by field """
    audiences = get_course_audiences(courseid)
    users = {username: username for audience in audiences for username in audience.students + audience.tutors}
    if field != CSVField.USERNAME:
        users = {user.username: user[field] for user in User.objects(username__in=list(users)).only("username", field)}

    output = StringIO()
    csv.writer(output).writerows(
        [users[username], field, role, audience.description]
        for audience in audiences
        for role, usernames in ((Role.STUDENT, audience.students), (Role.TUTOR, audience.tutors))
        for username in usernames if username in users)
    return output.getvalue()


def audiences_from_csv(courseid: str, csv_content: str) -> list[Audience]:
    """ Converts CSV content into unsaved audiences of the course. Reads the users, writes nothing. """
    try:
        rows = [row for row in ([cell.strip() for cell in line] for line in csv.reader(StringIO(csv_content)))
                if any(row)]
    except csv.Error as e:
        raise InvalidCSV() from e
    if any(len(row) != 4 for row in rows):
        raise InvalidCSV()
    for user_id, field, role, description in rows:
        if field not in list(CSVField):
            raise UnknownField(field)
        if role not in list(Role):
            raise UnknownRole(role)
        if not description:
            raise EmptyDescription()

    usernames: dict[str, dict[str, str]] = {}  # field -> user id in the CSV -> username
    for field in CSVField:
        user_ids = [user_id for user_id, row_field, *rest in rows if row_field == field]
        users = User.objects(**{field + "__in": user_ids}).only(*CSVField)
        usernames[field] = {user[field]: user.username for user in users}
    missing = [user_id for user_id, field, *rest in rows if user_id not in usernames[field]]
    if missing:
        raise UsersNotFound(missing)

    audiences: dict[str, Audience] = {}  # description -> audience
    for user_id, field, role, description in rows:
        if description not in audiences:
            audiences[description] = Audience(courseid=courseid, description=description, students=[], tutors=[])
        members = audiences[description].students if role == Role.STUDENT else audiences[description].tutors
        username = usernames[field][user_id]
        if username not in members:
            members.append(username)
    return list(audiences.values())


def replace_course_audiences(courseid: str, audiences: list[Audience]) -> None:
    """ Replaces the audiences of the course and registers their students to the course.
        An audience keeps its id if its description is unchanged: groups refer to audiences by id.
        Nothing is written if a description is empty or shared by two audiences. """
    descriptions = set()
    for audience in audiences:
        audience.courseid, audience.description = courseid, _clean_description(audience.description)
        if audience.description in descriptions:
            raise DuplicateDescription(audience.description)
        descriptions.add(audience.description)

    existing = {audience.description: audience.id for audience in Audience.objects(courseid=courseid)}
    for audience in audiences:
        audience.id = existing.pop(audience.description, None)
        audience.save()
    Audience.objects(courseid=courseid, id__in=list(existing.values())).delete()
    CourseClass.objects(id=courseid).update(
        add_to_set__students=[student for audience in audiences for student in audience.students], upsert=True)
