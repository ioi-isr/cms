#!/usr/bin/env python3

# Contest Management System - http://cms-dev.github.io/
# Copyright © 2010-2014 Giovanni Mascellani <mascellani@poisson.phc.unipi.it>
# Copyright © 2010-2018 Stefano Maggiolo <s.maggiolo@gmail.com>
# Copyright © 2010-2012 Matteo Boscariol <boscarim@hotmail.com>
# Copyright © 2012-2018 Luca Wehrstedt <luca.wehrstedt@gmail.com>
# Copyright © 2013 Bernard Blackham <bernard@largestprime.net>
# Copyright © 2025 Pasit Sangprachathanarak <ouipingpasit@gmail.com>
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU Affero General Public License as
# published by the Free Software Foundation, either version 3 of the
# License, or (at your option) any later version.
#
# This program is distributed in the hope that it will be useful,
# but WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
# GNU Affero General Public License for more details.
#
# You should have received a copy of the GNU Affero General Public License
# along with this program.  If not, see <http://www.gnu.org/licenses/>.

"""Task-related database interface for SQLAlchemy.

"""

import copy
import logging
from datetime import timedelta

from sqlalchemy.dialects.postgresql import ARRAY, JSONB
from sqlalchemy.orm import relationship
from sqlalchemy.orm.collections import attribute_mapped_collection
from sqlalchemy.schema import Column, ForeignKey, CheckConstraint, \
    UniqueConstraint, ForeignKeyConstraint
from sqlalchemy.types import Boolean, Integer, Float, String, Unicode, \
    Interval, Enum, BigInteger

from cms import TOKEN_MODE_DISABLED, TOKEN_MODE_FINITE, TOKEN_MODE_INFINITE, \
    FEEDBACK_LEVEL_FULL, FEEDBACK_LEVEL_RESTRICTED, FEEDBACK_LEVEL_OI_RESTRICTED
from cmscommon.constants import \
    SCORE_MODE_MAX, SCORE_MODE_MAX_SUBTASK, SCORE_MODE_MAX_TOKENED_LAST
from cms.grading.languagemanager import LANGUAGES
from . import Codename, Filename, FilenameSchemaArray, Digest, Base, Contest

import typing
if typing.TYPE_CHECKING:
    from cms.grading.scoretypes import ScoreType
    from cms.grading.tasktypes import TaskType
    from . import Submission, UserTest, TrainingDay
    from .scorecache import ParticipationTaskScore
    from .modelsolution import ModelSolutionMeta
    from .student_task import StudentTask


logger = logging.getLogger(__name__)


