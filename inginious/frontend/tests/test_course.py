# pylint: disable=redefined-outer-name
# -*- coding: utf-8 -*-
#
# This file is part of INGInious. See the LICENSE and the COPYRIGHTS files for
# more information about the licensing of this file.
from collections import OrderedDict

import pytest
import os
import tempfile
import shutil

from inginious.common.filesystems import init_fs_provider
from inginious.common.filesystems.local import LocalFSProvider
from inginious.common.exceptions import CourseAlreadyExistsException, InvalidNameException
from inginious.frontend.courses import Course
from inginious.frontend.task_dispensers.toc import TableOfContents
from inginious.frontend.environment_types import register_base_env_types
from inginious.common.tasks_problems import register_problem_types
from inginious.frontend.task_problems import get_default_displayable_problem_types
from inginious.frontend.task_dispensers import register_task_dispenser
from inginious.frontend.task_dispensers.combinatory_test import CombinatoryTest

task_dispensers = {TableOfContents.get_id(): TableOfContents, CombinatoryTest.get_id(): CombinatoryTest}


@pytest.fixture()
def ressource(request):
    """
    Create a temporary directory. Copy the test tasks directory into it and define it as the Filesystem provider.
    Yield the temporary directory path to the test function. The temporary directory is automatically cleaned up at teardown.
    """
    register_base_env_types()
    register_problem_types(get_default_displayable_problem_types())
    register_task_dispenser(TableOfContents)
    register_task_dispenser(CombinatoryTest)

    with tempfile.TemporaryDirectory() as temp_dir:
        original_tasks_dir = os.path.join(os.path.dirname(__file__), 'tasks')
        temp_tasks_dir = os.path.join(temp_dir, 'tasks')
        shutil.copytree(original_tasks_dir, temp_tasks_dir)
        init_fs_provider(LocalFSProvider(temp_tasks_dir))

        yield temp_dir


