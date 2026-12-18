# pylint: disable=redefined-outer-name
# -*- coding: utf-8 -*-
#
# This file is part of INGInious. See the LICENSE and the COPYRIGHTS files for
# more information about the licensing of this file.

""" Tests of the audiences controller, against a MongoDB started in a container by testcontainers.
    Needs Docker, or Podman with its socket started and DOCKER_HOST pointing to it. """
import csv

import mongoengine
import pytest
from testcontainers.community.mongodb import MongoDbContainer

from inginious.frontend.controllers.audiences import get_audience, get_course_audiences, \
    get_course_audiences_per_student, get_course_audiences_progress, get_tutored_audiences, get_audiences_students, \
    create_audience, update_audience, delete_audience, remove_student_from_audiences, empty_course_audiences, \
    delete_course_audiences, move_course_audiences, replace_course_audiences, audiences_to_csv, audiences_from_csv, \
    CSVField, AudienceNotFound, InvalidCSV, UnknownField, UnknownRole, UsersNotFound, DuplicateDescription, \
    EmptyDescription
from inginious.frontend.models import Audience, CourseClass, User, UserTask


@pytest.fixture(scope="module")
def mongo():
    with MongoDbContainer("mongo:6.0.2") as container:
        mongoengine.connect("test", host=container.get_connection_url(), uuidRepresentation="standard")
        yield
        mongoengine.disconnect()


@pytest.fixture(autouse=True)
def db(mongo):
    """ Empty database with three users and a course having one student """
    database = mongoengine.get_db()
    for collection in database.list_collection_names():
        database.drop_collection(collection)
    for username in ("alice", "bob", "carol"):
        User(username=username, realname=username, email=f"{username}@example.com").save()
    CourseClass(id="course", students=["zed"]).save()


def members_by_audience(courseid):
    """ {description: (students, tutors)} for the audiences of the course """
    return {audience.description: (list(audience.students), list(audience.tutors))
            for audience in Audience.objects(courseid=courseid)}


class TestGetters:
    @pytest.fixture(autouse=True)
    def audiences(self):
        return [
            Audience(courseid="course", description="A10", students=["alice"], tutors=["carol"]).save(),
            Audience(courseid="course", description="A2", students=["alice", "bob"], tutors=[]).save(),
            Audience(courseid="other", description="A1", students=["alice"], tutors=[]).save(),
        ]

    def test_get_audience(self, audiences):
        assert get_audience("course", str(audiences[0].id)).description == "A10"

    @pytest.mark.parametrize("audienceid", ["not an id", "000000000000000000000000"])
    def test_get_unknown_audience(self, audienceid):
        with pytest.raises(AudienceNotFound) as error:
            get_audience("course", audienceid)
        assert error.value.args == (audienceid,)

    def test_get_audience_of_another_course(self, audiences):
        with pytest.raises(AudienceNotFound):
            get_audience("course", str(audiences[2].id))

    def test_get_course_audiences_in_natural_order(self):
        assert [audience.description for audience in get_course_audiences("course")] == ["A2", "A10"]

    def test_get_tutored_audiences(self):
        assert [audience.description for audience in get_tutored_audiences("course", "carol")] == ["A10"]
        assert get_tutored_audiences("other", "carol") == []

    def test_get_audiences_students(self, audiences):
        a10, a2, other = audiences
        assert sorted(get_audiences_students("course", [str(a10.id), str(a2.id)])) == ["alice", "bob"]

    def test_get_audiences_students_ignores_other_ids(self, audiences):
        a10, a2, other = audiences
        other.update(push__students="zed")
        assert get_audiences_students("course", [str(a10.id), str(other.id), "not an id"]) == ["alice"]

    def test_get_course_audiences_per_student(self):
        per_student = get_course_audiences_per_student("course")
        assert {student: [audience.description for audience in audiences]
                for student, audiences in per_student.items()} == {"alice": ["A2", "A10"], "bob": ["A2"]}

    def test_get_course_audiences_progress_counts_tasks_once(self, audiences):
        a10, a2, _other = audiences
        UserTask(courseid="course", taskid="t1", username="alice", tried=2, succeeded=True).save()
        UserTask(courseid="course", taskid="t1", username="bob", tried=1, succeeded=True).save()
        UserTask(courseid="course", taskid="t2", username="bob", tried=1, succeeded=False).save()
        UserTask(courseid="course", taskid="t3", username="bob", tried=0, succeeded=False).save()
        UserTask(courseid="course", taskid="hidden", username="bob", tried=1, succeeded=True).save()
        UserTask(courseid="other", taskid="t2", username="alice", tried=1, succeeded=True).save()

        progress = get_course_audiences_progress("course", ["t1", "t2", "t3"])
        assert progress == {a10.id: {"tried": 1, "succeeded": 1}, a2.id: {"tried": 2, "succeeded": 1}}

    def test_get_course_audiences_progress_without_attempts(self, audiences):
        a10, a2, _other = audiences
        assert get_course_audiences_progress("course", ["t1"]) == {a10.id: {"tried": 0, "succeeded": 0},
                                                                 a2.id: {"tried": 0, "succeeded": 0}}