class Task(Base):
    """Class to store a task.

    """
    __tablename__ = 'tasks'
    AUTOMATIC_TAG_NAMES = ("batch", "communication", "output only", "checker")
    __table_args__ = (
        UniqueConstraint('contest_id', 'num'),
        UniqueConstraint('contest_id', 'name'),
        UniqueConstraint('training_day_id', 'training_day_num'),
        ForeignKeyConstraint(
            ("id", "active_dataset_id"),
            ("datasets.task_id", "datasets.id"),
            onupdate="SET NULL", ondelete="SET NULL",
            # Use an ALTER query to set this foreign key after
            # both tables have been CREATEd, to avoid circular
            # dependencies.
            use_alter=True,
            name="fk_active_dataset_id"
        ),
        CheckConstraint("token_gen_initial <= token_gen_max"),
    )

    # Auto increment primary key.
    id: int = Column(
        Integer,
        primary_key=True,
        # Needed to enable autoincrement on integer primary keys that
        # are referenced by a foreign key defined on this table.
        autoincrement='ignore_fk')

    # Number of the task for sorting.
    num: int | None = Column(
        Integer,
        nullable=True)

    # Contest (id and object) owning the task.
    contest_id: int | None = Column(
        Integer,
        ForeignKey(Contest.id,
                   onupdate="CASCADE", ondelete="CASCADE"),
        nullable=True,
        index=True)
    contest: Contest | None = relationship(
        Contest,
        back_populates="tasks")

    # Training day (id and object) that this task is assigned to.
    # Tasks belong to a Contest (via contest_id) which is the training program's
    # managing contest. They can also be assigned to a TrainingDay (via
    # training_day_id) to appear in that training day's contest.
    # A task can be assigned to at most one training day at a time.
    training_day_id: int | None = Column(
        Integer,
        ForeignKey("training_days.id",
                   onupdate="CASCADE", ondelete="SET NULL"),
        nullable=True,
        index=True)
    training_day: "TrainingDay | None" = relationship(
        "TrainingDay",
        back_populates="tasks")

    # Number of the task within the training day for sorting.
    # This is separate from 'num' which is used for contest ordering.
    training_day_num: int | None = Column(
        Integer,
        nullable=True)

    # Tags that control which students can see this task.
    # If empty, the task is visible to all students.
    # If set, only students with at least one matching tag can see the task.
    visible_to_tags: list[str] = Column(
        ARRAY(Unicode),
        nullable=False,
        default=list)

    # Custom labels for organizing tasks, separate from student visibility.
    tags: list[str] = Column(
        ARRAY(Unicode),
        nullable=False,
        default=list)

    # Short name and long human readable title of the task.
    name: str = Column(
        Codename,
        nullable=False,
        unique=True)
    title: str = Column(
        Unicode,
        nullable=False)

    # The names of the files that the contestant needs to submit (with
    # language-specific extensions replaced by "%l").
    submission_format: list[str] = Column(
        FilenameSchemaArray,
        nullable=False,
        default=[])

    # The language codes of the statements that will be highlighted to
    # all users for this task.
    primary_statements: list[str] = Column(
        ARRAY(String),
        nullable=False,
        default=[])

    # The list of names of programming languages allowed for this task.
    # If null, all contest languages are allowed.
    allowed_languages: list[str] | None = Column(
        ARRAY(String), nullable=True, default=None
    )

    # The parameters that control task-tokens follow. Note that their
    # effect during the contest depends on the interaction with the
    # parameters that control contest-tokens, defined on the Contest.

    # The "kind" of token rules that will be active during the contest.
    # - disabled: The user will never be able to use any token.
    # - finite: The user has a finite amount of tokens and can choose
    #   when to use them, subject to some limitations. Tokens may not
    #   be all available at start, but given periodically during the
    #   contest instead.
    # - infinite: The user will always be able to use a token.
    token_mode: str = Column(
        Enum(TOKEN_MODE_DISABLED, TOKEN_MODE_FINITE, TOKEN_MODE_INFINITE,
             name="token_mode"),
        nullable=False,
        default=TOKEN_MODE_DISABLED)

    # The maximum number of tokens a contestant is allowed to use
    # during the whole contest (on this tasks).
    token_max_number: int | None = Column(
        Integer,
        CheckConstraint("token_max_number > 0"),
        nullable=True)

    # The minimum interval between two successive uses of tokens for
    # the same user (on this task).
    token_min_interval: timedelta = Column(
        Interval,
        CheckConstraint("token_min_interval >= '0 seconds'"),
        nullable=False,
        default=timedelta())

    # The parameters that control generation (if mode is "finite"):
    # the user starts with "initial" tokens and receives "number" more
    # every "interval", but their total number is capped to "max".
    token_gen_initial: int = Column(
        Integer,
        CheckConstraint("token_gen_initial >= 0"),
        nullable=False,
        default=2)
    token_gen_number: int = Column(
        Integer,
        CheckConstraint("token_gen_number >= 0"),
        nullable=False,
        default=2)
    token_gen_interval: timedelta = Column(
        Interval,
        CheckConstraint("token_gen_interval > '0 seconds'"),
        nullable=False,
        default=timedelta(minutes=30))
    token_gen_max: int | None = Column(
        Integer,
        CheckConstraint("token_gen_max > 0"),
        nullable=True)

    # Maximum number of submissions or user_tests allowed for each user
    # on this task during the whole contest or None to not enforce
    # this limitation.
    max_submission_number: int | None = Column(
        Integer,
        CheckConstraint("max_submission_number > 0"),
        nullable=True)
    max_user_test_number: int | None = Column(
        Integer,
        CheckConstraint("max_user_test_number > 0"),
        nullable=True)

    # Minimum interval between two submissions or user_tests for this
    # task, or None to not enforce this limitation.
    min_submission_interval: timedelta | None = Column(
        Interval,
        CheckConstraint("min_submission_interval > '0 seconds'"),
        nullable=True)
    min_user_test_interval: timedelta | None = Column(
        Interval,
        CheckConstraint("min_user_test_interval > '0 seconds'"),
        nullable=True)

    # What information users can see about the evaluations of their
    # submissions. Offering full information might help some users to
    # reverse engineer task data.
    feedback_level: str = Column(
        Enum(FEEDBACK_LEVEL_FULL, FEEDBACK_LEVEL_RESTRICTED,
             FEEDBACK_LEVEL_OI_RESTRICTED,
             name="feedback_level"),
        nullable=False,
        default=FEEDBACK_LEVEL_OI_RESTRICTED)

    # The scores for this task will be rounded to this number of
    # decimal places.
    score_precision: int = Column(
        Integer,
        CheckConstraint("score_precision >= 0"),
        nullable=False,
        default=0)

    # Score mode for the task.
    score_mode: str = Column(
        Enum(SCORE_MODE_MAX_TOKENED_LAST,
             SCORE_MODE_MAX,
             SCORE_MODE_MAX_SUBTASK,
             name="score_mode"),
        nullable=False,
        default=SCORE_MODE_MAX_SUBTASK)

    # Active Dataset (id and object) currently being used for scoring.
    # The ForeignKeyConstraint for this column is set at table-level.
    active_dataset_id: int | None = Column(
        Integer,
        nullable=True)
    active_dataset: "Dataset | None" = relationship(
        'Dataset',
        foreign_keys=[active_dataset_id],
        # Use an UPDATE query *after* an INSERT query (and *before* a
        # DELETE query) to set (and unset) the column associated to
        # this relationship.
        post_update=True)

    # These one-to-many relationships are the reversed directions of
    # the ones defined in the "child" classes using foreign keys.

    statements: dict[str, "Statement"] = relationship(
        "Statement",
        collection_class=attribute_mapped_collection("language"),
        cascade="all, delete-orphan",
        passive_deletes=True,
        back_populates="task")

    attachments: dict[str, "Attachment"] = relationship(
        "Attachment",
        collection_class=attribute_mapped_collection("filename"),
        cascade="all, delete-orphan",
        passive_deletes=True,
        back_populates="task")

    editorials: dict[str, "Editorial"] = relationship(
        "Editorial",
        collection_class=attribute_mapped_collection("filename"),
        cascade="all, delete-orphan",
        passive_deletes=True,
        back_populates="task")

    datasets: list["Dataset"] = relationship(
        "Dataset",
        # Due to active_dataset_id, SQLAlchemy cannot unambiguously
        # figure out by itself which foreign key to use.
        foreign_keys="[Dataset.task_id]",
        cascade="all, delete-orphan",
        passive_deletes=True,
        back_populates="task")

    submissions: list["Submission"] = relationship(
        "Submission",
        cascade="all, delete-orphan",
        passive_deletes=True,
        back_populates="task")

    user_tests: list["UserTest"] = relationship(
        "UserTest",
        cascade="all, delete-orphan",
        passive_deletes=True,
        back_populates="task")

    statement_views: list["StatementView"] = relationship(
        "StatementView",
        cascade="all, delete-orphan",
        passive_deletes=True,
        back_populates="task")

    participation_scores: list["ParticipationTaskScore"] = relationship(
        "ParticipationTaskScore",
        cascade="all, delete-orphan",
        passive_deletes=True,
        back_populates="task")

    student_tasks: list["StudentTask"] = relationship(
        "StudentTask",
        cascade="all, delete-orphan",
        passive_deletes=True,
        back_populates="task")

    def __init__(self, *args, **kwargs):
        # Base fills omitted fields with defaults, losing this distinction.
        if "tags" in kwargs or any(
                prop.key == "tags" for prop in self._col_props[:len(args)]):
            self._tags_provided = True
        super().__init__(*args, **kwargs)

    @property
    def automatic_tags(self) -> list[str]:
        """Labels derived from the active dataset's type and judging mode."""
        dataset = self.active_dataset
        if dataset is None:
            return []

        tags = {
            "Batch": ["batch"],
            "Communication": ["communication"],
            "OutputOnly": ["output only"],
            "BatchAndOutput": ["batch", "output only"],
        }.get(dataset.task_type, [])
        try:
            task_type = dataset.task_type_object
        except Exception:
            logger.warning("Could not determine checker tag for task %s",
                           self.name, exc_info=True)
            return tags
        if getattr(task_type, "output_eval", None) == "comparator":
            tags.append("checker")
        return tags

    @property
    def custom_tags(self) -> list[str]:
        """Normalized custom labels, excluding labels managed by the dataset."""
        tags = {tag.strip().lower() for tag in self.tags if tag.strip()}
        return sorted(tags - set(self.AUTOMATIC_TAG_NAMES))

    @property
    def all_tags(self) -> list[str]:
        """Custom and automatic labels, with automatic labels kept current."""
        return sorted(set(self.custom_tags) | set(self.automatic_tags))

    def get_allowed_languages(self) -> list[str]:
        """Get the list of allowed languages for this task.

        If the task has specific allowed languages configured, return those.
        Otherwise, return the contest's allowed languages.

        return: list of allowed language names (task-specific, contest-level,
            or all languages if no contest is set)
        """
        # If task has specific language restrictions, use those
        if self.allowed_languages is not None:
            return self.allowed_languages

        # Otherwise, use contest language restrictions
        return (
            self.contest.languages
            if self.contest
            else [language.name for language in LANGUAGES]
        )

    def set_default_output_only_submission_format(self) -> None:
        """
        Sets the default submission format for an output-only task.
        Does not save the changes.
        """
        dataset = self.active_dataset
        if dataset is None:
            raise ValueError(f"Task {self.id} has no active dataset")
        if dataset.task_type != "OutputOnly":
            raise ValueError(
                f"Task {self.id} type must be OutputOnly, got {dataset.task_type}")
        self.submission_format = sorted([f'output_{c}.txt' for c in dataset.testcases])