class TestCourse(object):

    @pytest.mark.parametrize("course_id", ["", "invalid/id", "invalid@id", "./..", "abc\n", ".", "..", "invalid{id}", "invalid id"])
    def test_invalid_course_id(self, course_id):
        assert Course.is_valid_id(course_id) is False

    @pytest.mark.parametrize("course_id", ["validid", "valide_id", "valid.id", "valid-id"])
    def test_valid_course_id(self, course_id):
        assert Course.is_valid_id(course_id) is True

    def test_course_init_invalid_id(self, ressource):
        """Tests that a course with an invalid id cannot be initialized, raising an InvalidNameException"""
        with pytest.raises(InvalidNameException):
            Course("invalid/id", {"name": "Test"})

    def test_course_init_valid_id(self, ressource):
        """Tests that a course with a valid id can be initialized"""
        Course("validid", {"name": "Test"})

    def test_course_id_load_char_limit(self, ressource):
        """ Tests that a course with an invalid id cannot be loaded, raising an InvalidNameException"""
        with pytest.raises(InvalidNameException):
            Course.get("invalid/id")

    def test_course_id_load_all_courses(self, ressource):
        """Test to check that a course with an invalid id is not loaded by Course.get_all() and does not raise an exception"""
        assert "invalid{id" not in Course.get_all()

    def test_course_loading(self, ressource):
        """Tests if a course file loads correctly"""
        print("\033[1m-> common-courses: course loading\033[0m")
        c = Course.get('test')
        assert c.get_id() == 'test'
        assert c._content['accessible'] == True
        assert c._content['admins'] == ['testadmin1', 'testadmin2']
        assert c._content['name'] == 'Unit test 1'

        c = Course.get('test2')
        assert c.get_id() == 'test2'
        assert c._content['accessible'] == '1970-01-01/2033-01-01'
        assert c._content['admins'] == ['testadmin1']
        assert c._content['name'] == 'Unit test 2'

        c = Course.get('test3')
        assert c.get_id() == 'test3'
        assert c._content['accessible'] == '1970-01-01/1970-12-31'
        assert c._content['admins'] == ['testadmin1', 'testadmin2']
        assert c._content['name'] == 'Unit test 3'

    def test_invalid_coursename(self, ressource):
        try:
            Course.get('invalid/name')
        except:
            return
        assert False

    def test_unreadable_course(self, ressource):
        try:
            Course.get('invalid_course')
        except:
            return
        assert False

    def test_all_courses_loading(self, ressource):
        '''Tests if all courses are loaded by Course.get_all_courses()'''
        print("\033[1m-> common-courses: all courses loading\033[0m")
        c = Course.get_all()
        assert 'test' in c
        assert 'test2' in c
        assert 'test3' in c

    def test_tasks_loading(self, ressource):
        '''Tests loading tasks from the get_tasks method'''
        print("\033[1m-> common-courses: course tasks loading\033[0m")
        c = Course.get('test')
        t = c.get_tasks()
        assert 'task1' in t
        assert 'task2' in t
        assert 'task3' in t
        assert 'task4' in t

    def test_tasks_loading_invalid(self, ressource):
        c = Course.get('test3')
        t = c.get_tasks()
        assert t == {}

    def test_empty_tutors_field(self, ressource):
        """A 'tutors' key present but with no value must behave like an absent one"""
        c = Course("test", {"name": "Unit test", "admins": ["testadmin1"], "tutors": None})
        assert c.get_tutors() == []
        assert sorted(c.get_staff()) == ["testadmin1"]

    def test_empty_admins_field(self, ressource):
        """An 'admins' key present but with no value must behave like an absent one"""
        c = Course("test", {"name": "Unit test", "admins": None, "tutors": ["testtutor1"]})
        assert c.get_admins() == []
        assert sorted(c.get_staff()) == ["testtutor1"]

    def test_empty_registration_ac_list_field(self, ressource):
        """A 'registration_ac_list' key present but with no value must behave like an absent one"""
        c = Course("test", {"name": "Unit test", "admins": ["testadmin1"],
                            "registration_ac": "username", "registration_ac_list": None})
        assert c.get_access_control_list() == []


class TestCourseWrite(object):
    """ Test the course update function """

    def test_create_existing_course_id(self, ressource):
        """Tests that creating a course with an existing id raises a CourseAlreadyExistsException"""
        with pytest.raises(CourseAlreadyExistsException):
            Course("test", {"name": "Duplicate"}).create()

    def test_create_invalid_course_id(self, ressource):
        """Tests that creating a course with an invalid id raises an InvalidNameException"""
        with pytest.raises(InvalidNameException):
            Course("invalid/id", {"name": "Invalid"}).create()

    def test_create_valid_course_id(self, ressource):
        """Tests that creating a course with a valid id creates the course and saves it correctly"""
        c = Course("validid", {"name": "Valid"})
        c.create()
        assert c.get_id() == "validid"
        assert c.get_descriptor()["name"] == "Valid"
        saved_course = Course.get("validid")
        assert saved_course.get_id() == "validid"
        assert saved_course.get_descriptor()["name"] == "Valid"

    def test_course_update(self, ressource):
        temp_dir = ressource
        os.mkdir(os.path.join(temp_dir, "test"))
        with open(os.path.join(temp_dir, "test", "course.yaml"), "w") as f:
            f.write("""
                name: "a"
                admins: ["a"]
                accessible: "1970-01-01/2033-01-01"
                        """)
        assert dict(Course.get("test").get_descriptor()) != {"name": "a", "admins": ["a"],
                                                                                    "accessible": "1970-01-01/2033-01-01"}

        Course("test", {"name": "b", "admins": ["b"],"accessible": "1970-01-01/2030-01-01"}).save()

        assert dict(Course.get("test").get_descriptor()) == {"name": "b", "admins": ["b"],
                                                                              "accessible": "1970-01-01/2030-01-01"}