class TestCreateAudience:
    def test_creates_an_empty_audience(self):
        audience = create_audience("course", " A ")
        assert Audience.objects.get(id=audience.id).courseid == "course"
        assert members_by_audience("course") == {"A": ([], [])}

    def test_duplicate_description(self):
        create_audience("course", "A")
        with pytest.raises(DuplicateDescription) as error:
            create_audience("course", "A ")
        assert error.value.args == ("A",)
        assert Audience.objects(courseid="course").count() == 1

    def test_same_description_in_another_course(self):
        create_audience("other", "A")
        create_audience("course", "A")
        assert Audience.objects(description="A").count() == 2

    def test_empty_description(self):
        with pytest.raises(EmptyDescription):
            create_audience("course", "  ")
        assert Audience.objects.count() == 0


class TestCourseAudiences:
    @pytest.fixture(autouse=True)
    def audiences(self):
        Audience(courseid="course", description="A", students=["alice", "bob"], tutors=["carol"]).save()
        Audience(courseid="course", description="B", students=["alice"], tutors=[]).save()
        Audience(courseid="other", description="A", students=["alice"], tutors=[]).save()

    def test_remove_student_from_audiences(self):
        remove_student_from_audiences("course", "alice")
        assert members_by_audience("course") == {"A": (["bob"], ["carol"]), "B": ([], [])}
        assert members_by_audience("other") == {"A": (["alice"], [])}

    def test_empty_course_audiences_keeps_the_tutors(self):
        empty_course_audiences("course")
        assert members_by_audience("course") == {"A": ([], ["carol"]), "B": ([], [])}
        assert members_by_audience("other") == {"A": (["alice"], [])}

    def test_delete_course_audiences(self):
        delete_course_audiences("course")
        assert members_by_audience("course") == {}
        assert members_by_audience("other") == {"A": (["alice"], [])}

    def test_move_course_audiences(self):
        before = members_by_audience("course")
        move_course_audiences("course", "archive")
        assert members_by_audience("course") == {}
        assert members_by_audience("archive") == before
        assert members_by_audience("other") == {"A": (["alice"], [])}


class TestUpdateAudience:
    @pytest.fixture
    def audience(self):
        return Audience(courseid="course", description="A", students=["alice"], tutors=[]).save()

    def test_updates_the_audience(self, audience):
        update_audience("course", str(audience.id), "B", ["bob", "alice", "bob"], ["carol"])
        assert members_by_audience("course") == {"B": (["bob", "alice"], ["carol"])}

    def test_keeps_its_own_description(self, audience):
        update_audience("course", str(audience.id), " A ", ["bob"], [])
        assert members_by_audience("course") == {"A": (["bob"], [])}

    def test_empty_description(self, audience):
        with pytest.raises(EmptyDescription):
            update_audience("course", str(audience.id), "  ", ["bob"], [])
        assert members_by_audience("course") == {"A": (["alice"], [])}

    def test_duplicate_description(self, audience):
        Audience(courseid="course", description="B", students=[], tutors=[]).save()
        with pytest.raises(DuplicateDescription):
            update_audience("course", str(audience.id), "B", ["bob"], [])
        assert members_by_audience("course") == {"A": (["alice"], []), "B": ([], [])}

    def test_registers_the_students_to_the_course(self, audience):
        update_audience("course", str(audience.id), "A", ["bob"], ["carol"])
        assert sorted(CourseClass.objects.get(id="course").students) == ["bob", "zed"]

    def test_lists_all_users_not_found(self, audience):
        with pytest.raises(UsersNotFound) as error:
            update_audience("course", str(audience.id), "B", ["nobody", "alice"], ["ghost"])
        assert error.value.args == (["nobody", "ghost"],)
        assert members_by_audience("course") == {"A": (["alice"], [])}

    @pytest.mark.parametrize("audienceid", ["not an id", "000000000000000000000000"])
    def test_unknown_audience(self, audienceid):
        with pytest.raises(AudienceNotFound):
            update_audience("course", audienceid, "A", [], [])

    def test_audience_of_another_course(self):
        other = Audience(courseid="other", description="A", students=[], tutors=[]).save()
        with pytest.raises(AudienceNotFound):
            update_audience("course", str(other.id), "B", ["bob"], [])
        assert members_by_audience("other") == {"A": ([], [])}