class Statement(Base):
    """Class to store a translation of the task statement.

    """
    __tablename__ = 'statements'
    __table_args__ = (
        UniqueConstraint('task_id', 'language'),
    )

    # Auto increment primary key.
    id: int = Column(
        Integer,
        primary_key=True)

    # Task (id and object) the statement is for.
    task_id: int = Column(
        Integer,
        ForeignKey(Task.id,
                   onupdate="CASCADE", ondelete="CASCADE"),
        nullable=False,
        index=True)
    task: Task = relationship(
        Task,
        back_populates="statements")

    # Code for the language the statement is written in.
    # It can be an arbitrary string, but if it's in the form "en" or "en_US"
    # it will be rendered appropriately on the interface (i.e. "English" and
    # "English (United States of America)"). These codes need to be taken from
    # ISO 639-1 and ISO 3166-1 respectively.
    language: str = Column(
        Unicode,
        nullable=False)

    # Digest of the file.
    digest: str = Column(
        Digest,
        nullable=False)

    # Digest of the source file (e.g., .doc, .docx, .tex) used to create the PDF.
    # This is optional - statements can be uploaded without a source file.
    source_digest: str | None = Column(
        Digest,
        nullable=True)

    # File extension of the source file (e.g., ".doc", ".docx", ".tex").
    # Stored to enable proper filename when downloading the source file.
    source_extension: str | None = Column(
        Unicode,
        nullable=True)