class TestDeleteAudience:
    def test_deletes_the_audience(self):
        audience = Audience(courseid="course", description="A", students=[], tutors=[]).save()
        Audience(courseid="course", description="B", students=[], tutors=[]).save()
        delete_audience("course", str(audience.id))
        assert members_by_audience("course").keys() == {"B"}

    @pytest.mark.parametrize("audienceid", ["not an id", "000000000000000000000000"])
    def test_unknown_audience(self, audienceid):
        with pytest.raises(AudienceNotFound):
            delete_audience("course", audienceid)

    def test_audience_of_another_course(self):
        other = Audience(courseid="other", description="A", students=[], tutors=[]).save()
        with pytest.raises(AudienceNotFound):
            delete_audience("course", str(other.id))
        assert members_by_audience("other").keys() == {"A"}


class TestAudiencesFromCsv:
    def test_converts_rows_to_unsaved_audiences(self):
        audiences = audiences_from_csv("course", "alice,username,student,A\n"
                                               "bob,username,tutor,A\n"
                                               "carol,username,student,B\n")
        assert [(a.courseid, a.description, a.students, a.tutors) for a in audiences] == [
            ("course", "A", ["alice"], ["bob"]),
            ("course", "B", ["carol"], []),
        ]
        assert all(audience.id is None for audience in audiences)
        assert Audience.objects.count() == 0

    def test_identifies_users_by_email(self):
        [audience] = audiences_from_csv("course", "bob@example.com,email,student,A\n")
        assert audience.students == ["bob"]

    def test_strips_cells_and_ignores_blank_lines(self):
        [audience] = audiences_from_csv("course", "\n alice , username , student , A \n   ,  \n")
        assert (audience.description, audience.students) == ("A", ["alice"])

    def test_drops_duplicate_members(self):
        [audience] = audiences_from_csv("course", "alice,username,student,A\n"
                                                "alice@example.com,email,student,A\n")
        assert audience.students == ["alice"]

    def test_keeps_tutor_only_audiences(self):
        audiences = audiences_from_csv("course", "alice,username,student,A\n"
                                               "carol,username,tutor,T\n")
        assert [(a.description, a.students, a.tutors) for a in audiences] == [
            ("A", ["alice"], []),
            ("T", [], ["carol"]),
        ]

    def test_empty_content(self):
        assert audiences_from_csv("course", "") == []

    @pytest.mark.parametrize("content", [
        "alice,username,student\n",
        "alice,username,student,A,extra\n",
        "alice,username,student,A\nbob\n",
    ], ids=["too few columns", "too many columns", "one bad row"])
    def test_invalid_csv(self, content):
        with pytest.raises(InvalidCSV):
            audiences_from_csv("course", content)

    def test_unreadable_csv(self):
        limit = csv.field_size_limit(4)  # makes the csv module reject longer fields
        try:
            with pytest.raises(InvalidCSV):
                audiences_from_csv("course", "alice,username,student,A\n")
        finally:
            csv.field_size_limit(limit)

    def test_unknown_field(self):
        with pytest.raises(UnknownField) as error:
            audiences_from_csv("course", "alice,login,student,A\n")
        assert error.value.args == ("login",)

    def test_unknown_role(self):
        with pytest.raises(UnknownRole) as error:
            audiences_from_csv("course", "alice,username,admin,A\n")
        assert error.value.args == ("admin",)

    def test_empty_description(self):
        with pytest.raises(EmptyDescription):
            audiences_from_csv("course", "alice,username,student,A\nbob,username,student,  \n")

    def test_lists_all_users_not_found(self):
        with pytest.raises(UsersNotFound) as error:
            audiences_from_csv("course", "alice,username,student,A\n"
                                       "nobody,username,student,A\n"
                                       "alice,email,student,A\n"  # a username is not an email
                                       "ghost@example.com,email,tutor,A\n")
        assert error.value.args == (["nobody", "alice", "ghost@example.com"],)


class TestReplaceCourseAudiences:
    def test_replaces_the_course_audiences(self):
        Audience(courseid="course", description="Old", students=["alice"], tutors=[]).save()
        replace_course_audiences("course", audiences_from_csv("course", "bob,username,student,A\n"
                                                                    "carol,username,tutor,A\n"))
        assert members_by_audience("course") == {"A": (["bob"], ["carol"])}

    def test_keeps_the_id_of_an_audience_with_the_same_description(self):
        kept = Audience(courseid="course", description="A", students=["alice"], tutors=[]).save()
        replace_course_audiences("course", audiences_from_csv("course", "bob,username,student,A\n"))
        assert Audience.objects.get(courseid="course", description="A").id == kept.id
        assert members_by_audience("course") == {"A": (["bob"], [])}

    def test_leaves_other_courses_untouched(self):
        Audience(courseid="other", description="A", students=["alice"], tutors=[]).save()
        replace_course_audiences("course", audiences_from_csv("course", "bob,username,student,A\n"))
        assert members_by_audience("other") == {"A": (["alice"], [])}

    def test_registers_the_students_to_the_course(self):
        replace_course_audiences("course", audiences_from_csv("course", "alice,username,student,A\n"
                                                            "alice,username,student,B\n"
                                                            "carol,username,tutor,A\n"))
        assert sorted(CourseClass.objects.get(id="course").students) == ["alice", "zed"]

    def test_empty_import_deletes_all_the_course_audiences(self):
        Audience(courseid="course", description="A", students=["alice"], tutors=[]).save()
        replace_course_audiences("course", [])
        assert members_by_audience("course") == {}

    def test_writes_nothing_if_two_audiences_share_a_description(self):
        Audience(courseid="course", description="Old", students=["alice"], tutors=[]).save()
        with pytest.raises(DuplicateDescription) as error:
            replace_course_audiences("course", [Audience(description="A", students=["bob"], tutors=[]),
                                                Audience(description=" A ", students=["carol"], tutors=[])])
        assert error.value.args == ("A",)
        assert members_by_audience("course") == {"Old": (["alice"], [])}

    def test_writes_nothing_if_a_description_is_empty(self):
        Audience(courseid="course", description="Old", students=["alice"], tutors=[]).save()
        with pytest.raises(EmptyDescription):
            replace_course_audiences("course", [Audience(description="A", students=["bob"], tutors=[]),
                                                Audience(description=" ", students=["carol"], tutors=[])])
        assert members_by_audience("course") == {"Old": (["alice"], [])}

    def test_saves_the_audiences_in_the_course(self):
        replace_course_audiences("course", [Audience(courseid="other", description="A", students=["bob"], tutors=[])])
        assert members_by_audience("course") == {"A": (["bob"], [])}
        assert members_by_audience("other") == {}


class TestAudiencesToCsv:
    @pytest.fixture(autouse=True)
    def audiences(self):
        Audience(courseid="course", description="A10", students=["alice"], tutors=["carol"]).save()
        Audience(courseid="course", description="A2", students=["bob", "alice"], tutors=[]).save()
        Audience(courseid="other", description="A1", students=["carol"], tutors=[]).save()

    def test_by_username_in_natural_order(self):
        assert audiences_to_csv("course", CSVField.USERNAME).splitlines() == [
            "bob,username,student,A2",
            "alice,username,student,A2",
            "alice,username,student,A10",
            "carol,username,tutor,A10",
        ]

    def test_by_email(self):
        assert audiences_to_csv("course", CSVField.EMAIL).splitlines() == [
            "bob@example.com,email,student,A2",
            "alice@example.com,email,student,A2",
            "alice@example.com,email,student,A10",
            "carol@example.com,email,tutor,A10",
        ]

    def test_skips_deleted_users_by_email(self):
        User.objects(username="bob").delete()
        assert "bob" not in audiences_to_csv("course", CSVField.EMAIL)

    def test_no_audiences(self):
        assert audiences_to_csv("other-course", CSVField.USERNAME) == ""

    @pytest.mark.parametrize("field", list(CSVField))
    def test_round_trip(self, field):
        before = members_by_audience("course")
        replace_course_audiences("course", audiences_from_csv("course", audiences_to_csv("course", field)))
        assert members_by_audience("course") == before