class Attachment(Base):
    """Class to store additional files to give to the user together
    with the statement of the task.

    """
    __tablename__ = 'attachments'
    __table_args__ = (
        UniqueConstraint('task_id', 'filename'),
    )

    # Auto increment primary key.
    id: int = Column(
        Integer,
        primary_key=True)

    # Task (id and object) owning the attachment.
    task_id: int = Column(
        Integer,
        ForeignKey(Task.id,
                   onupdate="CASCADE", ondelete="CASCADE"),
        nullable=False,
        index=True)
    task: Task = relationship(
        Task,
        back_populates="attachments")

    # Filename and digest of the provided attachment.
    filename: str = Column(
        Filename,
        nullable=False)
    digest: str = Column(
        Digest,
        nullable=False)


class Editorial(Base):
    """Class to store coach-only materials of a task, such as editorial
    slides or written solutions. These are never shown to contestants.

    """
    __tablename__ = 'editorials'
    __table_args__ = (
        UniqueConstraint('task_id', 'filename'),
    )

    # Auto increment primary key.
    id: int = Column(
        Integer,
        primary_key=True)

    # Task (id and object) owning the editorial.
    task_id: int = Column(
        Integer,
        ForeignKey(Task.id,
                   onupdate="CASCADE", ondelete="CASCADE"),
        nullable=False,
        index=True)
    task: Task = relationship(
        Task,
        back_populates="editorials")

    # Filename and digest of the file. Unlike attachments, filenames are
    # free text (e.g. Hebrew or with spaces), see sanitize_filename.
    filename: str = Column(
        Unicode,
        nullable=False)
    digest: str = Column(
        Digest,
        nullable=False)

    @staticmethod
    def sanitize_filename(filename: str) -> str | None:
        """Return the base name of an uploaded file, or None if unusable
        (empty or hidden)."""
        name = filename.replace("\\", "/").rsplit("/", 1)[-1].strip()
        # Hidden files are skipped by the YAML loader, so they would be
        # lost on an export/import round trip.
        if name == "" or name.startswith("."):
            return None
        return name


class Dataset(Base):
    """Class to store the information about a data set.

    """
    __tablename__ = 'datasets'
    __table_args__ = (
        UniqueConstraint('task_id', 'description'),
        # Useless, in theory, because 'id' is already unique. Yet, we
        # need this because it's a target of a foreign key.
        UniqueConstraint('id', 'task_id'),
    )

    # Auto increment primary key.
    id: int = Column(
        Integer,
        primary_key=True)

    # Task (id and object) owning the dataset.
    task_id: int = Column(
        Integer,
        ForeignKey(Task.id,
                   onupdate="CASCADE", ondelete="CASCADE"),
        nullable=False)
    task: Task = relationship(
        Task,
        foreign_keys=[task_id],
        back_populates="datasets")

    # A human-readable text describing the dataset.
    description: str = Column(
        Unicode,
        nullable=False)

    # Whether this dataset will be automatically judged by ES and SS
    # "in background", together with the active dataset of each task.
    autojudge: bool = Column(
        Boolean,
        nullable=False,
        default=False)

    # Time and memory limits (in seconds and bytes) for every testcase.
    time_limit: float | None = Column(
        Float,
        CheckConstraint("time_limit > 0"),
        nullable=True)
    memory_limit: int | None = Column(
        BigInteger,
        CheckConstraint("memory_limit > 0", name='datasets_memory_limit_check'),
        CheckConstraint("MOD(memory_limit, 1048576) = 0", name='datasets_memory_limit_check1'),
        nullable=True)

    # Name of the TaskType child class suited for the task.
    task_type: str = Column(
        String,
        nullable=False)

    # Parameters for the task type class.
    task_type_parameters: object = Column(
        JSONB,
        nullable=False)

    # Name of the ScoreType child class suited for the task.
    score_type: str = Column(
        String,
        nullable=False)

    # Parameters for the score type class.
    score_type_parameters: object = Column(
        JSONB,
        nullable=False)

    # These one-to-many relationships are the reversed directions of
    # the ones defined in the "child" classes using foreign keys.

    managers: dict[str, "Manager"] = relationship(
        "Manager",
        collection_class=attribute_mapped_collection("filename"),
        cascade="all, delete-orphan",
        passive_deletes=True,
        back_populates="dataset")

    testcases: dict[str, "Testcase"] = relationship(
        "Testcase",
        collection_class=attribute_mapped_collection("codename"),
        cascade="all, delete-orphan",
        passive_deletes=True,
        back_populates="dataset")

    model_solution_metas: list["ModelSolutionMeta"] = relationship(
        "ModelSolutionMeta",
        cascade="all, delete-orphan",
        passive_deletes=True,
        back_populates="dataset")

    generators: dict[str, "Generator"] = relationship(
        "Generator",
        collection_class=attribute_mapped_collection("filename"),
        cascade="all, delete-orphan",
        passive_deletes=True,
        back_populates="dataset")

    subtask_validators: dict[int, "SubtaskValidator"] = relationship(
        "SubtaskValidator",
        collection_class=attribute_mapped_collection("subtask_index"),
        cascade="all, delete-orphan",
        passive_deletes=True,
        back_populates="dataset")

    @property
    def active(self) -> bool:
        """Shorthand for detecting if the dataset is active.

        return: True if this dataset is the active one for its
            task.

        """
        return self is self.task.active_dataset

    @property
    def task_type_object(self) -> "TaskType":
        if not hasattr(self, "_cached_task_type_object") \
                or self.task_type != self._cached_task_type \
                or (self.task_type_parameters
                    != self._cached_task_type_parameters):
            # Import late to avoid a circular dependency.
            from cms.grading.tasktypes import get_task_type
            # This can raise.
            self._cached_task_type_object = get_task_type(
                self.task_type, self.task_type_parameters)
            # If an exception is raised these updates don't take place:
            # that way, next time this property is accessed, we get a
            # cache miss again and the same exception is raised again.
            self._cached_task_type = self.task_type
            self._cached_task_type_parameters = \
                copy.deepcopy(self.task_type_parameters)
        return self._cached_task_type_object

    @property
    def score_type_object(self) -> "ScoreType":
        public_testcases = {k: tc.public
                            for k, tc in self.testcases.items()}
        if not hasattr(self, "_cached_score_type_object") \
                or self.score_type != self._cached_score_type \
                or (self.score_type_parameters
                    != self._cached_score_type_parameters) \
                or public_testcases != self._cached_public_testcases:
            # Import late to avoid a circular dependency.
            from cms.grading.scoretypes import get_score_type
            # This can raise.
            self._cached_score_type_object = get_score_type(
                self.score_type, self.score_type_parameters, public_testcases)
            # If an exception is raised these updates don't take place:
            # that way, next time this property is accessed, we get a
            # cache miss again and the same exception is raised again.
            self._cached_score_type = self.score_type
            self._cached_score_type_parameters = \
                copy.deepcopy(self.score_type_parameters)
            self._cached_public_testcases = public_testcases
        return self._cached_score_type_object

    def clone_from(self, old_dataset: "Dataset", clone_managers: bool = True,
                   clone_testcases: bool = True, clone_results: bool = False):
        """Overwrite the data with that in dataset.

        old_dataset: original dataset to copy from.
        clone_managers: copy dataset managers.
        clone_testcases: copy dataset testcases.
        clone_results: copy submission results (will also copy
            managers and testcases).

        """
        new_testcases = dict()
        if clone_testcases or clone_results:
            for old_t in old_dataset.testcases.values():
                new_t = old_t.clone()
                new_t.dataset = self
                new_testcases[new_t.codename] = new_t

        if clone_managers or clone_results:
            for old_m in old_dataset.managers.values():
                new_m = old_m.clone()
                new_m.dataset = self

        # TODO: why is this needed?
        self.sa_session.flush()

        if clone_results:
            old_results = self.get_submission_results(old_dataset)

            for old_sr in old_results:
                # Create the submission result.
                new_sr = old_sr.clone()
                new_sr.submission = old_sr.submission
                new_sr.dataset = self

                # Create executables.
                for old_e in old_sr.executables.values():
                    new_e = old_e.clone()
                    new_e.submission_result = new_sr

                # Create evaluations.
                for old_e in old_sr.evaluations:
                    new_e = old_e.clone()
                    new_e.submission_result = new_sr
                    new_e.testcase = new_testcases[old_e.codename]

        self.sa_session.flush()


class Manager(Base):
    """Class to store additional files needed to compile or evaluate a
    submission (e.g., graders).

    """
    __tablename__ = 'managers'
    __table_args__ = (
        UniqueConstraint('dataset_id', 'filename'),
    )

    # Auto increment primary key.
    id: int = Column(
        Integer,
        primary_key=True)

    # Dataset (id and object) owning the manager.
    dataset_id: int = Column(
        Integer,
        ForeignKey(Dataset.id,
                   onupdate="CASCADE", ondelete="CASCADE"),
        nullable=False,
        index=True)
    dataset: Dataset = relationship(
        Dataset,
        back_populates="managers")

    # Filename and digest of the provided manager.
    filename: str = Column(
        Filename,
        nullable=False)
    digest: str = Column(
        Digest,
        nullable=False)


class Testcase(Base):
    """Class to store the information about a testcase.

    """
    __tablename__ = 'testcases'
    __table_args__ = (
        UniqueConstraint('dataset_id', 'codename'),
    )

    # Auto increment primary key.
    id: int = Column(
        Integer,
        primary_key=True)

    # Dataset (id and object) owning the testcase.
    dataset_id: int = Column(
        Integer,
        ForeignKey(Dataset.id,
                   onupdate="CASCADE", ondelete="CASCADE"),
        nullable=False,
        index=True)
    dataset: Dataset = relationship(
        Dataset,
        back_populates="testcases")

    # Codename identifying the testcase.
    codename: str = Column(
        Codename,
        nullable=False)

    # If the testcase outcome is going to be showed to the user (even
    # without playing a token).
    public: bool = Column(
        Boolean,
        nullable=False,
        default=False)

    # Digests of the input and output files.
    input: str = Column(
        Digest,
        nullable=False)
    output: str = Column(
        Digest,
        nullable=False)


class Generator(Base):
    """Class to store testcase generators for a dataset.

    A generator is a compiled program that, when executed, produces
    input and output files for testcases.

    """
    __tablename__ = 'generators'
    __table_args__ = (
        UniqueConstraint('dataset_id', 'filename'),
    )

    # Auto increment primary key.
    id: int = Column(
        Integer,
        primary_key=True)

    # Dataset (id and object) owning the generator.
    dataset_id: int = Column(
        Integer,
        ForeignKey(Dataset.id,
                   onupdate="CASCADE", ondelete="CASCADE"),
        nullable=False,
        index=True)
    dataset: Dataset = relationship(
        Dataset,
        back_populates="generators")

    # Filename of the source file.
    filename: str = Column(
        Filename,
        nullable=False)

    # Digest of the source file.
    digest: str = Column(
        Digest,
        nullable=False)

    # Digest of the compiled executable (None if compilation failed).
    executable_digest: str | None = Column(
        Digest,
        nullable=True)

    # Template for input file names (e.g., "input.*" or "*.in").
    input_filename_template: str = Column(
        Unicode,
        nullable=False,
        default="input.*")

    # Template for output file names (e.g., "output.*" or "*.out").
    output_filename_template: str = Column(
        Unicode,
        nullable=False,
        default="output.*")

    # Language name for the generator (e.g., "C++17 / g++", "Python 3 / CPython").
    # This allows explicit language selection to distinguish between languages
    # with the same file extension (e.g., PyPy vs CPython for .py files).
    language_name: str | None = Column(
        String,
        nullable=True)


class SubtaskValidator(Base):
    """Class to store validators for subtasks in a dataset.

    A subtask validator is a compiled program that validates testcases
    for a specific subtask. It receives the input and output files and
    returns whether the testcase is valid (exit code 0 = valid).

    """
    __tablename__ = 'subtask_validators'
    __table_args__ = (
        UniqueConstraint("dataset_id", "subtask_index"),
        CheckConstraint("subtask_index >= 0"),
    )

    # Auto increment primary key.
    id: int = Column(
        Integer,
        primary_key=True)

    # Dataset (id and object) owning the validator.
    dataset_id: int = Column(
        Integer,
        ForeignKey(Dataset.id,
                   onupdate="CASCADE", ondelete="CASCADE"),
        nullable=False,
        index=True)
    dataset: Dataset = relationship(
        Dataset,
        back_populates="subtask_validators")

    # Index of the subtask this validator is for (0-indexed).
    subtask_index: int = Column(
        Integer,
        nullable=False)

    # Filename of the source file.
    filename: str = Column(
        Filename,
        nullable=False)

    # Digest of the source file.
    digest: str = Column(
        Digest,
        nullable=False)

    # Digest of the compiled executable (None if compilation failed).
    executable_digest: str | None = Column(
        Digest,
        nullable=True)

    # Relationship to validation results
    validation_results: list["SubtaskValidationResult"] = relationship(
        "SubtaskValidationResult",
        cascade="all, delete-orphan",
        passive_deletes=True,
        back_populates="validator")

    @property
    def error_testcase_ids(self) -> set[int]:
        return {r.testcase_id for r in self.validation_results if r.status == "error"}


class SubtaskValidationResult(Base):
    """Class to store the result of validating a testcase with a subtask validator.

    """
    __tablename__ = 'subtask_validation_results'
    __table_args__ = (
        UniqueConstraint("validator_id", "testcase_id"),
        CheckConstraint("exit_code IS NULL OR exit_code >= 0"),
    )

    # Auto increment primary key.
    id: int = Column(
        Integer,
        primary_key=True)

    # Validator (id and object) that produced this result.
    validator_id: int = Column(
        Integer,
        ForeignKey(SubtaskValidator.id,
                   onupdate="CASCADE", ondelete="CASCADE"),
        nullable=False,
        index=True)
    validator: SubtaskValidator = relationship(
        SubtaskValidator,
        back_populates="validation_results")

    # Testcase (id and object) that was validated.
    testcase_id: int = Column(
        Integer,
        ForeignKey(Testcase.id,
                   onupdate="CASCADE", ondelete="CASCADE"),
        nullable=False,
        index=True)
    testcase: Testcase = relationship(Testcase)

    # Whether the testcase passed validation.
    passed: bool = Column(
        Boolean,
        nullable=False)

    # Sandbox exit status (e.g., 'ok', 'timeout', 'signal', 'sandbox error').
    # Used to distinguish between validator failure (rejected testcase) and
    # validator error (runtime error, timeout, etc.).
    exit_status: str | None = Column(
        Unicode,
        nullable=True)

    # Exit code from the validator (when exit_status is 'ok' or 'nonzero return').
    exit_code: int | None = Column(
        Integer,
        nullable=True)

    # Standard error output from the validator (for debugging).
    stderr: str | None = Column(
        Unicode,
        nullable=True)

    @property
    def status(self) -> str:
        """Distinguish a rejected testcase from a validator execution error."""
        if self.passed:
            return "passed"
        if self.exit_status in ("ok", "nonzero return", None):
            return "failed"
        return "error"
